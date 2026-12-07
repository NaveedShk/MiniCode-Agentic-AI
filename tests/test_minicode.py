"""Offline unit tests (no API keys needed). Run: python -m unittest discover -s tests -v"""
import os
import shutil
import tempfile
import textwrap
import unittest

from minicode.agent import Config, Orchestrator, SingleAgent, Team
from minicode.index import CodeIndex
from minicode.llm import MockProvider, OpenAICompatProvider, ToolCall
from minicode.tools import Approver, Workspace, build_tools, call_tool

AUTH = textwrap.dedent('''\
    import re


    class AuthService:
        def __init__(self, users):
            self.users = users

        def login(self, username, password):
            return self.users.get(username) == password


    def validate_email(email):
        return re.match(r"[^@]+@[^@]+", email) is not None
''')


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "app"))
        with open(os.path.join(self.root, "app", "auth.py"), "w") as f:
            f.write(AUTH)
        self.ws = Workspace(self.root)
        self.tools = build_tools(self.ws)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def t(self, tool_name, **kw):
        return call_tool(self.tools, tool_name, kw)


class TestIndex(Base):
    def test_find_method_and_function(self):
        idx = CodeIndex(self.root)
        self.assertEqual(idx.find("login")[0].qualname, "AuthService.login")
        self.assertEqual(idx.find("AuthService.login")[0].kind, "method")
        self.assertEqual(idx.find("validate_email")[0].start, 12)
        self.assertEqual(idx.find("validte_email")[0].name, "validate_email")  # fuzzy

    def test_get_function_tool(self):
        out = self.t("get_function", name="login")
        self.assertIn("def login", out)
        self.assertIn("app/auth.py", out)
        self.assertNotIn("validate_email", out)


class TestTools(Base):
    def test_path_jail(self):
        self.assertIn("outside the project", self.t("read_file", path="../../etc/passwd"))

    def test_read_and_search(self):
        self.assertIn("   9|", self.t("read_file", path="app/auth.py"))
        self.assertIn("app/auth.py:8", self.t("search_code", pattern=r"def login"))
        self.assertIn("app/auth.py", self.t("list_files"))

    def test_edit_fails_loudly(self):
        self.assertIn("not found", self.t("edit_file", path="app/auth.py", old_string="nope", new_string="x"))
        self.assertIn("matches 2", self.t("edit_file", path="app/auth.py", old_string="self.users",
                                          new_string="x"))

    def test_edit_and_undo(self):
        out = self.t("edit_file", path="app/auth.py", old_string="return self.users.get(username) == password",
                     new_string="if not password:\n            return False\n"
                                "        return self.users.get(username) == password")
        self.assertIn("Applied", out)
        self.assertIn("if not password", open(os.path.join(self.root, "app", "auth.py")).read())
        self.ws.undo()
        self.assertEqual(open(os.path.join(self.root, "app", "auth.py")).read(), AUTH)

    def test_rejected_edit(self):
        class No(Approver):
            def approve_edit(self, path, diff):
                return False
        self.ws.approver = No()
        self.assertIn("REJECTED", self.t("write_file", path="new.py", content="x=1\n"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "new.py")))

    def test_run_command(self):
        self.assertIn("exit code: 0", self.t("run_command", command='python -c "print(42)"'))
        self.assertIn("blocked", self.t("run_command", command="rm -rf /"))

    def test_bad_tool_and_args(self):
        self.assertIn("unknown tool", self.t("nope"))
        self.assertIn("bad arguments", call_tool(self.tools, "read_file", {"wrong": 1}))


class TestAgents(Base):
    def team(self, script, **cfg):
        return Team(self.ws, Config(**cfg), llm=MockProvider(script))

    def test_single_agent_loop(self):
        team = self.team([[("get_function", {"name": "login"})], "Found it in app/auth.py"])
        self.assertEqual(SingleAgent(team).run("find login"), "Found it in app/auth.py")
        self.assertEqual(team.stats.tool_calls, 1)
        self.assertEqual(team.stats.llm_calls, 2)

    def test_step_limit(self):
        team = self.team([[("list_files", {})]] * 100, max_steps=3)
        self.assertIn("step limit", team.agent("retriever").run("loop forever"))

    def test_orchestrator_delegates(self):
        script = [
            [("ask_coder", {"task": "reject empty password in AuthService.login"})],     # orchestrator
            [("edit_file", {"path": "app/auth.py",                                       # coder
                            "old_string": "return self.users.get(username) == password",
                            "new_string": "return bool(password) and self.users.get(username) == password"})],
            "Edited login.",                                                               # coder done
            [("verify_changes", {"goal": "reject empty passwords"})],                    # orchestrator
            "VERDICT: APPROVE\nISSUES: none",                                              # reviewer
            "Done: login now rejects empty passwords.",                                    # orchestrator
        ]
        team = self.team(script)
        ans = Orchestrator(team).run("fix empty password bug")
        self.assertIn("rejects empty passwords", ans)
        self.assertIn("bool(password)", open(os.path.join(self.root, "app", "auth.py")).read())
        self.assertEqual(len(self.ws.changes), 1)
        self.assertIn("coder", team.stats.per_agent)
        self.assertIn("reviewer", team.stats.per_agent)


