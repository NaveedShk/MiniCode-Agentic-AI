"""MCP (Model Context Protocol) support - standard library only.

Server (MiniCode's code intelligence for any MCP client: Claude Code, Claude Desktop, Cursor, ...)
  * tools      - list_files, read_file, search_code, get_function, semantic_search, code_outline, locate_fault
                 (+ edit_file, write_file, run_command, minicode_task with --allow-write)
  * resources  - code outline, file list, MINICODE.md, fault report, session diff, any file (template)
  * prompts    - fix-failing-tests, review-diff, explain-code, find-code, security-review
  * progress   - notifications/progress for long tools when the client sends a progressToken
  * cancel     - notifications/cancelled stops a running call (minicode_task stops its agents)
  * transports - stdio (one JSON message per line) and Streamable HTTP (POST /mcp, Mcp-Session-Id,
                 Origin check, optional bearer token MINICODE_MCP_TOKEN)

Client (external MCP servers for MiniCode's agents, configured in minicode.json "mcp_servers")
  * stdio servers ({"command": ..., "args": [...]}) and HTTP servers ({"url": "http://.../mcp"})
  * each tool -> MiniCode Tool "mcp__<server>__<tool>", only for the agents listed in "agents"
  * every call needs the user's approval, except tools in the server's "allow" list ("*" = all)
  * resources -> an extra "mcp__<server>__read_resource" tool; prompts are listed in the web UI
  * progress is shown live; the Stop button cancels a running call

Run:  python -m minicode --mcp-server <folder> [--allow-write] [--mcp-http --port 8790]
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import urlparse

from . import __version__
from .tools import Approver, Tool, Workspace, build_tools, call_tool, truncate

SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]  # newest first
READ_ONLY_TOOLS = ["list_files", "read_file", "search_code", "get_function", "semantic_search",
                   "code_outline", "locate_fault"]
WRITE_TOOLS = ["edit_file", "write_file", "run_command"]
TOKEN_ENV = "MINICODE_MCP_TOKEN"
LONG_TOOLS = {"locate_fault": "running the tests with line coverage", "minicode_task": "starting the agent team",
              "semantic_search": "embedding the query", "run_command": "running the command"}


class MCPError(Exception):
    pass


def _err(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _ok(id_, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _text(s: str) -> dict:
    return {"type": "text", "text": s}


# ================================================================== server
PROMPTS = {
    "fix-failing-tests": {
        "description": "Find and fix the cause of the failing tests, using fault localisation first.",
        "arguments": [],
        "text": "Some tests in this project fail. First call locate_fault to rank the most suspicious lines and "
                "see the runtime values at the failure. Read those lines, find the root cause, fix the code (not "
                "the tests unless a test is clearly wrong), and run the tests again to confirm."},
    "review-diff": {
        "description": "Review a code change for bugs, missed requirements and risky code.",
        "arguments": [{"name": "diff", "description": "unified diff (empty = this server's session diff)",
                       "required": False},
                      {"name": "goal", "description": "what the change should achieve", "required": False}],
        "text": "Review this change{goal}. Check correctness, edge cases, missed requirements and risky code. "
                "Answer VERDICT: APPROVE or VERDICT: REQUEST_CHANGES, then list the issues.\n\n{diff}"},
    "explain-code": {
        "description": "Explain what a function or class does, with its code.",
        "arguments": [{"name": "name", "description": "function or class name", "required": True}],
        "text": "Explain what `{name}` does, step by step, including its inputs, outputs, side effects and "
                "edge cases.\n\n{code}"},
    "find-code": {
        "description": "Find the code that handles something, by meaning.",
        "arguments": [{"name": "query", "description": "what you are looking for", "required": True}],
        "text": "Find where this project handles: {query}\nStart with semantic_search, confirm with "
                "get_function or read_file, and answer with file paths and line numbers.\n\nCandidates:\n{hits}"},
    "security-review": {
        "description": "Check code for security problems (injection, secrets, unsafe calls, auth bypass).",
        "arguments": [{"name": "path", "description": "file to check (empty = whole project outline)",
                       "required": False}],
        "text": "Do a security review of {target}. Look for injection (SQL, shell, path traversal), hard-coded "
                "secrets, unsafe eval/exec/pickle/yaml.load, subprocess with shell=True, weak hashing, missing "
                "authentication or authorisation checks and unvalidated input. For each finding give file, line, "
                "severity (high/medium/low) and a fix.\n\n{content}"},
}


class MCPServer:
    """Handles MCP JSON-RPC messages. `handle()` is transport-independent (used directly by the tests)."""

    def __init__(self, root: str, allow_write: bool = False, model: str | None = None):
        self.allow_write = allow_write
        self.ws = Workspace(root, approver=Approver())  # headless: outside-folder access is denied
        self.ws.embedding = "auto"
        self.all = build_tools(self.ws)
        names = READ_ONLY_TOOLS + (WRITE_TOOLS if allow_write else [])
        self.tools: dict[str, Tool] = {n: self.all[n] for n in names if n in self.all}
        self.model = model
        self._ctx = threading.local()  # per-call progress function + cancel event
        self.running: dict = {}        # request id -> cancel Event
        self.cancelled: set = set()
        if allow_write:
            self.tools["minicode_task"] = Tool(
                "minicode_task",
                "Give a coding task to MiniCode's multi-agent team (Orchestrator -> Retriever, Coder, Debugger, "
                "Reviewer). It edits the project, runs the tests, fixes failures and returns a summary + diff.",
                {"type": "object", "properties": {"task": {"type": "string", "description": "What to do"}},
                 "required": ["task"]},
                self._run_team)

    # ---- helpers available to tools during a call ----
    def progress(self, message: str, done: float | None = None, total: float | None = None):
        fn = getattr(self._ctx, "progress", None)
        if fn:
            fn(message, done, total)

    def _run_team(self, task: str) -> str:
        from .agent import Config, Orchestrator, Team
        cfg = Config.load(self.ws.root)
        cfg.mcp_servers, cfg.a2a_agents = {}, {}  # no onward connections from a served team
        if self.model:
            cfg.model = self.model
        steps = [0]

        def on_event(kind, text):
            if kind == "agent":
                steps[0] += 1
                self.progress(text, steps[0])

        team = Team(self.ws, cfg, on_event=on_event)
        cancel = getattr(self._ctx, "cancel", None)
        if cancel:  # forward the client's cancellation to the agents
            def watch():
                while not cancel.wait(0.3):
                    if getattr(team, "_done", False):
                        return
                team.cancel.set()
            threading.Thread(target=watch, daemon=True).start()
        try:
            answer = Orchestrator(team).run(task)
        finally:
            team._done = True
        return f"{answer}\n\n--- diff ---\n{self.ws.session_diff()}"

    # ---- tools ----
    def tool_list(self) -> list[dict]:
        out = []
        for t in self.tools.values():
            spec = {"name": t.name, "description": t.description, "inputSchema": t.parameters}
            if t.name in READ_ONLY_TOOLS:
                spec["annotations"] = {"readOnlyHint": True, "openWorldHint": False}
            elif t.name in WRITE_TOOLS or t.name == "minicode_task":
                spec["annotations"] = {"readOnlyHint": False, "destructiveHint": t.name != "minicode_task"}
            out.append(spec)
        return out

    # ---- resources ----
    def resource_list(self) -> list[dict]:
        items = [("minicode://project/outline", "Code outline", "Every function and class with line numbers"),
                 ("minicode://project/files", "File list", "Files in the project folder"),
                 ("minicode://project/fault-report", "Fault localisation report",
                  "Runs the tests with coverage and ranks the most suspicious lines (takes a few seconds)"),
                 ("minicode://session/diff", "Session diff", "Changes made through this server so far")]
        if os.path.isfile(os.path.join(self.ws.root, "MINICODE.md")):
            items.insert(2, ("minicode://project/notes", "MINICODE.md", "The project's instructions for agents"))
        return [{"uri": u, "name": n, "description": d, "mimeType": "text/plain"} for u, n, d in items]

    def read_resource(self, uri: str) -> str:
        if uri == "minicode://project/outline":
            return self.all["code_outline"].fn()
        if uri == "minicode://project/files":
            return self.all["list_files"].fn(".", "*", 1000)
        if uri == "minicode://project/notes":
            with open(os.path.join(self.ws.root, "MINICODE.md"), encoding="utf-8") as fh:
                return fh.read()
        if uri == "minicode://project/fault-report":
            self.progress(LONG_TOOLS["locate_fault"], 0, 1)
            return self.all["locate_fault"].fn()
        if uri == "minicode://session/diff":
            return self.ws.session_diff()
        if uri.startswith("minicode://file/"):
            full = self.ws.resolve(uri[len("minicode://file/"):], ask=False)
            with open(full, encoding="utf-8", errors="replace") as fh:
                return truncate(fh.read(), 200_000)
        raise KeyError(uri)

    # ---- prompts ----
    @staticmethod
    def prompt_list() -> list[dict]:
        return [{"name": n, "description": p["description"], "arguments": p["arguments"]} for n, p in PROMPTS.items()]

    def get_prompt(self, name: str, args: dict) -> dict:
        p = PROMPTS[name]
        missing = [a["name"] for a in p["arguments"] if a.get("required") and not args.get(a["name"])]
        if missing:
            raise ValueError(f"missing required argument(s): {', '.join(missing)}")
        if name == "fix-failing-tests":
            text = p["text"]
        elif name == "review-diff":
            text = p["text"].format(goal=f" (goal: {args['goal']})" if args.get("goal") else "",
                                    diff=args.get("diff") or self.ws.session_diff())
        elif name == "explain-code":
            text = p["text"].format(name=args["name"], code=self.all["get_function"].fn(args["name"]))
        elif name == "find-code":
            hits = self.all["search_code"].fn(re.escape(args["query"].split()[0]))[:3000] if args["query"].split() else ""
            text = p["text"].format(query=args["query"], hits=hits)
        else:
            path = args.get("path") or ""
            content = self.all["read_file"].fn(path) if path else self.all["code_outline"].fn()
            text = p["text"].format(target=f"`{path}`" if path else "this project", content=content)
        return {"description": p["description"], "messages": [{"role": "user", "content": _text(text)}]}

    # ---- JSON-RPC ----
    def handle(self, msg: dict, notify: Callable[[dict], None] | None = None) -> dict | None:
        """One JSON-RPC message in -> response out (None for notifications and cancelled calls).
        `notify` sends server->client notifications (progress) on the same transport."""
        method, id_ = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if method == "notifications/cancelled":
            rid = params.get("requestId")
            self.cancelled.add(rid)
            ev = self.running.get(rid)
            if ev:
                ev.set()
            return None
        if id_ is None:  # other notifications (e.g. notifications/initialized) - nothing to answer
            return None
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _ok(id_, {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False},
                                 "prompts": {"listChanged": False}},
                "serverInfo": {"name": "minicode", "title": "MiniCode", "version": __version__},
                "instructions": "MiniCode code-intelligence tools for the project at " + self.ws.root +
                                ". Use semantic_search to find code by meaning and locate_fault to rank the "
                                "lines most likely to cause failing tests.",
            })
        if method == "ping":
            return _ok(id_, {})
        if method == "tools/list":
            return _ok(id_, {"tools": self.tool_list()})
        if method == "resources/list":
            return _ok(id_, {"resources": self.resource_list()})
        if method == "resources/templates/list":
            return _ok(id_, {"resourceTemplates": [{"uriTemplate": "minicode://file/{path}", "name": "Project file",
                                                    "description": "Any file in the project folder (relative path)",
                                                    "mimeType": "text/plain"}]})
        if method == "resources/read":
            uri = params.get("uri", "")
            try:
                with self._call_context(id_, params, notify):
                    text = self.read_resource(uri)
            except KeyError:
                return _err(id_, -32002, f"Resource not found: {uri}")
            except (PermissionError, FileNotFoundError, IsADirectoryError) as e:
                return _err(id_, -32002, str(e))
            return _ok(id_, {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]})
        if method == "prompts/list":
            return _ok(id_, {"prompts": self.prompt_list()})
        if method == "prompts/get":
            name = params.get("name", "")
            if name not in PROMPTS:
                return _err(id_, -32602, f"Unknown prompt: {name}")
            try:
                return _ok(id_, self.get_prompt(name, params.get("arguments") or {}))
            except ValueError as e:
                return _err(id_, -32602, str(e))
        if method == "tools/call":
            name = params.get("name", "")
            if name not in self.tools:
                return _err(id_, -32602, f"Unknown tool: {name}")
            with self._call_context(id_, params, notify):
                if name in LONG_TOOLS:
                    self.progress(LONG_TOOLS[name], 0)
                text = call_tool(self.tools, name, params.get("arguments") or {})
            if id_ in self.cancelled:  # the client gave up on this call: no response (spec)
                self.cancelled.discard(id_)
                return None
            return _ok(id_, {"content": [_text(text)], "isError": text.startswith("Error")})
        return _err(id_, -32601, f"Method not found: {method}")

    def _call_context(self, id_, params, notify):
        server = self

        class Ctx:
            def __enter__(self):
                token = (params.get("_meta") or {}).get("progressToken")
                cancel = threading.Event()
                server.running[id_] = cancel
                server._ctx.cancel = cancel
                server._ctx.progress = None
                if token is not None and notify:
                    def progress(message, done=None, total=None):
                        p = {"progressToken": token, "progress": done if done is not None else 0, "message": message}
                        if total is not None:
                            p["total"] = total
                        notify({"jsonrpc": "2.0", "method": "notifications/progress", "params": p})
                    server._ctx.progress = progress

            def __exit__(self, *exc):
                server.running.pop(id_, None)
                server._ctx.progress = server._ctx.cancel = None
                return False

        return Ctx()

    # ---- stdio transport ----
    def serve_stdio(self, inp=None, out=None):
        inp = inp or sys.stdin
        out = out or sys.stdout
        lock = threading.Lock()
        workers: list[threading.Thread] = []

        def write(obj):
            with lock:
                out.write(json.dumps(obj) + "\n")
                out.flush()

        def run(msg):
            try:
                resp = self.handle(msg, write)
            except Exception as e:  # never crash the server
                resp = _err(msg.get("id"), -32603, f"{type(e).__name__}: {e}")
            if resp is not None:
                write(resp)

        while True:
            line = inp.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                write(_err(None, -32700, "Parse error"))
                continue
            if msg.get("method") in ("tools/call", "resources/read"):  # slow: run aside, keep reading (cancel)
                t = threading.Thread(target=run, args=(msg,), daemon=True)
                t.start()
                workers.append(t)
            else:
                run(msg)
        for t in workers:  # input closed: let running calls finish
            t.join(timeout=300)

    # ---- Streamable HTTP transport ----
    def http_handler(self, token: str = ""):
        server, sessions = self, set()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, headers=None):
                body = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(code)
                if obj is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _guard(self) -> bool:
                if urlparse(self.path).path != "/mcp":
                    self._send(404, {"error": "not found (use /mcp)"})
                    return False
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).hostname not in ("localhost", "127.0.0.1", "::1"):
                    self._send(403, {"error": "origin not allowed"})  # DNS-rebinding protection
                    return False
                if token and self.headers.get("Authorization", "") != f"Bearer {token}":
                    self._send(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
                    return False
                return True

            def do_GET(self):  # no server-initiated stream
                if self._guard():
                    self._send(405, None, {"Allow": "POST, DELETE"})

            def do_DELETE(self):
                if self._guard():
                    sessions.discard(self.headers.get("Mcp-Session-Id"))
                    self._send(200, {})

            def do_POST(self):
                if not self._guard():
                    return
                try:
                    msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                except (ValueError, json.JSONDecodeError):
                    return self._send(400, _err(None, -32700, "Parse error"))
                if isinstance(msg, list):
                    return self._send(400, _err(None, -32600, "Batching is not supported"))
                sid = self.headers.get("Mcp-Session-Id")
                headers = {}
                if msg.get("method") == "initialize":
                    sid = uuid.uuid4().hex
                    sessions.add(sid)
                    headers["Mcp-Session-Id"] = sid
                elif sid and sid not in sessions:
                    return self._send(404, _err(msg.get("id"), -32001, "Session not found"))
                try:
                    resp = server.handle(msg)  # progress needs an SSE response; plain JSON here
                except Exception as e:
                    resp = _err(msg.get("id"), -32603, f"{type(e).__name__}: {e}")
                if resp is None:
                    return self._send(202, None, headers)
                self._send(200, resp, headers)

        return Handler

    def serve_http(self, host: str = "127.0.0.1", port: int = 8790, token: str = "", background: bool = False):
        self.httpd = ThreadingHTTPServer((host, port), self.http_handler(token))
        self.port = self.httpd.server_address[1]
        if background:
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        else:
            self.httpd.serve_forever()


def serve(root: str, allow_write: bool = False, model: str | None = None, http: bool = False,
          host: str = "127.0.0.1", port: int = 8790) -> int:
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    proto_out = sys.stdout
    sys.stdout = sys.stderr  # stdout belongs to the protocol: route any stray print() to stderr
    server = MCPServer(root, allow_write, model)
    mode = "read-write" if allow_write else "read-only"
    if http:
        token = os.environ.get(TOKEN_ENV, "")
        print(f"MiniCode MCP server (HTTP): http://{host}:{port}/mcp  {server.ws.root} ({len(server.tools)} tools, "
              f"{mode}{', token required' if token else ''})\nPress Ctrl+C to stop.", file=sys.stderr)
        try:
            server.serve_http(host, port, token)
        except KeyboardInterrupt:
            pass
        return 0
    print(f"MiniCode MCP server (stdio): {server.ws.root} ({len(server.tools)} tools, {mode})", file=sys.stderr)
    server.serve_stdio(sys.stdin, proto_out)
    return 0


# ================================================================== client
_NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")


def tool_name(server: str, tool: str) -> str:
    """mcp__<server>__<tool>, restricted to the characters every LLM API accepts, max 64 chars."""
    return _NAME_OK.sub("_", f"mcp__{server}__{tool}")[:64]


class MCPClient:
    """Base client: handshake, listing, calls with progress + cancellation. Subclasses provide the transport."""
    transport = "?"

    def __init__(self, name: str, timeout: float = 120):
        self.name, self.timeout = name, timeout
        self.server_info: dict = {}
        self.capabilities: dict = {}
        self.instructions = ""
        self.tools: list[dict] = []
        self.resources: list[dict] = []
        self.prompts: list[dict] = []
        self.allowed: set[str] = set()  # tools that run without asking ("*" = all)
        self._next_id = 0
        self._id_lock = threading.Lock()

    def _new_id(self) -> int:
        with self._id_lock:
            self._next_id += 1
            return self._next_id

    # transport hooks
    def _exchange(self, msg: dict, on_progress=None, cancel: threading.Event | None = None) -> dict:
        raise NotImplementedError

    def _notify(self, method: str, params: dict | None = None):
        raise NotImplementedError

    def request(self, method: str, params: dict | None = None, on_progress=None,
                cancel: threading.Event | None = None) -> dict:
        params = dict(params or {})
        if on_progress:
            params["_meta"] = {"progressToken": uuid.uuid4().hex}
        msg = self._exchange({"jsonrpc": "2.0", "id": self._new_id(), "method": method, "params": params},
                             on_progress, cancel)
        if "error" in msg:
            raise MCPError(f"{self.name}: {msg['error'].get('message')}")
        return msg.get("result", {})

    def start(self) -> "MCPClient":
        init = self.request("initialize", {"protocolVersion": SUPPORTED_VERSIONS[0], "capabilities": {},
                                           "clientInfo": {"name": "minicode", "version": __version__}})
        self.server_info = init.get("serverInfo", {})
        self.capabilities = init.get("capabilities", {})
        self.instructions = init.get("instructions", "")
        self._notify("notifications/initialized")
        self.tools = self.request("tools/list").get("tools", []) if "tools" in self.capabilities else []
        if "resources" in self.capabilities:
            self.resources = self.request("resources/list").get("resources", [])
        if "prompts" in self.capabilities:
            self.prompts = self.request("prompts/list").get("prompts", [])
        return self

    @staticmethod
    def _content_text(items: list[dict]) -> str:
        out = []
        for c in items:
            if c.get("type") == "text" or "text" in c:
                out.append(c.get("text", ""))
            elif c.get("type") == "resource":
                out.append(c.get("resource", {}).get("text", "[binary resource]"))
            else:
                out.append(f"[{c.get('type')} content]")
        return "\n".join(out)

    def call(self, tool: str, arguments: dict, on_progress=None, cancel=None) -> str:
        res = self.request("tools/call", {"name": tool, "arguments": arguments}, on_progress, cancel)
        text = self._content_text(res.get("content", []))
        return ("Error: " + text) if res.get("isError") and not text.startswith("Error") else text

    def read_resource(self, uri: str) -> str:
        return self._content_text(self.request("resources/read", {"uri": uri}).get("contents", []))

    def get_prompt(self, name: str, arguments: dict | None = None) -> str:
        res = self.request("prompts/get", {"name": name, "arguments": arguments or {}})
        return "\n\n".join(self._content_text([m.get("content", {})]) for m in res.get("messages", []))

    def is_allowed(self, tool: str) -> bool:
        return "*" in self.allowed or tool in self.allowed

    def as_tools(self, approve: Callable[[str], bool] | None = None, on_event=None,
                 cancel: threading.Event | None = None) -> dict[str, Tool]:
        """Wrap each server tool as a MiniCode Tool. Tools not in the allowlist ask `approve(text)` first."""
        out = {}

        def progress(remote):
            if not on_event:
                return None
            return lambda p: on_event("agent", f"[MCP {self.name}.{remote}] {p.get('message') or ''} "
                                               f"{'(%s/%s)' % (p.get('progress'), p['total']) if p.get('total') else ''}".rstrip())

        for spec in self.tools:
            remote = spec["name"]
            local = tool_name(self.name, remote)

            def fn(_remote=remote, **kwargs) -> str:
                if not self.is_allowed(_remote) and approve and \
                        not approve(f"[MCP] {self.name}.{_remote} {json.dumps(kwargs)[:200]}"):
                    return "Error: the user did not allow this MCP tool call."
                if on_event:
                    on_event("agent", f"[MCP] calling {self.name}.{_remote}")
                return self.call(_remote, kwargs, progress(_remote), cancel)

            schema = dict(spec.get("inputSchema") or {"type": "object", "properties": {}})
            schema.setdefault("properties", {})
            desc = f"[MCP server '{self.name}'] " + (spec.get("description") or remote)
            out[local] = Tool(local, desc[:1000], schema, fn)
        if self.resources:
            local = tool_name(self.name, "read_resource")
            listing = "; ".join(f"{r['uri']} ({r.get('name', '')})" for r in self.resources[:20])

            def read(uri: str) -> str:
                return truncate(self.read_resource(uri))

            out[local] = Tool(local, f"[MCP server '{self.name}'] Read a resource by URI. Available: {listing}"[:1000],
                              {"type": "object", "properties": {"uri": {"type": "string"}}, "required": ["uri"]}, read)
        return out

    def summary(self) -> dict:
        return {"name": self.name, "transport": self.transport, "server": self.server_info,
                "instructions": self.instructions[:500],
                "tools": [{"name": t["name"], "description": (t.get("description") or "")[:200],
                           "allowed": self.is_allowed(t["name"]),
                           "readOnly": (t.get("annotations") or {}).get("readOnlyHint")} for t in self.tools],
                "resources": [{"uri": r["uri"], "name": r.get("name", "")} for r in self.resources],
                "prompts": [{"name": p["name"], "description": p.get("description", ""),
                             "arguments": p.get("arguments", [])} for p in self.prompts]}

    def close(self):
        pass


class StdioMCPClient(MCPClient):
    """Talks to an MCP server started as a subprocess (stdin/stdout)."""
    transport = "stdio"

    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict | None = None,
                 cwd: str | None = None, timeout: float = 120):
        super().__init__(name, timeout)
        self.proc = subprocess.Popen([command, *(args or [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, cwd=cwd, env={**os.environ, **(env or {})},
                                     text=True, encoding="utf-8", bufsize=1)
        self._waiting: dict = {}   # id -> Queue for the response
        self._progress: dict = {}  # progressToken -> callback
        self._write_lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # ignore non-protocol output
            if "id" in msg and ("result" in msg or "error" in msg):
                q = self._waiting.get(msg["id"])
                if q:
                    q.put(msg)
            elif msg.get("method") == "notifications/progress":
                cb = self._progress.get((msg.get("params") or {}).get("progressToken"))
                if cb:
                    try:
                        cb(msg["params"])
                    except Exception:
                        pass
        for q in list(self._waiting.values()):  # server exited
            q.put(None)

    def _send(self, msg: dict):
        if self.proc.poll() is not None:
            raise MCPError(f"MCP server '{self.name}' is not running")
        with self._write_lock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def _notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def _exchange(self, msg, on_progress=None, cancel=None):
        rid, q = msg["id"], queue.Queue()
        token = (msg["params"].get("_meta") or {}).get("progressToken")
        self._waiting[rid] = q
        if token and on_progress:
            self._progress[token] = on_progress
        try:
            self._send(msg)
            deadline = time.time() + self.timeout
            while True:
                if cancel is not None and cancel.is_set():
                    self._notify("notifications/cancelled", {"requestId": rid, "reason": "stopped by the user"})
                    raise MCPError(f"{self.name}: call cancelled by the user")
                try:
                    resp = q.get(timeout=0.25)
                except queue.Empty:
                    if time.time() > deadline:
                        self._notify("notifications/cancelled", {"requestId": rid, "reason": "timeout"})
                        raise MCPError(f"MCP server '{self.name}' did not answer {msg['method']} in {self.timeout}s")
                    continue
                if resp is None:
                    raise MCPError(f"MCP server '{self.name}' exited")
                return resp
        finally:
            self._waiting.pop(rid, None)
            self._progress.pop(token, None)

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(5)
            self.proc.stdout.close()
        except Exception:
            pass


class HttpMCPClient(MCPClient):
    """Talks to an MCP server over Streamable HTTP (JSON or SSE responses)."""
    transport = "http"

    def __init__(self, name: str, url: str, token: str = "", headers: dict | None = None, timeout: float = 120):
        super().__init__(name, timeout)
        self.url, self.token, self.headers = url, token, dict(headers or {})
        self.session_id = ""

    def _post(self, msg: dict, on_progress=None) -> dict | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": SUPPORTED_VERSIONS[0], **self.headers}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(self.url, json.dumps(msg).encode(), headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                self.session_id = r.headers.get("Mcp-Session-Id") or self.session_id
                if r.status == 202:
                    return None
                if "text/event-stream" in (r.headers.get("Content-Type") or ""):
                    for raw in r:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        ev = json.loads(line[5:].strip() or "{}")
                        if ev.get("id") == msg.get("id") and ("result" in ev or "error" in ev):
                            return ev
                        if ev.get("method") == "notifications/progress" and on_progress:
                            on_progress(ev.get("params") or {})
                    raise MCPError(f"{self.name}: stream ended without a response")
                body = r.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            raise MCPError(f"{self.name}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise MCPError(f"cannot reach MCP server '{self.name}' at {self.url}: {getattr(e, 'reason', e)}") from None

    def _notify(self, method, params=None):
        self._post({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def _exchange(self, msg, on_progress=None, cancel=None):
        if cancel is None:
            return self._post(msg, on_progress)
        box: dict = {}

        def run():
            try:
                box["resp"] = self._post(msg, on_progress)
            except Exception as e:
                box["err"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()
        while t.is_alive():
            t.join(0.25)
            if cancel.is_set() and t.is_alive():
                self._notify("notifications/cancelled", {"requestId": msg["id"], "reason": "stopped by the user"})
                raise MCPError(f"{self.name}: call cancelled by the user")
        if "err" in box:
            raise box["err"]
        return box.get("resp") or {}

    def close(self):
        if self.session_id:
            try:
                req = urllib.request.Request(self.url, method="DELETE", headers={
                    "Mcp-Session-Id": self.session_id, **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass


def connect(name: str, spec: dict, root: str) -> MCPClient:
    """Create + start a client from one minicode.json "mcp_servers" entry."""
    timeout = spec.get("timeout", 120)
    if spec.get("url"):
        client: MCPClient = HttpMCPClient(name, spec["url"], spec.get("token") or os.environ.get(TOKEN_ENV, ""),
                                          spec.get("headers"), timeout)
    else:
        args = [a.replace("${project}", root) for a in spec.get("args", [])]
        command, env = spec["command"], dict(spec.get("env") or {})
        if command == "python":
            command = sys.executable  # same interpreter as MiniCode, and `-m minicode` works from any folder
            pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [pkg_parent, os.environ.get("PYTHONPATH")]))
        client = StdioMCPClient(name, command, args, env, spec.get("cwd") or root, timeout)
    try:
        client.start()
    except Exception:
        client.close()
        raise
    allow = spec.get("allow", [])
    client.allowed = {"*"} if allow in ("*", True) else set(allow)
    return client


def connect_all(servers: dict, root: str, on_event=None) -> list[MCPClient]:
    """Start every server listed in minicode.json "mcp_servers". A server that fails is skipped (reported)."""
    clients = []
    for name, spec in (servers or {}).items():
        if spec.get("disabled"):
            continue
        try:
            clients.append(connect(name, spec, root))
            c = clients[-1]
            if on_event:
                on_event("agent", f"MCP server '{name}' connected ({c.transport}: {len(c.tools)} tools, "
                                  f"{len(c.resources)} resources, {len(c.prompts)} prompts)")
        except Exception as e:
            if on_event:
                on_event("agent", f"MCP server '{name}' failed to start: {e}")
    return clients
