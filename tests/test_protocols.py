"""Tests for the MCP server/client and the A2A server/client. Offline: scripted MockProvider models."""
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest

from minicode.a2a import A2AClient, A2AServer, task_text
from minicode.agent import Config, Orchestrator, Team
from minicode.llm import MockProvider
from minicode.mcp import HttpMCPClient, MCPServer, StdioMCPClient, tool_name
from minicode.tools import Tool
from minicode.tools import Approver, Workspace

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_project(code: str) -> str:
    root = tempfile.mkdtemp()
    with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(code).lstrip())
    return root


def offline_config(**kw) -> Config:
    cfg = Config(embedding="none", fault_localization=False)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class TestMCPServer(unittest.TestCase):
    def setUp(self):
        self.root = make_project("""
            def add(a, b):
                return a + b
            """)
        self.srv = MCPServer(self.root)

    def rpc(self, method, params=None, id_=1):
        return self.srv.handle({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})

    def test_initialize_negotiates_version(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-03-26"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-03-26")
        self.assertIn("tools", r["capabilities"])
        r = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")  # unknown -> our newest

    def test_read_only_by_default(self):
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertIn("locate_fault", names)
        self.assertIn("semantic_search", names)
        self.assertFalse(names & {"edit_file", "write_file", "run_command", "minicode_task"})
        rw = {t["name"] for t in MCPServer(self.root, allow_write=True).tool_list()}
        self.assertTrue({"edit_file", "run_command", "minicode_task"} <= rw)

    def test_tools_call(self):
        r = self.rpc("tools/call", {"name": "get_function", "arguments": {"name": "add"}})["result"]
        self.assertFalse(r["isError"])
        self.assertIn("return a + b", r["content"][0]["text"])
        r = self.rpc("tools/call", {"name": "read_file", "arguments": {"path": "../outside.txt"}})["result"]
        self.assertTrue(r["isError"])  # folder boundary still applies
        self.assertEqual(self.rpc("tools/call", {"name": "edit_file"})["error"]["code"], -32602)

    def test_errors_and_notifications(self):
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)
        self.assertIsNone(self.srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        out = io.StringIO()
        self.srv.serve_stdio(io.StringIO('not json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n'), out)
        lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 7, "result": {}})


class TestMCPClient(unittest.TestCase):
    """MiniCode's MCP client talking to MiniCode's MCP server in a real subprocess."""

    def setUp(self):
        self.other = make_project("""
            def helper_from_other_repo():
                return 42
            """)
        self.root = make_project("x = 1\n")

    def test_roundtrip_over_stdio(self):
        c = StdioMCPClient("other", sys.executable, ["-m", "minicode", "--mcp-server", self.other], cwd=HERE).start()
        try:
            self.assertEqual(c.server_info["name"], "minicode")
            self.assertIn("get_function", [t["name"] for t in c.tools])
            self.assertIn("return 42", c.call("get_function", {"name": "helper_from_other_repo"}))
        finally:
            c.close()

    def test_tools_given_to_chosen_agents_with_approval(self):
        class Deny(Approver):
            def approve_command(self, cmd):
                return False

        cfg = offline_config(mcp_servers={"other": {"command": "python", "args": [
            "-m", "minicode", "--mcp-server", self.other], "agents": ["retriever", "reviewer"]}})
        team = Team(Workspace(self.root), cfg, llm=MockProvider([]))
        try:
            name = tool_name("other", "get_function")
            self.assertEqual(name, "mcp__other__get_function")
            self.assertIn(name, team.agent("retriever").tools)
            self.assertIn(name, team.agent("reviewer").tools)
            self.assertNotIn(name, team.agent("coder").tools)  # least privilege
            self.assertIn("return 42", team.all_tools[name].fn(name="helper_from_other_repo"))
            team.ws.approver = Deny()
            team.close()
            team = Team(Workspace(self.root, approver=Deny()), cfg, llm=MockProvider([]))
            self.assertIn("did not allow", team.all_tools[name].fn(name="helper_from_other_repo"))
        finally:
            team.close()

    def test_bad_server_is_skipped(self):
        events = []
        cfg = offline_config(mcp_servers={"broken": {"command": "definitely-not-a-program-xyz"}})
        team = Team(Workspace(self.root), cfg, llm=MockProvider([]), on_event=lambda k, t: events.append(t))
        self.assertFalse(any(n.startswith("mcp__") for n in team.all_tools))
        self.assertTrue(any("failed to start" in e for e in events))


