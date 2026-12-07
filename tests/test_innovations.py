"""Tests for fault localisation (SBFL) and the model cascade. Offline: scripted MockProvider models."""
import os
import shutil
import tempfile
import textwrap
import unittest

from minicode.agent import Config, Orchestrator, Team
from minicode.faultloc import format_report, localize
from minicode.llm import CascadeProvider, LLMError, LLMProvider, Response
from minicode.tools import Workspace


def write(root, name, text):
    with open(os.path.join(root, name), "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(text).lstrip())


class TestFaultLocalisation(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        write(self.root, "shop.py", """
            def price_with_tax(p):
                return round(p * 1.1, 2)


            def discount(p, pct):
                factor = 1 + pct / 100
                return round(p * factor, 2)
            """)
        write(self.root, "test_shop.py", """
            import unittest
            from shop import discount, price_with_tax

            class T(unittest.TestCase):
                def test_tax(self): self.assertEqual(price_with_tax(10), 11.0)
                def test_discount(self): self.assertEqual(discount(100, 10), 90.0)
                def test_no_discount(self): self.assertEqual(discount(100, 0), 100.0)
            """)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_ranks_buggy_function_first(self):
        rep = localize(self.root)
        self.assertEqual(rep["status"], "ok")
        self.assertEqual((rep["n_tests"], rep["n_failed"]), (3, 1))
        self.assertEqual(rep["functions"][0]["function"], "discount")
        self.assertEqual(rep["functions"][0]["rank"], 1)
        names = [f["function"] for f in rep["functions"]]
        self.assertTrue(names.index("price_with_tax") > 0 if "price_with_tax" in names else True)
        text = format_report(rep)
        self.assertIn("discount in shop.py", text)
        self.assertIn("110.0 != 90.0", text)

    def test_runtime_error_captures_values(self):
        write(self.root, "shop.py", """
            def price_with_tax(p):
                return round(p * 1.1, 2)


            def discount(p, pct):
                rates = {0: 1.0}
                return round(p * rates[pct], 2)
            """)
        rep = localize(self.root)
        f = rep["failures"][0]
        self.assertEqual(f["error"], "KeyError")
        self.assertEqual(f["locals"]["pct"], "10")
        self.assertIn("values in discount", format_report(rep))

    def test_infinite_loop_is_reported_not_hung(self):
        write(self.root, "shop.py", """
            def price_with_tax(p):
                return round(p * 1.1, 2)


            def discount(p, pct):
                while pct > 0:
                    p = p
                return p
            """)
        rep = localize(self.root, budget=1.0)
        self.assertIn("TestTimeout", [f["error"] for f in rep["failures"]])

    def test_all_pass(self):
        write(self.root, "shop.py", """
            def price_with_tax(p):
                return round(p * 1.1, 2)


            def discount(p, pct):
                return round(p * (1 - pct / 100), 2)
            """)
        self.assertEqual(localize(self.root)["status"], "all_pass")


class TestCascade(unittest.TestCase):
    def test_provider_escalates_on_error(self):
        class Broken(LLMProvider):
            model = "cheap"

            def chat(self, messages, tools=None):
                raise LLMError("HTTP 400 malformed tool call")

        class Good(LLMProvider):
            model = "strong"

            def chat(self, messages, tools=None):
                return Response("ok")

        seen = []
        c = CascadeProvider([Broken(), Good()], lambda m, r: seen.append(m))
        self.assertEqual(c.chat([]).text, "ok")
        self.assertEqual((c.model, seen), ("strong", ["strong"]))
        self.assertFalse(c.can_escalate())

    def test_team_escalates_when_cheap_fix_fails_tests(self):
        root = tempfile.mkdtemp()
        try:
            write(root, "calc.py", "def add(a, b):\n    return a - b\n")
            write(root, "test_calc.py", """
                import unittest
                from calc import add

                class T(unittest.TestCase):
                    def test_add(self): self.assertEqual(add(2, 3), 5)
                """)
            cheap = [
                [["ask_coder", {"task": "fix add in calc.py"}]],                                    # orchestrator
                [["edit_file", {"path": "calc.py", "old_string": "a - b", "new_string": "a * b"}]],  # coder (wrong)
                "Fixed add.",                                                                      # coder
                [["verify_changes", {"goal": "add should add"}]],                                  # orchestrator
            ]
            strong = [
                [["edit_file", {"path": "calc.py", "old_string": "a * b", "new_string": "a + b"}]],  # debugger
                "Root cause: wrong operator. Fixed.",                                              # debugger
                "VERDICT: APPROVE\nISSUES: none",                                                  # reviewer
                "Done: add() now adds.",                                                           # orchestrator
            ]
            cfg = Config(embedding="off", cascade=[{"provider": "mock", "model": "cheap", "script": cheap},
                                                   {"provider": "mock", "model": "strong", "script": strong}])
            team = Team(Workspace(root), cfg)
            answer = Orchestrator(team).run("add() is broken, fix it")
            with open(os.path.join(root, "calc.py")) as f:
                self.assertIn("a + b", f.read())
            self.assertEqual(answer, "Done: add() now adds.")
            self.assertEqual([e["to"] for e in team.stats.escalations], ["strong"])
            self.assertIn("cheap", team.stats.per_model)
            self.assertIn("strong", team.stats.per_model)
            self.assertEqual(team.stats.tool_counts.get("locate_fault(auto)"), 1)  # debugger got the SBFL report
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_fault_localization_can_be_disabled(self):
        root = tempfile.mkdtemp()
        try:
            team = Team(Workspace(root), Config(embedding="off", fault_localization=False,
                                                model={"provider": "mock", "script": []}))
            self.assertNotIn("locate_fault", team.all_tools)
            self.assertNotIn("locate_fault", Orchestrator(team).tools)
            self.assertNotIn("locate_fault", team.agent("debugger").tools)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class TestScopeGuardrail(unittest.TestCase):
    def _team(self, on):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        return Team(Workspace(root), Config(embedding="off", scope_guardrail=on,
                                            model={"provider": "mock", "script": []}))

    def test_rule_reaches_entry_agents_only(self):
        from minicode.agent import SingleAgent
        team = self._team(True)
        orch_prompt = Orchestrator(team)._new_loop().messages[0]["content"]
        self.assertTrue(orch_prompt.startswith("# Scope"))  # decided before anything else
        self.assertIn("only help with programming and software", orch_prompt)
        self.assertIn("only help with programming and software", SingleAgent(team).loop.messages[0]["content"])
        self.assertNotIn("# Scope", team.agent("coder").messages[0]["content"])  # specialists get tasks, not users

    def test_can_be_switched_off(self):
        from minicode.agent import SingleAgent
        team = self._team(False)
        self.assertNotIn("# Scope", Orchestrator(team)._new_loop().messages[0]["content"])
        self.assertNotIn("# Scope", SingleAgent(team).loop.messages[0]["content"])

    def test_single_agent_keeps_rule_after_refresh(self):
        from minicode.agent import SingleAgent
        team = Team(Workspace(tempfile.mkdtemp()), Config(embedding="off", model={"provider": "mock", "script": ["hi"]}))
        sa = SingleAgent(team)
        sa.run("hello")
        self.assertIn("# Scope", sa.loop.messages[0]["content"])


class TestAutoModel(unittest.TestCase):
    def test_auto_chain_uses_available_keys(self):
        import os
        from unittest import mock
        from minicode.llm import FallbackProvider, LLMError, make_provider
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "x", "GEMINI_API_KEY": "", "GEMINI_API_KEYS": "", "GROQ_API_KEYS": "", "GROQ_MODELS": ""}):
            p = make_provider("auto")
            self.assertEqual([q.model for q in p.providers],
                             ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "x", "GEMINI_API_KEY": "y", "GEMINI_API_KEYS": "", "GROQ_API_KEYS": "", "GROQ_MODELS": ""}):
            p = make_provider("auto")
            self.assertEqual(len(p.providers), 4)
            self.assertIsInstance(p.providers[-1], FallbackProvider)  # Gemini chain as the last resort
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "", "GEMINI_API_KEY": "", "GEMINI_API_KEYS": "", "GROQ_API_KEYS": "", "GROQ_MODELS": ""}):
            with self.assertRaises(LLMError):
                make_provider("auto")


class TestMultipleGroqKeys(unittest.TestCase):
    def test_same_model_on_next_key_first(self):
        import os
        from unittest import mock
        from minicode.llm import make_provider
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "k1", "GROQ_API_KEYS": "k2", "GEMINI_API_KEY": "",
                                          "GEMINI_API_KEYS": ""}):
            p = make_provider("auto")
            self.assertEqual([(q.model.split("/")[-1], q.api_key) for q in p.providers[:3]],
                             [("qwen3.8-27b", "k1"), ("qwen3.8-27b", "k2"), ("gpt-oss-120b", "k1")])

    def test_revoked_key_is_skipped(self):
        from minicode.llm import FallbackProvider, LLMError, LLMProvider, Response

        class Revoked(LLMProvider):
            model, api_key = "m", "old"

            def chat(self, messages, tools=None):
                raise LLMError("HTTP 401 from groq: invalid api key")

        class Works(LLMProvider):
            model, api_key = "m", "new"

            def chat(self, messages, tools=None):
                return Response("ok")

        self.assertEqual(FallbackProvider([Revoked(), Works()], on_switch=lambda *a: None).chat([]).text, "ok")
