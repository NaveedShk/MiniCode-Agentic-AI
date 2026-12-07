"""MiniCode web frontend: a local server + single-page UI.

    python -m minicode.web [project_path] [--port 8765] [-m MODEL] [--no-browser]

Standard library only. Binds to 127.0.0.1 and rejects requests whose Host / Origin is not
this server (protects against other websites driving the agent via CSRF / DNS rebinding).
Live agent activity is pushed to the browser with Server-Sent Events (/api/events).
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import queue
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .agent import Config, Orchestrator, SingleAgent, Team
from .index import BACKEND, SKIP_DIRS
from .llm import PRESETS, LLMError, make_provider
from .sessions import SessionStore, sanitize_events
from .tools import Approver, Workspace

DEMO_SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval", "sample_project")
DEMO_COPY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "demo_project")


class NoProject(Exception):
    pass

STATIC = os.path.join(os.path.dirname(__file__), "web_static")
MAX_FILE_BYTES = 400_000

# Native "choose folder" dialog. Browsers never reveal real folder paths to web pages, but this server
# runs on the user's own machine, so it opens the OS dialog itself (Tk, in a separate process so it can
# never block or crash the server) and returns the chosen path.
FOLDER_PICKER = r'''
import sys, tkinter as tk
from tkinter import filedialog
root = tk.Tk(); root.withdraw()
root.attributes("-topmost", True); root.update()
path = filedialog.askdirectory(parent=root, title=sys.argv[1], initialdir=sys.argv[2] or None, mustexist=True)
root.destroy()
sys.stdout.write(path or "")
'''
_picker_lock = threading.Lock()


def pick_folder(title: str, initial: str = "") -> str | None:
    """Open the OS folder dialog; returns the chosen folder or None if cancelled / unavailable."""
    if not _picker_lock.acquire(blocking=False):
        raise RuntimeError("A folder dialog is already open - check your taskbar.")
    try:
        import subprocess
        r = subprocess.run([sys.executable, "-c", FOLDER_PICKER, title, initial], capture_output=True,
                           text=True, timeout=900)
        path = r.stdout.strip()
        if not path and r.returncode != 0:
            raise RuntimeError("Could not open the folder dialog: " + (r.stderr.strip()[-200:] or "unknown error"))
        return os.path.normpath(path) if path else None
    finally:
        _picker_lock.release()


class Hub:
    """Broadcasts events to every connected browser and keeps a replayable session history."""

    def __init__(self):
        self.clients: list[queue.Queue] = []
        self.history: list[dict] = []
        self.lock = threading.Lock()
        self.seq = itertools.count(1)

    def publish(self, event: dict):
        event = {"seq": next(self.seq), "ts": time.time(), **event}
        with self.lock:
            self.history.append(event)
            if len(self.history) > 3000:
                self.history = self.history[-3000:]
            for q in self.clients:
                q.put(event)

    def signal(self, event: dict):
        """Send a control event to connected browsers without storing it in the transcript."""
        event = {"seq": next(self.seq), "ts": time.time(), **event}
        with self.lock:
            for q in self.clients:
                q.put(event)

    def replace_history(self, events: list[dict]):
        with self.lock:
            self.history = list(events)

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.history)

    def subscribe(self) -> tuple[queue.Queue, list[dict]]:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.clients.append(q)
            return q, list(self.history)

    def unsubscribe(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)


class WebApprover(Approver):
    """Asks the browser to approve edits / commands and blocks the agent thread until it answers."""

    def __init__(self, app: "App"):
        self.app = app
        self.auto_edits = False
        self.pending: dict[str, dict] = {}
        self.ids = itertools.count(1)
        self.run_id = os.urandom(3).hex()  # approval ids stay unique across restarts (saved sessions)

    def _ask(self, kind: str, payload: dict) -> bool:
        aid = f"a{self.run_id}{next(self.ids)}"
        ev = threading.Event()
        self.pending[aid] = {"event": ev, "decision": None}
        self.app.hub.publish({"type": "approval", "id": aid, "kind": kind, **payload})
        while not ev.wait(0.5):
            if self.app.team.cancel.is_set():
                self.pending.pop(aid, None)
                self.app.hub.publish({"type": "approval_resolved", "id": aid, "decision": "cancelled"})
                return False
        decision = self.pending.pop(aid)["decision"]
        if decision == "always":
            self.auto_edits = True
        self.app.hub.publish({"type": "approval_resolved", "id": aid, "decision": decision})
        return decision in ("yes", "always")

    def resolve(self, aid: str, decision: str) -> bool:
        p = self.pending.get(aid)
        if not p:
            return False
        p["decision"] = decision
        p["event"].set()
        return True

    def approve_edit(self, path, diff):
        if self.auto_edits:
            self.app.hub.publish({"type": "diff", "path": path, "diff": diff, "auto": True})
            return True
        return self._ask("edit", {"path": path, "diff": diff})

    def approve_command(self, cmd):
        return self._ask("command", {"command": cmd})

    def approve_access(self, folder):
        return self._ask("access", {"path": folder})


class App:
    """One MiniCode web session host. It may have no project open (welcome screen) until the user picks one.
    Every conversation is a *session*, saved to ~/.minicode/sessions so it can be reopened and continued."""
    cascade: list[str] = []          # set from --cascade
    fault_localization: bool = True  # set from --no-faultloc
    scope_guardrail: bool = True     # set from --no-guardrail

    def __init__(self, root: str | None = None, model: str | None = None, extra_dirs: list[str] | None = None,
                 store: SessionStore | None = None):
        self.hub = Hub()
        self.model = model
        self.approver = WebApprover(self)
        self.mode = "multi"
        self.busy = False
        self.lock = threading.Lock()
        self.store = store or SessionStore()
        self.root = self.config = self.ws = self.team = self.orch = self.single = None
        self.session: dict | None = None
        if root:
            self.load_project(root, extra_dirs or [])
            self.new_session()

    # ------------------------------------------------------------------ project
    def load_project(self, root: str, extra_dirs: list[str] | None = None):
        """(Re)build workspace + agents for a project folder."""
        root = os.path.abspath(os.path.expanduser(root))
        if not os.path.isdir(root):
            raise FileNotFoundError(f"Not a folder: {root}")
        if Workspace.blocked_reason(root):
            raise PermissionError(f"{root} is a protected location.")
        config = Config.load(root)
        if self.model:
            config.model = self.model
        if self.cascade:
            config.cascade = list(self.cascade)
        if not self.fault_localization:
            config.fault_localization = False
        if not self.scope_guardrail:
            config.scope_guardrail = False
        ws = Workspace(root, approver=self.approver, on_event=self.on_event, extra_dirs=extra_dirs or [])
        team = Team(ws, config, on_event=self.on_event)
        if self.team:
            self.team.close()  # stop the old project's MCP servers
        self.root, self.config, self.ws, self.team = root, config, ws, team
        self.orch, self.single = Orchestrator(team), SingleAgent(team)
        self.store.add_recent(root)

    def need_project(self):
        if not self.team:
            raise NoProject("Open a project first.")

    # ------------------------------------------------------------------ sessions
    def new_session(self):
        """Start an empty conversation in the current project (saved once it has a first message)."""
        self.need_project()
        now = time.time()
        self.session = {"id": SessionStore.new_id(), "title": "New session", "root": self.root, "created": now,
                        "updated": now, "turns": []}
        self.orch, self.single = Orchestrator(self.team), SingleAgent(self.team)
        self.hub.replace_history([])

    def save_session(self):
        s = self.session
        events = self.hub.snapshot()
        if not s or not any(e.get("type") == "user" for e in events):
            return  # never save empty sessions
        s["events"], s["updated"], s["mode"] = events, time.time(), self.mode
        try:
            self.store.save(s)
        except OSError as e:
            print(f"Could not save session: {e}")

    def open_session(self, sid: str):
        s = self.store.load(sid)
        root = s.get("root", "")
        if not os.path.isdir(root):
            raise FileNotFoundError(f"The project folder of this session no longer exists: {root}")
        if not self.root or os.path.normcase(root) != os.path.normcase(self.root):
            self.load_project(root)
        self.session = s
        self.orch, self.single = Orchestrator(self.team), SingleAgent(self.team)
        turns = s.get("turns", [])
        # restore conversational memory, so the user can continue where they left off
        self.orch.history = [f"- User: {t['q'][:300]}\n  You: {t['a'][:500]}" for t in turns]
        if turns:
            self.single.prior = "Earlier in this session:\n" + "\n".join(
                f"- User: {t['q'][:300]}\n  You: {t['a'][:500]}" for t in turns[-6:])
        self.mode = s.get("mode", self.mode)
        self.hub.replace_history(sanitize_events(s.get("events", [])))

    # ------------------------------------------------------------------ events
    def on_event(self, kind: str, text: str):
        if kind in ("diff", "command"):  # shown through the approval flow instead
            return
        if kind == "access":
            self.hub.publish({"type": "notice", "text": f"Access granted for this session: {text}"})
            self.hub.publish({"type": "dirs"})
            return
        self.hub.publish({"type": kind, "text": text})

    def info(self) -> dict:
        base = {"project": self.root, "busy": self.busy, "mode": self.mode, "auto": self.approver.auto_edits,
                "recent": self.store.recent(),
                "session": ({"id": self.session["id"], "title": self.session.get("title")} if self.session else None)}
        if not self.team:
            return {**base, "root": None, "name": None, "model": None, "dirs": [], "symbols": 0, "index": BACKEND,
                    "semantic": False, "faultloc": False, "cascade": [], "cascade_level": 0, "presets": list(PRESETS)}
        llm = self.team.llms["orchestrator"]
        return {**base, "root": self.root, "name": os.path.basename(self.root), "model": f"{llm.name}:{llm.model}",
                "index": BACKEND, "symbols": len(self.ws.index.symbols), "presets": list(PRESETS) + ["gemini"],
                "semantic": "semantic_search" in self.team.all_tools,
                "faultloc": "locate_fault" in self.team.all_tools,
                "mcp": [c.name for c in self.team.mcp_clients],
                "a2a": {n: c.url for n, c in self.team.remote.items()},
                "cascade": ([t.model for t in self.team.cascade.tiers] if self.team.cascade else []),
                "cascade_level": (self.team.cascade.level if self.team.cascade else 0),
                "dirs": [{"path": self.ws.root, "kind": "project"}]
                + [{"path": d, "kind": "added"} for d in self.ws.extra_dirs]
                + [{"path": d, "kind": "granted"} for d in self.ws.granted]}

    def connections(self) -> dict:
        """MCP servers and A2A agents of the current project (Connections tab)."""
        from .agent import AGENT_TOOLS
        t = self.team
        agents = []
        for name, client in t.remote.items():
            item = {"name": name, "url": client.url,
                    "use": f"runs the {name} step remotely" if name in AGENT_TOOLS else f"extra agent (ask_{name})"}
            try:
                card = client.card()
                tags = sorted({tg for sk in card.get("skills", []) for tg in sk.get("tags", [])})
                item.update(card={"name": card.get("name"), "description": card.get("description"),
                                  "version": card.get("version"), "protocol": card.get("protocolVersion"),
                                  "approvals": bool((card.get("capabilities") or {}).get("extensions"))},
                            tags=tags, online=True)
                if name not in AGENT_TOOLS and "review" in tags:
                    item["use"] += " · reviews every diff automatically"
            except Exception as e:
                item.update(online=False, error=str(e))
            agents.append(item)
        configured = list((self.config.mcp_servers or {}).keys()) if self.config else []
        connected = [c.summary() for c in t.mcp_clients]
        failed = [n for n in configured if n not in {c["name"] for c in connected}
                  and not (self.config.mcp_servers[n] or {}).get("disabled")]
        return {"mcp": connected, "mcp_failed": failed, "a2a": agents}

    def sessions(self) -> dict:
        return {"sessions": self.store.list(), "current": self.session["id"] if self.session else None}

    # ------------------------------------------------------------------ chat
    def chat(self, message: str) -> tuple[bool, str]:
        if not self.team:
            return False, "Open a project first - use 'Open a folder…'."
        with self.lock:
            if self.busy:
                return False, "MiniCode is still working on the previous request."
            self.busy = True
        if not self.session:
            self.new_session()
        self.team.cancel.clear()
        self.hub.publish({"type": "user", "text": message})
        self.hub.publish({"type": "status", "busy": True})
        if not self.session.get("turns"):
            self.session["title"] = (message.strip().splitlines() or ["Untitled"])[0][:70]
        self.save_session()
        self.hub.signal({"type": "sessions"})

        def work():
            t0 = time.time()
            s0 = dict(self.team.stats.as_dict())
            answer = ""
            try:
                runner = self.orch if self.mode == "multi" else self.single
                answer = runner.run(message)
                s1 = self.team.stats.as_dict()
                self.hub.publish({"type": "answer", "text": answer, "seconds": round(time.time() - t0, 1),
                                  "llm_calls": s1["llm_calls"] - s0["llm_calls"],
                                  "tokens": (s1["input_tokens"] + s1["output_tokens"])
                                  - (s0["input_tokens"] + s0["output_tokens"])})
            except LLMError as e:
                answer = f"(error: {e})"
                self.hub.publish({"type": "error", "text": f"LLM error: {e}"})
            except Exception as e:  # never kill the server
                answer = f"(error: {e})"
                self.hub.publish({"type": "error", "text": f"{type(e).__name__}: {e}"})
                traceback.print_exc()
            finally:
                self.busy = False
                self.hub.publish({"type": "status", "busy": False})
                if self.session is not None:
                    self.session.setdefault("turns", []).append({"q": message, "a": answer[:4000]})
                    self.save_session()
                self.hub.publish({"type": "changed"})
                self.hub.signal({"type": "sessions"})

        threading.Thread(target=work, daemon=True).start()
        return True, "started"

    # ------------------------------------------------------------------ files
    def files(self) -> list[str]:
        if not self.root:
            return []
        out = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            for f in sorted(filenames):
                if f.endswith((".pyc", ".pyo")):
                    continue
                out.append(os.path.relpath(os.path.join(dirpath, f), self.root).replace("\\", "/"))
                if len(out) >= 2000:
                    return out
        return out

    def read(self, path: str) -> dict:
        if not self.ws:
            raise FileNotFoundError("no project open")
        full = self.ws.resolve(path, ask=False)  # the viewer never widens access; only allowed folders
        if not os.path.isfile(full):
            raise FileNotFoundError(path)
        if os.path.getsize(full) > MAX_FILE_BYTES:
            return {"path": path, "content": f"(file is larger than {MAX_FILE_BYTES // 1000} KB, not shown)"}
        with open(full, encoding="utf-8", errors="replace") as fh:
            return {"path": path, "content": fh.read()}

    # ------------------------------------------------------------------ commands
    def _switch(self, fn) -> dict:
        """Run a project/session switch, then tell browsers to reload the conversation."""
        if self.busy:
            return {"error": "Wait until the current request finishes (or press Stop)."}
        try:
            fn()
        except (FileNotFoundError, PermissionError, LLMError, ValueError, NoProject) as e:
            return {"error": str(e)}
        self.hub.signal({"type": "session"})
        return {"text": f"opened {self.root}"}

    def command(self, cmd: str, arg: str = "") -> dict:
        arg = (arg or "").strip()
        # --- available without a project ---
        if cmd in ("open", "open_recent") and arg:
            path = arg.strip('"')

            def go():
                self.load_project(path)
                self.new_session()
            return self._switch(go)
        if cmd == "open_demo":
            def go():
                if not os.path.isdir(DEMO_COPY):
                    if not os.path.isdir(DEMO_SOURCE):
                        raise FileNotFoundError("The demo project is not available in this installation.")
                    import shutil
                    shutil.copytree(DEMO_SOURCE, DEMO_COPY)
                self.load_project(DEMO_COPY)
                self.new_session()
            return self._switch(go)
        if cmd == "open_session" and arg:
            return self._switch(lambda: self.open_session(arg))
        if cmd == "delete_session" and arg:
            if self.busy and self.session and self.session["id"] == arg:
                return {"error": "Wait until the current request finishes."}
            try:
                self.store.delete(arg)
            except ValueError as e:
                return {"error": str(e)}
            if self.session and self.session["id"] == arg:
                if self.team:
                    self.new_session()
                else:
                    self.session = None
                self.hub.signal({"type": "session"})
            self.hub.signal({"type": "sessions"})
            return {"text": "session deleted"}
        if cmd == "pick" and arg in ("add_dir", "open"):
            if arg == "add_dir" and not self.team:
                return {"error": "Open a project first."}
            title = "Choose a folder MiniCode may also use" if arg == "add_dir" else "Choose a project folder to open"
            try:
                path = pick_folder(title, os.path.dirname(self.root) if self.root else os.path.expanduser("~"))
            except (RuntimeError, OSError) as e:
                return {"error": str(e)}
            except Exception as e:  # e.g. subprocess timeout
                return {"error": f"Folder dialog failed: {e}"}
            if not path:
                return {"cancelled": True}
            result = self.command(arg, path)
            result["path"] = path
            return result
        if cmd == "mode" and arg in ("multi", "single"):
            self.mode = arg
            return {"text": f"mode = {arg}"}
        if cmd == "auto":
            self.approver.auto_edits = arg == "on"
            return {"text": f"auto-approve = {self.approver.auto_edits}"}
        if cmd == "stop":
            if self.team:
                self.team.cancel.set()
            self.hub.publish({"type": "notice", "text": "Stopping after the current step..."})
            return {"text": "stopping"}

        # --- need a project ---
        if not self.team:
            return {"error": "Open a project first."}
        t = self.team
        if cmd == "new":
            return self._switch(self.new_session)
        if cmd == "undo":
            msg = self.ws.undo()
            self.hub.publish({"type": "notice", "text": msg})
            self.hub.publish({"type": "changed"})
            return {"text": msg}
        if cmd == "diff":
            return {"text": self.ws.session_diff()}
        if cmd == "stats":
            return {"stats": t.stats.as_dict(), "changes": len(self.ws.changes)}
        if cmd == "connections":
            return self.connections()
        if cmd in ("mcp_allow", "mcp_prompt", "mcp_resource"):
            try:
                a = json.loads(arg or "{}")
                client = next(c for c in t.mcp_clients if c.name == a.get("server"))
            except (ValueError, StopIteration):
                return {"error": "Unknown MCP server."}
            try:
                if cmd == "mcp_allow":
                    tool = str(a.get("tool", ""))
                    (client.allowed.add if a.get("allowed") else client.allowed.discard)(tool)
                    return {"text": f"{client.name}.{tool}: {'runs without asking' if a.get('allowed') else 'asks first'}"}
                if cmd == "mcp_prompt":
                    return {"text": client.get_prompt(str(a.get("name", "")), a.get("arguments") or {})}
                return {"text": client.read_resource(str(a.get("uri", "")))}
            except Exception as e:
                return {"error": str(e)}
        if cmd == "find":
            return {"text": t.all_tools["get_function"].fn(arg)}
        if cmd == "search":
            if "semantic_search" not in t.all_tools:
                return {"text": "Semantic search is turned off in minicode.json."}
            return {"text": t.all_tools["semantic_search"].fn(arg, 6)}
        if cmd == "model" and arg:
            if self.busy:
                return {"error": "Wait until the current request finishes."}
            prov = make_provider(arg)
            for k in t.llms:
                t.llms[k] = prov
            t.cascade = None  # an explicit model choice replaces the cascade
            t.attach(prov)
            self.single = SingleAgent(t)
            return {"text": f"model = {prov.name}:{prov.model}"}
        if cmd == "add_dir" and arg:
            try:
                full = self.ws.add_dir(arg.strip('"'))
            except (FileNotFoundError, PermissionError) as e:
                return {"error": str(e)}
            self.ws.indexes()
            self.hub.publish({"type": "notice", "text": f"Folder added: {full}"})
            self.hub.publish({"type": "dirs"})
            return {"text": f"added {full}"}
        return {"error": f"unknown command {cmd}"}


def make_handler(app: App, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    allowed_origins = {f"http://{h}" for h in allowed_hosts}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        def _guard(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                self._send(403, {"error": "forbidden host"})
                return False
            origin = self.headers.get("Origin")
            if self.command == "POST" and origin not in allowed_origins:
                self._send(403, {"error": "forbidden origin"})
                return False
            return True

        def _send(self, code: int, obj, ctype="application/json"):
            body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            if not self._guard():
                return
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    with open(os.path.join(STATIC, "index.html"), "rb") as fh:
                        self._send(200, fh.read(), "text/html; charset=utf-8")
                elif u.path == "/api/info":
                    self._send(200, app.info())
                elif u.path == "/api/files":
                    self._send(200, {"files": app.files()})
                elif u.path == "/api/file":
                    self._send(200, app.read(q.get("path", "")))
                elif u.path == "/api/sessions":
                    self._send(200, app.sessions())
                elif u.path == "/api/events":
                    self._events()
                else:
                    self._send(404, {"error": "not found"})
            except (PermissionError, FileNotFoundError) as e:
                self._send(404, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            if not self._guard():
                return
            u = urlparse(self.path)
            b = self._body()
            try:
                if u.path == "/api/chat":
                    msg = str(b.get("message", "")).strip()
                    if not msg:
                        return self._send(400, {"error": "empty message"})
                    ok, text = app.chat(msg)
                    self._send(200 if ok else 409, {"ok": ok, "text": text})
                elif u.path == "/api/approve":
                    ok = app.approver.resolve(str(b.get("id")), str(b.get("decision")))
                    self._send(200 if ok else 404, {"ok": ok})
                elif u.path == "/api/command":
                    self._send(200, app.command(str(b.get("cmd", "")), str(b.get("arg", ""))))
                else:
                    self._send(404, {"error": "not found"})
            except LLMError as e:
                self._send(200, {"error": str(e)})
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q, past = app.hub.subscribe()
            try:
                self.wfile.write(b"retry: 1500\n\n")
                for ev in past:
                    self.wfile.write(f"data: {json.dumps({**ev, 'replay': True})}\n\n".encode())
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                app.hub.unsubscribe(q)

    return H


def main(argv=None):
    p = argparse.ArgumentParser(prog="minicode.web", description="MiniCode web UI")
    p.add_argument("path", nargs="?", default=None, help="project folder (default: choose in the browser)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("-m", "--model", help="model spec, e.g. gemini, groq, ollama:qwen2.5-coder:7b")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--add-dir", action="append", default=[], metavar="FOLDER", help="also allow this folder")
    p.add_argument("--cascade", metavar="CHEAP,STRONG", help="model cascade, cheap -> strong")
    p.add_argument("--no-faultloc", action="store_true", help="disable fault localisation")
    p.add_argument("--no-guardrail", action="store_true", help="allow non-programming questions")
    args = p.parse_args(argv)
    App.scope_guardrail = not args.no_guardrail
    if args.cascade:
        App.cascade = [s.strip() for s in args.cascade.split(",") if s.strip()]
    App.fault_localization = not args.no_faultloc
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        app = App(args.path, args.model, args.add_dir)
    except (LLMError, FileNotFoundError, PermissionError) as e:
        print(f"Startup failed: {e}")
        return 1
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app, args.port))
    server.daemon_threads = True
    url = f"http://127.0.0.1:{args.port}/"
    print(f"MiniCode web UI - {app.root or 'no project yet (choose one in the browser)'}\n"
          f"  -> {url}   (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
