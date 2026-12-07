"""A2A (Agent2Agent protocol) support - standard library only.

* A2AServer - publishes one MiniCode agent (retriever / coder / debugger / reviewer) or the whole team as an
              A2A agent: an Agent Card at /.well-known/agent-card.json and JSON-RPC 2.0 over HTTP
              (message/send, tasks/get, tasks/cancel).
* A2AClient - discovers a remote agent from its card and sends it tasks. The Orchestrator uses it when
              minicode.json lists "a2a_agents": a listed specialist runs remotely instead of in-process, and
              any other listed agent (e.g. a security reviewer) becomes an extra "ask_<name>" tool.

Task lifecycle (A2A states): submitted -> working -> completed | failed | canceled | rejected.

Run:  python -m minicode --a2a-serve reviewer --port 9101 <project folder>
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .tools import Approver, Workspace

PROTOCOL_VERSION = "0.3.0"
CARD_PATH = "/.well-known/agent-card.json"
OLD_CARD_PATH = "/.well-known/agent.json"  # earlier spec versions
TOKEN_ENV = "MINICODE_A2A_TOKEN"

ROLES = {
    "retriever": ("MiniCode Retriever", "Finds code in the project: files, functions, classes and usages, "
                  "using a code index, keyword and semantic search.", ["search", "code-navigation"]),
    "coder": ("MiniCode Coder", "Writes new code or changes existing code in the project.", ["coding", "edit"]),
    "debugger": ("MiniCode Debugger", "Runs code and tests, finds the root cause of failures (with "
                 "spectrum-based fault localisation) and fixes them.", ["debugging", "tests"]),
    "reviewer": ("MiniCode Reviewer", "Reviews a code change (diff) for bugs, missed requirements and risky "
                 "code. Answers APPROVE or REQUEST_CHANGES with reasons.", ["review", "quality"]),
    "security": ("MiniCode Security Reviewer", "Checks code and diffs for security problems: injection (SQL, shell, "
                 "path traversal), hard-coded secrets, unsafe eval/exec/pickle, shell=True, weak hashing and "
                 "missing authentication checks. Answers APPROVE or REQUEST_CHANGES with findings.",
                 ["review", "security"]),
    "team": ("MiniCode Team", "The full multi-agent team: plans, finds code, edits, runs the tests, "
             "debugs and reviews.", ["coding", "debugging", "multi-agent"]),
}
TERMINAL = {"completed", "failed", "canceled", "rejected"}
INTERRUPTED = {"input-required", "auth-required"}
# roles that only exist as served agents (not part of the local team): their read-only tools
EXTRA_ROLE_TOOLS = {"security": ["read_file", "get_function", "search_code", "code_outline", "list_files",
                                 "semantic_search"]}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def text_message(text: str, role: str = "user", **extra) -> dict:
    return {"kind": "message", "messageId": uuid.uuid4().hex, "role": role,
            "parts": [{"kind": "text", "text": text}], **extra}


def message_text(msg: dict | None) -> str:
    return "\n".join(p.get("text", "") for p in (msg or {}).get("parts", []) if p.get("kind", "text") == "text")


def task_text(task: dict) -> str:
    """The useful text of a finished task: its artifacts, else the final status message."""
    parts = [message_text(a) for a in task.get("artifacts", [])]
    text = "\n\n".join(p for p in parts if p) or message_text(task.get("status", {}).get("message"))
    return text


def approval_request(task: dict) -> dict | None:
    """The approval a remote agent is waiting for (input-required), if any."""
    for p in (task.get("status", {}).get("message") or {}).get("parts", []):
        if p.get("kind") == "data" and "approval" in (p.get("data") or {}):
            return p["data"]["approval"]
    return None


def approval_answer(msg: dict) -> bool:
    for p in msg.get("parts", []):
        if p.get("kind") == "data" and "approved" in (p.get("data") or {}):
            return bool(p["data"]["approved"])
    return message_text(msg).strip().lower().startswith(("approve", "yes", "allow", "ok"))


class ReadOnlyApprover(Approver):
    """Default for a served agent: it may read the project but not change it or run commands."""

    def approve_edit(self, path, diff):
        return False

    def approve_command(self, cmd):
        return False


class RemoteApprover(Approver):
    """Asks the *calling* agent's user: the task pauses in A2A's input-required state until the client answers."""

    def __init__(self, server: "A2AServer"):
        self.server = server

    def approve_edit(self, path, diff):
        return self.server.ask_client({"kind": "edit", "path": path, "diff": diff})

    def approve_command(self, cmd):
        return self.server.ask_client({"kind": "command", "command": cmd})

    def approve_access(self, folder):
        return False  # a served agent stays inside its project folder


# ================================================================== server
class A2AServer:
    def __init__(self, root: str, role: str = "reviewer", host: str = "127.0.0.1", port: int = 9101,
                 allow_write: bool = False, llm=None, config=None, token: str | None = None,
                 auto_approve: bool = False, approval_timeout: float = 600):
        from .agent import Config, Team
        if role not in ROLES:
            raise ValueError(f"unknown role '{role}' (choose from {', '.join(ROLES)})")
        self.role, self.host, self.port, self.allow_write = role, host, port, allow_write
        self.token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        self.approval_timeout = approval_timeout
        # read-only | writes approved by the caller over A2A (input-required) | writes auto-approved
        self.approval = "read-only" if not allow_write else ("auto" if auto_approve else "ask")
        approver = {"read-only": ReadOnlyApprover(), "ask": RemoteApprover(self), "auto": Approver()}[self.approval]
        self.ws = Workspace(root, approver=approver)
        cfg = config or Config.load(self.ws.root)
        cfg.a2a_agents = {}  # a served agent never delegates onwards (no loops between servers)
        cfg.mcp_servers = {}
        self.team = Team(self.ws, cfg, llm=llm, on_event=self._agent_event)
        self.tasks: dict[str, dict] = {}
        self._run_lock = threading.Lock()  # one task at a time: they share the workspace
        self._cond = threading.Condition()  # task state changes
        self._pending: dict[str, dict] = {}  # task id -> {"event", "answer"} while input-required
        self._current: str | None = None
        self._events: dict[str, list] = {}  # task id -> stream events (status-update / artifact-update)
        self.httpd: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def card(self) -> dict:
        title, desc, tags = ROLES[self.role]
        card = {
            "protocolVersion": PROTOCOL_VERSION,
            "name": title,
            "description": desc + f" Project: {os.path.basename(self.ws.root)}." +
                           ("" if self.allow_write or self.role in ("retriever", "reviewer", "security")
                            else " (read-only: started without --allow-write)"),
            "url": self.url,
            "preferredTransport": "JSONRPC",
            "version": __version__,
            "provider": {"organization": "MiniCode (BAI-7A Agentic AI)", "url": "https://github.com/NaveedShk/MiniCode-Agentic-AI"},
            "capabilities": {"streaming": True, "pushNotifications": False, "stateTransitionHistory": True,
                             "extensions": [{"uri": "https://github.com/NaveedShk/MiniCode-Agentic-AI#approvals",
                                             "description": "File edits and commands pause the task in "
                                                            "input-required until the caller approves them.",
                                             "required": False}] if self.approval == "ask" else []},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [{"id": self.role, "name": title, "description": desc, "tags": tags,
                        "examples": ["Review this diff: ..."] if self.role == "reviewer" else []}],
        }
        if self.token:
            card["securitySchemes"] = {"bearer": {"type": "http", "scheme": "bearer"}}
            card["security"] = [{"bearer": []}]
        return card

    # ---- JSON-RPC ----
    def handle(self, req: dict) -> dict:
        id_, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if req.get("jsonrpc") != "2.0" or not method:
            return _rpc_err(id_, -32600, "Invalid Request")
        if method == "message/send":
            msg = params.get("message") or {}
            blocking = (params.get("configuration") or {}).get("blocking", True)
            tid = msg.get("taskId")
            if tid:  # a reply to a paused task (approval)
                task = self.tasks.get(tid)
                if not task:
                    return _rpc_err(id_, -32001, "Task not found")
                if task["status"]["state"] != "input-required":
                    return _rpc_err(id_, -32602, f"Task is {task['status']['state']}, not waiting for input")
                return _rpc_ok(id_, self.answer(task, msg, blocking))
            text = message_text(msg).strip()
            if not text:
                return _rpc_err(id_, -32602, "message must contain a text part")
            return _rpc_ok(id_, self.submit(text, msg.get("contextId"), blocking))
        if method == "tasks/get":
            task = self.tasks.get(params.get("id", ""))
            if not task:
                return _rpc_err(id_, -32001, "Task not found")
            n = params.get("historyLength")
            if isinstance(n, int):
                task = {**task, "history": task["history"][-n:] if n else []}
            return _rpc_ok(id_, self.snapshot(task) if not isinstance(n, int) else task)
        if method == "tasks/cancel":
            task = self.tasks.get(params.get("id", ""))
            if not task:
                return _rpc_err(id_, -32001, "Task not found")
            if task["status"]["state"] in TERMINAL:
                return _rpc_err(id_, -32002, "Task cannot be canceled")
            self.team.cancel.set()
            pending = self._pending.get(task["id"])
            if pending:  # release a paused approval
                pending["answer"] = False
                pending["event"].set()
            self._set_state(task, "canceled")
            return _rpc_ok(id_, self.snapshot(task))
        if method in ("message/stream", "tasks/resubscribe"):
            return _rpc_err(id_, -32600, f"{method} must be sent as an HTTP request that accepts text/event-stream")
        return _rpc_err(id_, -32601, f"Method not found: {method}")

    def _set_state(self, task: dict, state: str, text: str | None = None, data: dict | None = None):
        with self._cond:
            status = {"state": state, "timestamp": _now()}
            if text is not None:
                status["message"] = text_message(text, "agent", taskId=task["id"], contextId=task["contextId"])
                if data is not None:
                    status["message"]["parts"].append({"kind": "data", "data": data})
            task["status"] = status
            meta = task.setdefault("metadata", {})
            meta.setdefault("stateHistory", []).append(state)
            meta["version"] = meta.get("version", 0) + 1
            self._events.setdefault(task["id"], []).append(
                {"kind": "status-update", "taskId": task["id"], "contextId": task["contextId"],
                 "status": json.loads(json.dumps(status)), "final": state in TERMINAL | INTERRUPTED})
            self._cond.notify_all()

    def _emit(self, task: dict, event: dict):
        with self._cond:
            self._events.setdefault(task["id"], []).append(
                {"taskId": task["id"], "contextId": task["contextId"], **event})
            self._cond.notify_all()

    def _agent_event(self, kind: str, text: str):
        """Live agent steps (tool calls, hand-offs, thoughts) -> streamed status updates while working."""
        task = self.tasks.get(self._current or "")
        if not task or kind not in ("agent", "tool", "thought"):
            return
        msg = text_message(text[:600], "agent", taskId=task["id"], contextId=task["contextId"])
        msg["parts"].append({"kind": "data", "data": {"minicodeEvent": kind}})
        self._emit(task, {"kind": "status-update", "final": False,
                          "status": {"state": "working", "timestamp": _now(), "message": msg}})

    # ---- streaming (message/stream, tasks/resubscribe) ----
    def stream(self, req: dict):
        """Yields JSON-RPC responses, one per Server-Sent Event, until the task finishes or pauses."""
        id_, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if method == "tasks/resubscribe":
            task = self.tasks.get(params.get("id", ""))
            if not task:
                yield _rpc_err(id_, -32001, "Task not found")
                return
            with self._cond:
                start = len(self._events.get(task["id"], []))
            yield _rpc_ok(id_, self.snapshot(task))
            if task["status"]["state"] in TERMINAL:
                return
        else:
            msg = params.get("message") or {}
            tid = msg.get("taskId")
            if tid:  # reply to a paused task (approval), then keep streaming it
                task = self.tasks.get(tid)
                if not task:
                    yield _rpc_err(id_, -32001, "Task not found")
                    return
                if task["status"]["state"] != "input-required":
                    yield _rpc_err(id_, -32602, f"Task is {task['status']['state']}, not waiting for input")
                    return
                with self._cond:
                    start = len(self._events.get(tid, []))
                self.answer(task, msg, blocking=False)
            else:
                text = message_text(msg).strip()
                if not text:
                    yield _rpc_err(id_, -32602, "message must contain a text part")
                    return
                first = self.submit(text, msg.get("contextId"), blocking=False)
                task, start = self.tasks[first["id"]], 1  # event 0 (submitted) is inside the Task object
                yield _rpc_ok(id_, first)
        i = start
        while True:
            with self._cond:
                self._cond.wait_for(lambda: len(self._events.get(task["id"], [])) > i, timeout=15)
                new = json.loads(json.dumps(self._events.get(task["id"], [])[i:]))
            if not new:
                continue  # nothing yet (keeps the loop responsive)
            for ev in new:
                i += 1
                yield _rpc_ok(id_, ev)
                if ev.get("kind") == "status-update" and ev.get("final"):
                    return

    def snapshot(self, task: dict) -> dict:
        with self._cond:
            return json.loads(json.dumps(task))

    def _wait(self, task: dict, after: int) -> dict:
        """Block until the task is finished or paused (input-required) at a version newer than `after`."""
        with self._cond:
            self._cond.wait_for(lambda: task["metadata"]["version"] > after and
                                task["status"]["state"] in TERMINAL | INTERRUPTED)
        return self.snapshot(task)

    def submit(self, text: str, context_id: str | None = None, blocking: bool = True) -> dict:
        tid = uuid.uuid4().hex
        task = {"kind": "task", "id": tid, "contextId": context_id or uuid.uuid4().hex,
                "status": {}, "history": [text_message(text, taskId=tid)], "artifacts": [], "metadata": {}}
        self.tasks[tid] = task
        self._set_state(task, "submitted")
        threading.Thread(target=self._work, args=(task, text), daemon=True).start()
        return self._wait(task, 0) if blocking else self.snapshot(task)

    def run_task(self, text: str, context_id: str | None = None) -> dict:
        return self.submit(text, context_id, True)

    def answer(self, task: dict, msg: dict, blocking: bool = True) -> dict:
        pending = self._pending.get(task["id"])
        approved = approval_answer(msg)
        task["history"].append({**msg, "kind": "message"})
        self._set_state(task, "working", f"{'approved' if approved else 'rejected'} by the caller")
        version = task["metadata"]["version"]
        if pending:
            pending["answer"] = approved
            pending["event"].set()
        return self._wait(task, version) if blocking else self.snapshot(task)

    def ask_client(self, request: dict) -> bool:
        """Called from the agent thread (RemoteApprover): pause the task until the caller answers."""
        tid = self._current
        task = self.tasks.get(tid or "")
        if not task:
            return False
        ev = threading.Event()
        self._pending[tid] = {"event": ev, "answer": False}
        what = f"edit {request['path']}" if request["kind"] == "edit" else f"run `{request.get('command')}`"
        self._set_state(task, "input-required", f"Approval needed: {what}", {"approval": request})
        ok = ev.wait(self.approval_timeout)
        answer = self._pending.pop(tid, {}).get("answer", False)
        return bool(ok and answer)

    def _agent(self):
        from .agent import AgentLoop, Orchestrator, load_prompt
        if self.role == "team":
            return Orchestrator(self.team)
        if self.role in EXTRA_ROLE_TOOLS:
            t = self.team
            tools = {n: t.all_tools[n] for n in EXTRA_ROLE_TOOLS[self.role] if n in t.all_tools}
            return AgentLoop(self.role, load_prompt(self.role), tools, t.llms["reviewer"], t.stats,
                             t.config.max_steps, t.on_event, t.notes, t.cancel)
        return self.team.agent(self.role)

    def _work(self, task: dict, text: str):
        with self._run_lock:
            if task["status"]["state"] == "canceled":
                return
            self.team.cancel.clear()
            self._current = task["id"]
            self._set_state(task, "working")
            n_changes, t0 = len(self.ws.changes), time.time()
            try:
                answer = self._agent().run(text)
            except Exception as e:
                self._set_state(task, "failed", f"{type(e).__name__}: {e}")
                return
            finally:
                self._current = None
        if task["status"]["state"] == "canceled":
            return
        artifacts = [{"artifactId": uuid.uuid4().hex, "name": "answer",
                      "parts": [{"kind": "text", "text": answer}]}]
        if len(self.ws.changes) > n_changes:
            artifacts.append({"artifactId": uuid.uuid4().hex, "name": "diff",
                              "parts": [{"kind": "text", "text": self.ws.session_diff()}]})
        for a in artifacts:
            self._emit(task, {"kind": "artifact-update", "artifact": a, "append": False, "lastChunk": True})
        with self._cond:
            task["artifacts"] = artifacts
            task["history"].append(text_message(answer, "agent", taskId=task["id"], contextId=task["contextId"]))
            task["metadata"]["seconds"] = round(time.time() - t0, 2)
        self._set_state(task, "completed")

    # ---- HTTP ----
    def make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, obj: dict):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _stream(self, req):
                """Server-Sent Events: one JSON-RPC response per event; the connection closes at the end."""
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for resp in server.stream(req):
                        self.wfile.write(f"data: {json.dumps(resp)}\n\n".encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # the client went away; the task keeps running (tasks/resubscribe to follow it)
                except Exception as e:
                    try:
                        self.wfile.write(f"data: {json.dumps(_rpc_err(req.get('id'), -32603, str(e)))}\n\n".encode())
                    except OSError:
                        pass
                self.close_connection = True

            def do_GET(self):
                if self.path in (CARD_PATH, OLD_CARD_PATH):
                    return self._send(200, server.card())
                self._send(404, {"error": "not found"})

            def do_POST(self):
                if server.token and self.headers.get("Authorization", "") != f"Bearer {server.token}":
                    return self._send(401, {"error": "unauthorized"})
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    req = json.loads(self.rfile.read(n) or b"{}")
                except (ValueError, json.JSONDecodeError):
                    return self._send(200, _rpc_err(None, -32700, "Parse error"))
                if req.get("method") in ("message/stream", "tasks/resubscribe"):
                    return self._stream(req)
                try:
                    resp = server.handle(req)
                except Exception as e:
                    resp = _rpc_err(req.get("id"), -32603, f"{type(e).__name__}: {e}")
                self._send(200, resp)

        return Handler

    def start(self, background: bool = False):
        self.httpd = ThreadingHTTPServer((self.host, self.port), self.make_handler())
        self.port = self.httpd.server_address[1]  # port 0 -> a free port
        if background:
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        else:
            self.httpd.serve_forever()

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()


def _rpc_ok(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _rpc_err(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def serve(root: str, role: str, host: str, port: int, allow_write: bool, model: str | None = None,
          auto_approve: bool = False) -> int:
    from .agent import Config
    cfg = Config.load(os.path.abspath(root))
    if model:
        cfg.model = model
    srv = A2AServer(root, role, host, port, allow_write, config=cfg, auto_approve=auto_approve)
    srv.start(background=True)
    print(f"MiniCode A2A agent '{role}' for {srv.ws.root}\n"
          f"  Agent Card: http://{host}:{srv.port}{CARD_PATH}\n"
          f"  Endpoint:   {srv.url}  ({ {'read-only': 'read-only', 'ask': 'edits approved by the caller', 'auto': 'edits auto-approved'}[srv.approval] }"
          f"{', token required' if srv.token else ''})\nPress Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
        print("\nbye")
    return 0


# ================================================================== client
class A2AError(Exception):
    pass


class A2AClient:
    def __init__(self, url: str, token: str | None = None, timeout: float = 600):
        self.url = url if url.endswith("/") else url + "/"
        self.token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        self.timeout = timeout
        self._card: dict | None = None

    def _http(self, url: str, data: dict | None = None, timeout: float | None = None) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, json.dumps(data).encode() if data is not None else None, headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise A2AError(f"{url}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise A2AError(f"cannot reach A2A agent at {url}: {getattr(e, 'reason', e)}") from None

    def card(self) -> dict:
        if self._card is None:
            base = self.url.rstrip("/")
            try:
                self._card = self._http(base + CARD_PATH, timeout=10)
            except A2AError:
                self._card = self._http(base + OLD_CARD_PATH, timeout=10)
            self.url = self._card.get("url") or self.url
        return self._card

    def rpc(self, method: str, params: dict) -> dict:
        resp = self._http(self.url, {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params})
        if "error" in resp:
            raise A2AError(f"{method}: {resp['error'].get('message')} ({resp['error'].get('code')})")
        return resp.get("result", {})

    def send(self, text: str, context_id: str | None = None, approver=None, on_event=None) -> dict:
        """Send a task and wait for the result. If the remote agent pauses for approval (input-required),
        `approver` (MiniCode's Approver: CLI prompt or web approval card) decides and the answer is sent back."""
        msg = text_message(text, **({"contextId": context_id} if context_id else {}))
        result = self.rpc("message/send", {"message": msg, "configuration": {"blocking": True}})
        if result.get("kind") == "message":  # agents may answer with a plain message instead of a task
            return {"kind": "task", "id": "", "status": {"state": "completed", "message": result}, "artifacts": []}
        while True:
            state = result.get("status", {}).get("state")
            if state in TERMINAL or state == "auth-required":
                return result
            if state == "input-required":
                req = approval_request(result)
                ok = False
                if req and approver is not None:
                    who = (self._card or {}).get("name", "remote agent")
                    if on_event:
                        on_event("agent", f"[A2A] {who} asks for approval: "
                                          f"{req.get('path') or req.get('command')}")
                    ok = approver.approve_edit(f"{req['path']}  (remote: {who})", req.get("diff", "")) \
                        if req.get("kind") == "edit" else approver.approve_command(f"{req.get('command')}  (remote: {who})")
                reply = text_message("approve" if ok else "reject", taskId=result["id"], contextId=result.get("contextId"))
                reply["parts"].append({"kind": "data", "data": {"approved": ok}})
                result = self.rpc("message/send", {"message": reply, "configuration": {"blocking": True}})
                continue
            time.sleep(1)  # non-blocking agent: poll until the task finishes or pauses
            result = self.rpc("tasks/get", {"id": result["id"]})

    def supports_streaming(self) -> bool:
        try:
            return bool((self.card().get("capabilities") or {}).get("streaming"))
        except Exception:
            return False

    def _sse(self, method: str, params: dict):
        """POST a streaming request and yield each event's `result` (raises on a JSON-RPC error)."""
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = json.dumps({"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                if "text/event-stream" not in (r.headers.get("Content-Type") or ""):
                    resp = json.loads(r.read() or b"{}")  # server answered with plain JSON
                    if "error" in resp:
                        raise A2AError(f"{method}: {resp['error'].get('message')}")
                    yield resp.get("result", {})
                    return
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    resp = json.loads(line[5:].strip() or "{}")
                    if "error" in resp:
                        raise A2AError(f"{method}: {resp['error'].get('message')} ({resp['error'].get('code')})")
                    yield resp.get("result", {})
        except urllib.error.HTTPError as e:
            raise A2AError(f"{self.url}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise A2AError(f"cannot reach A2A agent at {self.url}: {getattr(e, 'reason', e)}") from None

    def stream(self, text: str, context_id: str | None = None, approver=None, on_event=None,
               label: str = "") -> dict:
        """Like send(), over message/stream: every step of the remote agent is passed to `on_event` live
        (kinds agent / tool / thought, as from a local agent). Approvals work the same way."""
        who = label or (self._card or {}).get("name", "remote agent")
        msg = text_message(text, **({"contextId": context_id} if context_id else {}))
        task: dict = {}
        while True:
            for ev in self._sse("message/stream", {"message": msg}):
                kind = ev.get("kind")
                if kind == "task":
                    task = ev
                elif kind == "message":  # a direct answer without a task
                    return {"kind": "task", "id": "", "status": {"state": "completed", "message": ev}, "artifacts": []}
                elif kind == "artifact-update":
                    task.setdefault("artifacts", []).append(ev["artifact"])
                elif kind == "status-update":
                    status = ev.get("status", {})
                    m = status.get("message") or {}
                    step = next((p["data"]["minicodeEvent"] for p in m.get("parts", [])
                                 if p.get("kind") == "data" and "minicodeEvent" in (p.get("data") or {})), None)
                    if step and on_event:  # a live step of the remote agent
                        on_event(step, message_text(m) if step != "agent" else f"[A2A {who}] {message_text(m)}")
                        continue
                    task["status"] = status
                    if on_event and status.get("state") in ("working", "input-required", "failed", "canceled"):
                        note = message_text(m)
                        on_event("agent", f"[A2A {who}] {status['state']}" + (f": {note}" if note else ""))
                    if ev.get("final"):
                        break
            state = task.get("status", {}).get("state")
            if state != "input-required":
                return task
            req = approval_request(task)
            ok = False
            if req and approver is not None:
                ok = approver.approve_edit(f"{req['path']}  (remote: {who})", req.get("diff", "")) \
                    if req.get("kind") == "edit" else approver.approve_command(f"{req.get('command')}  (remote: {who})")
            msg = text_message("approve" if ok else "reject", taskId=task["id"], contextId=task.get("contextId"))
            msg["parts"].append({"kind": "data", "data": {"approved": ok}})

    def ask(self, text: str, approver=None, on_event=None, label: str = "") -> str:
        if on_event is not None and self.supports_streaming():
            task = self.stream(text, approver=approver, on_event=on_event, label=label)
        else:
            task = self.send(text, approver=approver, on_event=on_event)
        state = task.get("status", {}).get("state")
        body = task_text(task)
        if state != "completed":
            return f"Error: remote agent task {state}: {body}"
        return body

    def skills_tags(self) -> set[str]:
        try:
            return {t for sk in self.card().get("skills", []) for t in sk.get("tags", [])}
        except Exception:
            return set()