class TestMCPFull(unittest.TestCase):
    """Resources, prompts, progress, cancellation, HTTP transport and the allowlist."""

    def setUp(self):
        self.root = make_project("""
            def add(a, b):
                return a + b
            """)
        self.srv = MCPServer(self.root)

    def rpc(self, method, params=None, id_=1, notify=None):
        return self.srv.handle({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}, notify)

    def test_capabilities(self):
        caps = self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["capabilities"]
        self.assertTrue({"tools", "resources", "prompts"} <= set(caps))

    def test_resources(self):
        uris = [r["uri"] for r in self.rpc("resources/list")["result"]["resources"]]
        self.assertIn("minicode://project/outline", uris)
        outline = self.rpc("resources/read", {"uri": "minicode://project/outline"})["result"]["contents"][0]["text"]
        self.assertIn("add", outline)
        tpl = self.rpc("resources/templates/list")["result"]["resourceTemplates"][0]["uriTemplate"]
        self.assertEqual(tpl, "minicode://file/{path}")
        f = self.rpc("resources/read", {"uri": "minicode://file/app.py"})["result"]["contents"][0]["text"]
        self.assertIn("return a + b", f)
        self.assertEqual(self.rpc("resources/read", {"uri": "minicode://file/../x.txt"})["error"]["code"], -32002)
        self.assertEqual(self.rpc("resources/read", {"uri": "minicode://nope"})["error"]["code"], -32002)

    def test_prompts(self):
        names = [p["name"] for p in self.rpc("prompts/list")["result"]["prompts"]]
        self.assertTrue({"fix-failing-tests", "review-diff", "explain-code", "find-code", "security-review"} <= set(names))
        msg = self.rpc("prompts/get", {"name": "explain-code", "arguments": {"name": "add"}})["result"]["messages"][0]
        self.assertEqual(msg["role"], "user")
        self.assertIn("return a + b", msg["content"]["text"])  # the prompt embeds the real code
        self.assertEqual(self.rpc("prompts/get", {"name": "explain-code", "arguments": {}})["error"]["code"], -32602)

    def test_progress_notifications(self):
        sent = []
        r = self.rpc("tools/call", {"name": "locate_fault", "arguments": {}, "_meta": {"progressToken": "p1"}},
                     notify=sent.append)
        self.assertIn("result", r)
        self.assertTrue(sent and sent[0]["method"] == "notifications/progress")
        self.assertEqual(sent[0]["params"]["progressToken"], "p1")

    def test_cancellation_suppresses_the_response(self):
        srv = self.srv
        started = __import__("threading").Event()

        def slow():
            started.set()
            srv._ctx.cancel.wait(5)  # a long tool that notices cancellation
            return "stopped" if srv._ctx.cancel.is_set() else "finished"
        srv.tools["slow"] = Tool("slow", "slow", {"type": "object", "properties": {}}, slow)

        class Input:  # sends the call, waits until it runs, then cancels it
            lines = [json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "slow"}}) + "\n",
                     "WAIT", json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                         "params": {"requestId": 5}}) + "\n",
                     json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping"}) + "\n"]

            def readline(self):
                if not self.lines:
                    return ""
                line = self.lines.pop(0)
                if line == "WAIT":
                    started.wait(5)
                    return "\n"
                return line
        out = io.StringIO()
        srv.serve_stdio(Input(), out)
        ids = [json.loads(x).get("id") for x in out.getvalue().splitlines()]
        self.assertEqual(ids, [6])  # no response for the cancelled call

    def test_http_transport(self):
        srv = MCPServer(self.root)
        srv.serve_http("127.0.0.1", 0, token="t0k", background=True)
        try:
            url = f"http://127.0.0.1:{srv.port}/mcp"
            with self.assertRaises(Exception):
                HttpMCPClient("h", url, token="wrong").start()
            c = HttpMCPClient("h", url, token="t0k").start()
            self.assertTrue(c.session_id)
            self.assertIn("get_function", [t["name"] for t in c.tools])
            self.assertTrue(c.resources and c.prompts)
            self.assertIn("return a + b", c.call("get_function", {"name": "add"}))
            self.assertIn("add", c.read_resource("minicode://project/outline"))
            self.assertIn("return a + b", c.get_prompt("explain-code", {"name": "add"}))
            import urllib.request
            req = urllib.request.Request(url, b"{}", {"Origin": "http://evil.example", "Authorization": "Bearer t0k"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 403)  # DNS-rebinding protection
            c.close()
        finally:
            srv.httpd.shutdown()
            srv.httpd.server_close()

    def test_allowlist_skips_approval(self):
        other = make_project("def helper():\n    return 42\n")
        asked = []

        class Record(Approver):
            def approve_command(self, cmd):
                asked.append(cmd)
                return False

        cfg = offline_config(mcp_servers={"o": {"command": "python", "args": ["-m", "minicode", "--mcp-server", other],
                                                "allow": ["get_function"]}})
        team = Team(Workspace(self.root, approver=Record()), cfg, llm=MockProvider([]))
        try:
            self.assertIn("return 42", team.all_tools["mcp__o__get_function"].fn(name="helper"))
            self.assertEqual(asked, [])  # allowlisted: no question
            self.assertIn("did not allow", team.all_tools["mcp__o__search_code"].fn(pattern="helper"))
            self.assertEqual(len(asked), 1)
            self.assertIn("mcp__o__read_resource", team.all_tools)  # resources reachable as a tool
            self.assertIn("helper", team.all_tools["mcp__o__read_resource"].fn(uri="minicode://project/outline"))
        finally:
            team.close()


class TestA2A(unittest.TestCase):
    def setUp(self):
        self.root = make_project("def f():\n    return 1\n")
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.stop()

    def serve(self, role, script, token="", **kw):
        srv = A2AServer(self.root, role, port=0, llm=MockProvider(script), config=offline_config(), token=token, **kw)
        srv.start(background=True)
        self.servers.append(srv)
        return srv

    def test_agent_card(self):
        srv = self.serve("reviewer", [])
        card = A2AClient(srv.url).card()
        self.assertEqual(card["name"], "MiniCode Reviewer")
        self.assertEqual(card["protocolVersion"], "0.3.0")
        self.assertEqual(card["skills"][0]["id"], "reviewer")
        self.assertEqual(card["url"], srv.url)

    def test_task_lifecycle(self):
        srv = self.serve("reviewer", ["APPROVE - the change is correct."])
        client = A2AClient(srv.url)
        task = client.send("Review this diff: ...")
        self.assertEqual(task["status"]["state"], "completed")
        self.assertEqual(task["metadata"]["stateHistory"], ["submitted", "working", "completed"])
        self.assertIn("APPROVE", task_text(task))
        again = client.rpc("tasks/get", {"id": task["id"]})
        self.assertEqual(again["id"], task["id"])
        with self.assertRaises(Exception):
            client.rpc("tasks/cancel", {"id": task["id"]})  # already finished
        with self.assertRaises(Exception):
            client.rpc("tasks/get", {"id": "missing"})
        with self.assertRaises(Exception):
            client.rpc("message/stream", {})

    def test_read_only_agent_cannot_edit(self):
        srv = self.serve("coder", [[("edit_file", {"path": "app.py", "old_string": "return 1",
                                                    "new_string": "return 2"})], "tried"])
        A2AClient(srv.url).send("change f to return 2")
        with open(os.path.join(self.root, "app.py"), encoding="utf-8") as f:
            self.assertIn("return 1", f.read())

    def test_token_required(self):
        srv = self.serve("reviewer", ["APPROVE"], token="s3cret")
        with self.assertRaises(Exception):
            A2AClient(srv.url, token="wrong").send("hi")
        self.assertIn("APPROVE", A2AClient(srv.url, token="s3cret").ask("hi"))

    def test_orchestrator_delegates_over_a2a(self):
        reviewer = self.serve("reviewer", ["APPROVE (remote reviewer)"])
        security = self.serve("reviewer", ["No security issues found."])
        events = []
        cfg = offline_config(a2a_agents={"reviewer": reviewer.url, "security": {"url": security.url}})
        local = MockProvider(["local answer"])
        team = Team(Workspace(self.root), cfg, llm=local, on_event=lambda k, t: events.append(t))
        orch = Orchestrator(team)
        self.assertIn("ask_security", orch.tools)  # a remote agent became a delegate tool
        self.assertIn("[Remote A2A agent]", orch.tools["ask_security"].description)
        self.assertIn("remote reviewer", team.run_agent("reviewer", "Review this diff"))
        self.assertIn("No security issues", orch.tools["ask_security"].fn(task="check the diff"))
        self.assertEqual(team.stats.tool_counts["a2a:reviewer"], 1)
        self.assertEqual(local.calls, [])  # nothing ran locally
        self.assertTrue(any("[A2A]" in e for e in events))

    def test_remote_edit_needs_callers_approval(self):
        import urllib.error  # noqa: F401
        edit = [("edit_file", {"path": "app.py", "old_string": "return 1", "new_string": "return 2"})]

        class Decide(Approver):
            def __init__(self, ok):
                self.ok, self.seen = ok, []

            def approve_edit(self, path, diff):
                self.seen.append((path, diff))
                return self.ok

        # rejected by the caller -> file unchanged
        srv = self.serve("coder", [edit, "gave up"], allow_write=True)
        no = Decide(False)
        task = A2AClient(srv.url).send("change f", approver=no)
        self.assertEqual(task["status"]["state"], "completed")
        self.assertIn("input-required", task["metadata"]["stateHistory"])
        self.assertIn("app.py", no.seen[0][0])
        self.assertIn("+    return 2", no.seen[0][1])
        with open(os.path.join(self.root, "app.py"), encoding="utf-8") as f:
            self.assertIn("return 1", f.read())
        # approved by the caller -> edited, diff artifact returned
        srv2 = self.serve("coder", [edit, "done"], allow_write=True)
        task = A2AClient(srv2.url).send("change f", approver=Decide(True))
        with open(os.path.join(self.root, "app.py"), encoding="utf-8") as f:
            self.assertIn("return 2", f.read())
        self.assertIn("diff", [a["name"] for a in task["artifacts"]])
        self.assertTrue(srv2.card()["capabilities"]["extensions"])  # card advertises the approval flow

    def test_security_agent_reviews_every_diff(self):
        sec = self.serve("security", ["VERDICT: REQUEST_CHANGES\nFINDINGS: - app.py:2 high: hard-coded secret"])
        card = A2AClient(sec.url).card()
        self.assertEqual(card["name"], "MiniCode Security Reviewer")
        self.assertIn("security", card["skills"][0]["tags"])
        cfg = offline_config(a2a_agents={"security": sec.url})
        team = Team(Workspace(self.root), cfg, llm=MockProvider(["VERDICT: APPROVE"]))
        self.assertEqual(list(team.review_agents()), ["security"])
        team.all_tools["edit_file"].fn("app.py", "return 1", "return 2")
        report = Orchestrator(team).verify_loop("change f")
        self.assertIn("Reviewer: VERDICT: APPROVE", report)
        self.assertIn("Security reviewer (A2A): VERDICT: REQUEST_CHANGES", report)

    def test_streaming_events(self):
        srv = self.serve("reviewer", [[("read_file", {"path": "app.py"})], "VERDICT: APPROVE"])
        client = A2AClient(srv.url)
        self.assertTrue(client.card()["capabilities"]["streaming"])
        events = list(client._sse("message/stream", {"message": {"role": "user", "messageId": "m1", "kind": "message",
                                                                     "parts": [{"kind": "text", "text": "review"}]}}))
        kinds = [e.get("kind") for e in events]
        self.assertEqual(kinds[0], "task")  # first the Task, then updates
        self.assertIn("artifact-update", kinds)
        last = events[-1]
        self.assertEqual((last["kind"], last["status"]["state"], last["final"]), ("status-update", "completed", True))
        steps = [e for e in events if e.get("kind") == "status-update" and not e["final"]
                 and "read_file" in str(e["status"].get("message"))]
        self.assertTrue(steps)  # the remote tool call was streamed live

    def test_streaming_client_and_team(self):
        srv = self.serve("reviewer", [[("read_file", {"path": "app.py"})], "VERDICT: APPROVE (streamed)"])
        seen = []
        task = A2AClient(srv.url).stream("review", on_event=lambda k, t: seen.append((k, t)), label="reviewer")
        self.assertEqual(task["status"]["state"], "completed")
        self.assertIn("streamed", task_text(task))
        self.assertTrue(any(k == "tool" and "read_file" in t for k, t in seen))
        # through the Team: remote steps appear in the local event stream
        srv2 = self.serve("reviewer", [[("get_function", {"name": "f"})], "VERDICT: APPROVE"])
        events = []
        team = Team(Workspace(self.root), offline_config(a2a_agents={"reviewer": srv2.url}), llm=MockProvider([]),
                    on_event=lambda k, t: events.append((k, t)))
        self.assertIn("APPROVE", team.run_agent("reviewer", "Review"))
        self.assertTrue(any(k == "tool" and "get_function" in t for k, t in events))

    def test_streaming_with_approval(self):
        edit = [("edit_file", {"path": "app.py", "old_string": "return 1", "new_string": "return 3"})]
        srv = self.serve("coder", [edit, "done"], allow_write=True)

        class Yes(Approver):
            def approve_edit(self, path, diff):
                return True
        seen = []
        task = A2AClient(srv.url).stream("change f", approver=Yes(), on_event=lambda k, t: seen.append(t))
        self.assertEqual(task["status"]["state"], "completed")
        self.assertTrue(any("input-required" in t for t in seen))
        with open(os.path.join(self.root, "app.py"), encoding="utf-8") as f:
            self.assertIn("return 3", f.read())

    def test_resubscribe(self):
        srv = self.serve("reviewer", ["VERDICT: APPROVE"])
        c = A2AClient(srv.url)
        first = c.rpc("message/send", {"message": {"role": "user", "messageId": "m", "kind": "message",
                                                   "parts": [{"kind": "text", "text": "hi"}]},
                                       "configuration": {"blocking": False}})
        events = list(c._sse("tasks/resubscribe", {"id": first["id"]}))
        self.assertEqual(events[0]["kind"], "task")
        last = events[-1]
        self.assertIn(last.get("status", {}).get("state"), ("completed",))
        with self.assertRaises(Exception):
            list(c._sse("tasks/resubscribe", {"id": "missing"}))

    def test_unreachable_specialist_falls_back_to_local(self):
        cfg = offline_config(a2a_agents={"reviewer": "http://127.0.0.1:1"})
        team = Team(Workspace(self.root), cfg, llm=MockProvider(["APPROVE (local)"]))
        self.assertIn("local", team.run_agent("reviewer", "Review"))


if __name__ == "__main__":
    unittest.main()