class TestSemantic(Base):
    def test_tokenize_splits_identifiers(self):
        from minicode.semantic import tokenize
        self.assertEqual(tokenize("validateEmail check_password"), ["validate", "email", "check", "password"])

    def test_bm25_offline(self):
        from minicode.semantic import SemanticSearch
        ss = SemanticSearch(self.ws.index, embedder="none")
        hits = ss.search("check email address", 2)
        self.assertEqual(hits[0][1].sym.qualname, "validate_email")
        self.assertIn("bm25", ss.status)

    def test_fake_embedder_hybrid_and_cache(self):
        from minicode.semantic import SemanticSearch

        class Fake:
            name = "fake"
            calls = 0

            def embed(self, texts):
                Fake.calls += len(texts)
                return [[1.0, 0.0] if "login" in t.lower() or "credential" in t.lower() else [0.0, 1.0]
                        for t in texts]

        ss = SemanticSearch(self.ws.index, embedder=Fake())
        hits = ss.search("are the credentials correct", 2)
        self.assertIn("AuthService.login", [c.sym.qualname for _, c in hits])
        n = Fake.calls
        SemanticSearch(self.ws.index, embedder=Fake()).search("credentials", 1)
        self.assertEqual(Fake.calls, n + 1)  # chunks came from the disk cache, only the query was embedded

    def test_tool_is_registered(self):
        out = self.t("semantic_search", query="email validation")
        self.assertIn("validate_email", out)


class TestFolders(Base):
    def setUp(self):
        super().setUp()
        self.other = tempfile.mkdtemp()
        with open(os.path.join(self.other, "lib.py"), "w") as f:
            f.write("def helper(x):\n    return x * 2\n")

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.other, ignore_errors=True)

    def test_outside_denied_by_default(self):
        out = self.t("read_file", path=os.path.join(self.other, "lib.py"))
        self.assertIn("outside the project", out)

    def test_outside_allowed_after_approval_and_remembered(self):
        asked = []

        class Yes(Approver):
            def approve_access(self, folder):
                asked.append(folder)
                return True
        self.ws.approver = Yes()
        self.assertIn("def helper", self.t("read_file", path=os.path.join(self.other, "lib.py")))
        self.assertIn("lib.py", self.t("list_files", path=self.other))
        self.assertEqual(len(asked), 1)  # second access to the same folder did not ask again
        out = self.t("write_file", path=os.path.join(self.other, "new.py"), content="x = 1\n")
        self.assertIn("Applied", out)
        self.assertTrue(os.path.exists(os.path.join(self.other, "new.py")))
        self.assertIn("Undid creation", self.ws.undo())  # undo works outside the project too
        self.assertFalse(os.path.exists(os.path.join(self.other, "new.py")))

    def test_credentials_always_blocked(self):
        class Yes(Approver):
            def approve_access(self, folder):
                return True
        self.ws.approver = Yes()
        out = self.t("read_file", path=os.path.join(os.path.expanduser("~"), ".ssh", "id_rsa"))
        self.assertIn("blocked", out)

    def test_add_dir_indexes_and_cwd(self):
        self.ws.add_dir(self.other)
        out = self.t("get_function", name="helper")
        self.assertIn("def helper", out)
        self.assertIn(self.other.replace("\\", "/"), out)
        self.assertIn("lib.py", self.t("run_command", command='python -c "import os; print(os.listdir())"',
                                       cwd=self.other))
        with self.assertRaises(FileNotFoundError):
            self.ws.add_dir(os.path.join(self.other, "missing"))

    def test_agents_are_told_about_folders(self):
        self.ws.add_dir(self.other)
        team = Team(self.ws, Config(), llm=MockProvider([]))
        self.assertIn(self.other, team.agent("coder").messages[0]["content"])


class TestFallback(unittest.TestCase):
    def test_slow_model_is_skipped(self):
        from minicode.llm import FallbackProvider, LLMProvider, Response, SlowModelError

        class Slow(LLMProvider):
            model, calls = "slow-model", 0

            def chat(self, messages, tools=None):
                Slow.calls += 1
                raise SlowModelError("timed out")

        class Fast(LLMProvider):
            model = "fast-model"

            def chat(self, messages, tools=None):
                return Response("hi")

        fb = FallbackProvider([Slow(), Fast()])
        self.assertEqual(fb.chat([]).text, "hi")
        self.assertEqual(FallbackProvider([Slow(), Fast()]).chat([]).text, "hi")
        self.assertEqual(Slow.calls, 1)  # second chain skipped the known-slow model


class TestProviderFormat(unittest.TestCase):
    def test_openai_message_conversion_keeps_raw(self):
        p = OpenAICompatProvider("http://x", "m")
        msgs = p._convert([
            {"role": "assistant", "content": "", "tool_calls": [
                ToolCall("1", "read_file", {"path": "a"}, {"extra_content": {"sig": "abc"}})]},
            {"role": "tool", "tool_call_id": "1", "name": "read_file", "content": "ok"}])
        self.assertEqual(msgs[0]["tool_calls"][0]["extra_content"], {"sig": "abc"})
        self.assertEqual(msgs[1]["tool_call_id"], "1")


if __name__ == "__main__":
    unittest.main()
