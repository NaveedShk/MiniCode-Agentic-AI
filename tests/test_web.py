"""End-to-end test of the web server over real HTTP, with a scripted MockProvider (no API keys)."""
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from minicode.sessions import SessionStore, sanitize_events
from minicode.web import App, make_handler

CODE = "def login(user, password):\n    return password == 'x' or password == ''\n"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class TestWeb(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        with open(os.path.join(self.root, "auth.py"), "w") as f:
            f.write(CODE)
        with open(os.path.join(self.root, "minicode.json"), "w") as f:
            json.dump({"embedding": "none", "review": False, "model": {"provider": "mock", "script": [
                [["ask_coder", {"task": "reject empty passwords in auth.py login"}]],          # orchestrator
                [["edit_file", {"path": "auth.py", "old_string": " or password == ''", "new_string": ""}]],  # coder
                "Removed the empty-password backdoor.",                                          # coder
                "Fixed: login no longer accepts empty passwords.",                               # orchestrator
            ]}}, f)
        self.port = free_port()
        self.home = tempfile.mkdtemp()
        self.app = App(self.root, store=SessionStore(self.home))
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), make_handler(self.app, self.port))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def req(self, path, body=None, origin=True, host=None):
        headers = {"Content-Type": "application/json"}
        if body is not None and origin:
            headers["Origin"] = self.base
        if host:
            headers["Host"] = host
        r = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                   headers=headers, method="GET" if body is None else "POST")
        with urllib.request.urlopen(r, timeout=10) as resp:
            return json.load(resp)

    def test_full_chat_with_approval(self):
        self.assertIn("auth.py", self.req("/api/files")["files"])
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            self.assertIn(b"MiniCode", r.read())
        self.assertTrue(self.req("/api/chat", {"message": "fix the empty password bug"})["ok"])

        approval = None
        for _ in range(100):  # wait for the agent to ask for approval
            approval = next((e for e in self.app.hub.history if e["type"] == "approval"), None)
            if approval:
                break
            time.sleep(0.05)
        self.assertIsNotNone(approval, "no approval requested")
        self.assertIn("-    return password == 'x' or password == ''", approval["diff"])
        self.assertTrue(self.req("/api/approve", {"id": approval["id"], "decision": "yes"})["ok"])

        for _ in range(100):
            if any(e["type"] == "answer" for e in self.app.hub.history) and not self.app.busy:
                break
            time.sleep(0.05)
        types = [e["type"] for e in self.app.hub.history]
        for t in ("user", "agent", "tool", "approval", "approval_resolved", "answer"):
            self.assertIn(t, types)
        with open(os.path.join(self.root, "auth.py")) as f:
            self.assertEqual(f.read(), "def login(user, password):\n    return password == 'x'\n")
        self.assertIn("auth.py", self.req("/api/command", {"cmd": "diff"})["text"])
        self.assertEqual(self.req("/api/command", {"cmd": "stats"})["changes"], 1)
        self.assertIn("Restored", self.req("/api/command", {"cmd": "undo"})["text"])
        with open(os.path.join(self.root, "auth.py")) as f:
            self.assertEqual(f.read(), CODE)

    def test_event_stream_replays_history(self):
        self.app.hub.publish({"type": "notice", "text": "hello"})
        with urllib.request.urlopen(self.base + "/api/events", timeout=5) as r:
            data = b""
            while b"hello" not in data:
                data += r.read1(4096)
        self.assertIn(b'"replay": true', data)

    def test_security(self):
        with self.assertRaises(urllib.error.HTTPError) as e:  # cross-site POST
            self.req("/api/chat", {"message": "x"}, origin=False)
        self.assertEqual(e.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as e:  # DNS rebinding
            self.req("/api/info", host="evil.example:80")
        self.assertEqual(e.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as e:  # path traversal
            self.req("/api/file?path=../../etc/passwd")
        self.assertEqual(e.exception.code, 404)



class TestSessions(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.root = tempfile.mkdtemp()
        with open(os.path.join(self.root, "app.py"), "w") as f:
            f.write("x = 1\n")
        with open(os.path.join(self.root, "minicode.json"), "w") as f:
            json.dump({"embedding": "none", "model": {"provider": "mock", "script": ["First answer.", "Second answer."]}}, f)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.root, ignore_errors=True)

    def wait_idle(self, app):
        for _ in range(200):
            if not app.busy:
                return
            time.sleep(0.02)

    def test_starts_without_project(self):
        app = App(None, store=SessionStore(self.home))
        self.assertIsNone(app.info()["project"])
        self.assertFalse(app.chat("hello")[0])
        self.assertIn("error", app.command("new"))
        self.assertEqual(app.files(), [])
        self.assertIn("text", app.command("open", self.root))          # opening a folder starts a session
        self.assertEqual(app.info()["project"], os.path.abspath(self.root))
        self.assertEqual(app.store.recent()[0]["path"], os.path.abspath(self.root))

    def test_session_saved_restored_and_continued(self):
        app = App(self.root, store=SessionStore(self.home))
        app.chat("What does app.py do?")
        self.wait_idle(app)
        sid = app.session["id"]
        listed = app.sessions()["sessions"]
        self.assertEqual([(s["id"], s["title"], s["turns"]) for s in listed], [(sid, "What does app.py do?", 1)])

        app.command("new")                                              # fresh, empty session
        self.assertNotEqual(app.session["id"], sid)
        self.assertEqual(app.hub.snapshot(), [])
        self.assertEqual(len(app.sessions()["sessions"]), 1)          # empty sessions are not saved

        self.assertIn("text", app.command("open_session", sid))       # reopen the old one
        types = [e["type"] for e in app.hub.snapshot()]
        self.assertIn("user", types)
        self.assertIn("answer", types)
        self.assertEqual(len(app.orch.history), 1)                    # conversational memory restored
        app.chat("And then?")                                          # ...and the conversation continues
        self.wait_idle(app)
        self.assertEqual(app.store.load(sid)["turns"][-1]["a"], "Second answer.")

        self.assertIn("text", app.command("delete_session", sid))
        self.assertEqual(app.sessions()["sessions"], [])

    def test_unanswered_approvals_expire_on_restore(self):
        evs = sanitize_events([{"type": "user", "text": "x"}, {"type": "status", "busy": True},
                               {"type": "approval", "id": "a1", "kind": "edit"}])
        self.assertIn({"type": "approval_resolved", "id": "a1", "decision": "expired"}, evs)
        self.assertEqual(evs[-1], {"type": "status", "busy": False})


if __name__ == "__main__":
    unittest.main()
