"""Agents.

* AgentLoop   - the single reusable loop: LLM -> tool calls -> observe -> repeat (step limit).
* Specialists - Retriever, Coder, Debugger, Reviewer = AgentLoop + own prompt + own tool subset.
* Orchestrator - AgentLoop whose tools are the specialists ("ask_coder", ...), plus a
                 code-controlled verify loop: run tests -> Debugger fixes -> rerun (retry limit).
* SingleAgent - one agent with every tool (baseline for the ablation study).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field

from .llm import CascadeProvider, FallbackProvider, LLMProvider, Usage, make_provider
from .tools import Tool, Workspace, build_tools, call_tool, truncate

PROMPT_DIR = os.path.join(os.path.dirname(__file__), "prompts")


def load_prompt(name: str) -> str:
    with open(os.path.join(PROMPT_DIR, f"{name}.md"), encoding="utf-8") as fh:
        return fh.read()


@dataclass
class Stats:
    llm_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    edit_attempts: int = 0
    edit_failures: int = 0
    debug_rounds: int = 0
    per_agent: dict = field(default_factory=dict)
    per_model: dict = field(default_factory=dict)
    tool_counts: dict = field(default_factory=dict)
    escalations: list = field(default_factory=list)

    def add_usage(self, agent: str, u: Usage, model: str = ""):
        self.llm_calls += 1
        self.input_tokens += u.input_tokens
        self.output_tokens += u.output_tokens
        for d, k in ((self.per_agent, agent), (self.per_model, model or "?")):
            a = d.setdefault(k, {"calls": 0, "in": 0, "out": 0})
            a["calls"] += 1
            a["in"] += u.input_tokens
            a["out"] += u.output_tokens

    def as_dict(self):
        return self.__dict__.copy()


class AgentLoop:
    def __init__(self, name: str, system_prompt: str, tools: dict[str, Tool], llm: LLMProvider,
                 stats: Stats, max_steps: int = 25, on_event=None, project_notes: str = "",
                 cancel: threading.Event | None = None):
        self.name, self.tools, self.llm, self.stats, self.max_steps = name, tools, llm, stats, max_steps
        self.cancel = cancel
        self.on_event = on_event or (lambda kind, text: None)
        sys_prompt = system_prompt
        if project_notes:
            sys_prompt += "\n\n" + project_notes
        self.messages: list[dict] = [{"role": "system", "content": sys_prompt}]

    def compact(self, keep_last: int = 12, max_chars: int = 120_000):
        """Context management: shrink old tool outputs once the transcript gets large."""
        total = sum(len(m.get("content") or "") for m in self.messages)
        if total < max_chars:
            return
        for m in self.messages[1:-keep_last]:
            if m["role"] == "tool" and len(m["content"]) > 400:
                m["content"] = m["content"][:300] + "\n...[older output removed to save context]"

    def run(self, task: str) -> str:
        self.messages.append({"role": "user", "content": task})
        schemas = [t.schema() for t in self.tools.values()]
        for step in range(self.max_steps):
            if self.cancel is not None and self.cancel.is_set():
                return "Stopped by the user."
            self.compact()
            resp = self.llm.chat(self.messages, schemas or None)
            self.stats.add_usage(self.name, resp.usage, getattr(self.llm, "model", ""))
            self.messages.append({"role": "assistant", "content": resp.text, "tool_calls": resp.tool_calls})
            if resp.text and resp.tool_calls:
                self.on_event("thought", f"[{self.name}] {resp.text}")
            if not resp.tool_calls:
                return resp.text or "(no answer)"
            for tc in resp.tool_calls:
                self.stats.tool_calls += 1
                self.stats.tool_counts[tc.name] = self.stats.tool_counts.get(tc.name, 0) + 1
                self.on_event("tool", f"[{self.name}] {tc.name}({_short_args(tc.args)})")
                result = call_tool(self.tools, tc.name, tc.args)
                if tc.name in ("edit_file", "write_file"):
                    self.stats.edit_attempts += 1
                    if result.startswith("Error"):
                        self.stats.edit_failures += 1
                self.on_event("result", f"[{self.name}] {tc.name} -> {result[:300]}")
                self.messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                                      "content": truncate(result)})
        return f"Stopped: reached the step limit ({self.max_steps}) for {self.name}."


def _short_args(args: dict) -> str:
    parts = []
    for k, v in args.items():
        s = json.dumps(v) if not isinstance(v, str) else repr(v)
        parts.append(f"{k}={s[:60] + '...' if len(s) > 60 else s}")
    return ", ".join(parts)


# ------------------------------------------------------------------ specialists
AGENT_TOOLS = {
    "retriever": ["list_files", "semantic_search", "search_code", "get_function", "code_outline", "read_file"],
    "coder": ["read_file", "get_function", "semantic_search", "search_code", "list_files", "edit_file", "write_file"],
    "debugger": ["locate_fault", "run_command", "read_file", "get_function", "semantic_search", "search_code",
                 "edit_file", "list_files"],
    "reviewer": ["read_file", "get_function", "search_code"],
}


@dataclass
class Config:
    model: str | dict | list = "auto"  # auto = Groq models, then Gemini (whichever keys exist)
    agent_models: dict = field(default_factory=dict)  # per-agent override, e.g. {"retriever": "gemini:gemini-flash-lite-latest"}
    max_steps: int = 25
    max_debug_rounds: int = 3
    test_command: str = ""          # e.g. "pytest -q"; empty = auto-detect
    review: bool = True
    embedding: str = "auto"     # semantic search: auto | gemini | none (bm25 only) | off (no tool)
    fault_localization: bool = True  # locate_fault tool + automatic report when tests fail
    scope_guardrail: bool = True     # only programming/software requests (prompts/scope.md)
    cascade: list = field(default_factory=list)  # model tiers cheap -> strong; overrides model/agent_models
    # MCP: external tool servers, e.g. {"git": {"command": "uvx", "args": ["mcp-server-git"], "agents": ["retriever"]}}
    mcp_servers: dict = field(default_factory=dict)
    # A2A: remote agents, e.g. {"reviewer": "http://127.0.0.1:9101"} (a specialist runs remotely) or
    #      {"security": {"url": "http://host:9200", "token": "..."}} (an extra agent the Orchestrator can ask)
    a2a_agents: dict = field(default_factory=dict)

    @classmethod
    def load(cls, root: str) -> "Config":
        cfg = cls()
        for path in (os.path.join(root, "minicode.json"), os.path.expanduser("~/.minicode.json")):
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    for k, v in json.load(fh).items():
                        if hasattr(cfg, k):
                            setattr(cfg, k, v)
                break
        if os.environ.get("MINICODE_MODEL"):
            cfg.model = os.environ["MINICODE_MODEL"]
        return cfg


class Team:
    """Holds the workspace, shared stats and one LLM provider per agent."""

    def __init__(self, ws: Workspace, config: Config, llm: LLMProvider | None = None,
                 llms: dict[str, LLMProvider] | None = None, on_event=None):
        self.ws, self.config, self.stats = ws, config, Stats()
        self.cancel = threading.Event()
        ws.embedding = config.embedding
        self.on_event = on_event or (lambda k, t: None)
        self.all_tools = build_tools(ws)
        if config.embedding == "off":  # semantic search disabled entirely
            self.all_tools.pop("semantic_search", None)
        if not config.fault_localization:
            self.all_tools.pop("locate_fault", None)
        self.cascade: CascadeProvider | None = None
        if config.cascade and not llm and not llms:
            self.cascade = CascadeProvider([make_provider(s) for s in config.cascade], self._on_escalate)
            base = self.cascade
            self.llms = {a: base for a in ["orchestrator", "single", *AGENT_TOOLS]}
        else:
            base = llm or make_provider(config.model)
            self.llms = {a: (llms or {}).get(a) or (make_provider(config.agent_models[a])
                                                   if a in config.agent_models else base)
                         for a in ["orchestrator", "single", *AGENT_TOOLS]}
        for p in set(self.llms.values()):
            self.attach(p)
        self._connect_mcp()
        self.remote = self._connect_a2a()
        notes_path = os.path.join(ws.root, "MINICODE.md")
        self._minicode_md = open(notes_path, encoding="utf-8").read() if os.path.isfile(notes_path) else ""

    # ---- MCP: tools from external servers ----
    def _connect_mcp(self):
        self.mcp_clients, self.mcp_tools = [], {}  # role -> extra tool names
        if not self.config.mcp_servers:
            return
        from .mcp import connect_all
        self.mcp_clients = connect_all(self.config.mcp_servers, self.ws.root, self.on_event)
        for client in self.mcp_clients:
            tools = client.as_tools(lambda text: self.ws.approver.approve_command(text), self.on_event, self.cancel)
            self.all_tools.update(tools)  # the single agent gets everything
            for role in self.config.mcp_servers[client.name].get("agents", ["retriever"]):
                self.mcp_tools.setdefault(role, []).extend(tools)

    # ---- A2A: agents running elsewhere ----
    def _connect_a2a(self) -> dict:
        from .a2a import A2AClient
        remote = {}
        for name, spec in (self.config.a2a_agents or {}).items():
            spec = {"url": spec} if isinstance(spec, str) else spec
            if spec.get("disabled"):
                continue
            remote[name] = A2AClient(spec["url"], spec.get("token"), spec.get("timeout", 600))
        return remote

    def run_agent(self, role: str, task: str) -> str:
        """Run a specialist: in-process, or over A2A when minicode.json maps it to a remote agent."""
        client = self.remote.get(role)
        if client is None:
            return self.agent(role).run(task)
        self.on_event("agent", f"[A2A] sending task to {role} at {client.url}")
        self.stats.tool_counts[f"a2a:{role}"] = self.stats.tool_counts.get(f"a2a:{role}", 0) + 1
        try:
            return client.ask(task, approver=self.ws.approver, on_event=self.on_event, label=role)
        except Exception as e:
            if role in AGENT_TOOLS:  # remote copy unreachable -> fall back to the local agent
                self.on_event("agent", f"[A2A] {role} unreachable ({e}) - running it locally")
                return self.agent(role).run(task)
            return f"Error: remote agent '{role}' failed: {e}"

    def review_agents(self) -> dict:
        """Remote A2A agents (not our own specialists) whose Agent Card has a skill tagged "review", e.g. a
        security reviewer. The verify loop sends them every diff automatically."""
        return {n: c for n, c in self.remote.items() if n not in AGENT_TOOLS and "review" in c.skills_tags()}

    def close(self):
        for c in self.mcp_clients:
            c.close()

    def attach(self, provider: LLMProvider):
        """Route model-switch notices of fallback chains (also inside a cascade) to the UI."""
        for p in getattr(provider, "tiers", [provider]):
            if isinstance(p, FallbackProvider):
                p.on_switch = self._on_switch
                for inner in p.providers:  # e.g. the Gemini chain inside "auto"
                    self.attach(inner)

    def _on_switch(self, old: str, new: str | None, reason: str):
        msg = f"model {old} is {reason}" + (f" - switching to {new}" if new else " - no models left")
        self.on_event("agent", msg)

    @property
    def notes(self) -> str:
        """Environment + project instructions appended to every agent's system prompt (rebuilt per agent,
        so folders the user allows mid-session are picked up)."""
        ws = self.ws
        lines = ["# Environment", f"Project folder (relative paths are relative to it): {ws.root}"]
        others = ws.extra_dirs + ws.granted
        if others:
            lines.append("Other folders you may use (with absolute paths): " + "; ".join(others))
        lines.append("You can also work with files elsewhere on this computer by using absolute paths; the user "
                     "is asked to allow each new folder first. Credential and system folders are always blocked. "
                     "Questions that need no files (general programming help, writing standalone code) can be "
                     "answered directly.")
        text = "\n".join(lines)
        if self._minicode_md:
            text += f"\n\n# Project instructions (MINICODE.md)\n{self._minicode_md}"
        return text

    def entry_prompt(self, role: str) -> str:
        """System prompt for the agents that receive the user's request directly (orchestrator / single).
        With the scope guardrail on, the domain rule comes FIRST so it is decided before anything else."""
        base = load_prompt(role)
        return (load_prompt("scope") + "\n\n" + base) if self.config.scope_guardrail else base

    def _on_escalate(self, model: str, reason: str):
        self.stats.escalations.append({"to": model, "reason": reason})
        self.on_event("agent", f"escalating to a stronger model ({model}): {reason}")

    def escalate(self, reason: str) -> bool:
        return bool(self.cascade and self.cascade.escalate(reason))

    def run_tests(self) -> tuple[bool, str] | None:
        cmd = self.detect_test_command()
        if not cmd:
            return None
        result = self.all_tools["run_command"].fn(cmd, 120)
        return result.startswith("exit code: 0"), result

    def agent(self, role: str) -> AgentLoop:
        tools = {n: self.all_tools[n] for n in AGENT_TOOLS[role] + self.mcp_tools.get(role, []) if n in self.all_tools}
        return AgentLoop(role, load_prompt(role), tools, self.llms[role], self.stats,
                         self.config.max_steps, self.on_event, self.notes, self.cancel)

    def detect_test_command(self) -> str | None:
        if self.config.test_command:
            return self.config.test_command
        for dirpath, dirnames, filenames in os.walk(self.ws.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("venv", "__pycache__")]
            if any(f.startswith("test_") and f.endswith(".py") for f in filenames):
                try:
                    import pytest  # noqa: F401
                    return "python -m pytest -q -x --tb=short"
                except ImportError:
                    return "python -m unittest discover -q"
        return None


class SingleAgent:
    """Baseline: one agent, all tools, no orchestration."""

    def __init__(self, team: Team):
        self.team = team
        self.loop = AgentLoop("single", team.entry_prompt("single"), team.all_tools, team.llms["single"],
                              team.stats, team.config.max_steps * 2, team.on_event, team.notes, team.cancel)
        self.prior = ""  # summary of an earlier (reopened) session, prepended to the next request once

    def run(self, request: str) -> str:
        self.loop.messages[0]["content"] = self.team.entry_prompt("single") + "\n\n" + self.team.notes  # refresh
        if self.prior:
            request, self.prior = f"{self.prior}\n\nUser request: {request}", ""
        answer = self.loop.run(request)
        team = self.team
        if team.cascade and team.cascade.can_escalate() and team.ws.changes and not team.cancel.is_set():
            res = team.run_tests()
            if res and not res[0] and team.escalate("tests still fail at the end of the task"):
                answer = self.loop.run(f"The tests still fail:\n{res[1][-4000:]}\n\nFind and fix the remaining "
                                       "problem, then run the tests again.")
        return answer


class Orchestrator:
    """Plans, delegates to specialists, then verifies with tests + review."""

    def __init__(self, team: Team):
        self.team = team
        self.history: list[str] = []
        ev = team.on_event

        def delegate(role: str):
            def fn(task: str) -> str:
                ev("agent", f"-> {role}: {task}")
                n_changes = len(team.ws.changes)
                out = team.run_agent(role, task)
                if len(team.ws.changes) > n_changes:
                    out += f"\n\n[{len(team.ws.changes) - n_changes} file change(s) applied]"
                ev("agent", f"<- {role} done")
                return out
            return fn

        def verify(goal: str = "") -> str:
            return self.verify_loop(goal)

        task_param = {"type": "object", "properties": {"task": {
            "type": "string", "description": "Self-contained instruction with all needed context "
                                            "(file paths, function names, what to change)."}},
                      "required": ["task"]}
        self.tools = {
            "ask_retriever": Tool("ask_retriever", "Find code: files, functions, classes, usages. "
                                                   "Returns locations + relevant snippets.", task_param,
                                  delegate("retriever")),
            "ask_coder": Tool("ask_coder", "Write new code or modify existing code.", task_param,
                              delegate("coder")),
            "ask_debugger": Tool("ask_debugger", "Run code/tests, diagnose errors and fix them.", task_param,
                                 delegate("debugger")),
            "verify_changes": Tool("verify_changes", "After code changes: run the project's tests, let the "
                                                     "Debugger fix failures (limited retries), then have the "
                                                     "Reviewer check the diff. Call once after edits.",
                                   {"type": "object", "properties": {"goal": {"type": "string"}}, "required": []},
                                   verify),
        }
        if "locate_fault" in team.all_tools:
            self.tools["locate_fault"] = team.all_tools["locate_fault"]
        # A2A: every remote agent that is not one of our specialists becomes an extra delegate tool
        for name, client in team.remote.items():
            if name in AGENT_TOOLS:
                continue
            try:
                card = client.card()
                desc = card.get("description") or card.get("name") or name
                ev("agent", f"[A2A] discovered agent '{card.get('name', name)}' at {client.url}")
            except Exception as e:
                ev("agent", f"[A2A] agent '{name}' unavailable: {e}")
                continue
            tool = f"ask_{re.sub(r'[^a-zA-Z0-9_]', '_', name)}"
            self.tools[tool] = Tool(tool, f"[Remote A2A agent] {desc}"[:1000], task_param, delegate(name))

    def verify_loop(self, goal: str = "") -> str:
        """Code-controlled debug loop (deterministic, robust on weak models)."""
        team, report = self.team, []
        cmd = team.detect_test_command()
        if cmd:
            run = team.all_tools["run_command"].fn
            for rnd in range(team.config.max_debug_rounds + 1):
                if team.cancel.is_set():
                    report.append("Verification stopped by the user.")
                    break
                result = run(cmd, 120)
                passed = result.startswith("exit code: 0")
                team.on_event("agent", f"tests {'PASSED' if passed else 'FAILED'} (round {rnd})")
                if passed:
                    report.append(f"Tests pass (`{cmd}`) after {rnd} debug round(s).")
                    break
                if rnd == team.config.max_debug_rounds:
                    report.append(f"Tests still failing after {rnd} debug rounds:\n{result[-2500:]}")
                    break
                if rnd == 0:  # the first (cheap) attempt failed verification -> stronger model takes over
                    team.escalate("tests failed after the change")
                team.stats.debug_rounds += 1
                fault = ""
                if "locate_fault" in team.all_tools:
                    team.on_event("agent", "running fault localisation (tests with coverage)")
                    fault = "\n\n" + team.all_tools["locate_fault"].fn()
                    team.stats.tool_counts["locate_fault(auto)"] = team.stats.tool_counts.get("locate_fault(auto)", 0) + 1
                team.run_agent("debugger",
                    f"Goal of the change: {goal or '(see diff)'}\n"
                    f"The test command `{cmd}` failed:\n{result[-5000:]}{fault}\n\n"
                    "Find the root cause and fix the code (not the tests, unless the test itself is clearly wrong). "
                    "Re-run the tests to confirm.")
        else:
            report.append("No tests found in the project; skipped test verification.")
        if team.config.review and team.ws.changes:
            team.on_event("agent", "-> reviewer")
            review = team.run_agent("reviewer",
                f"Goal of the change: {goal or '(unspecified)'}\nReview this diff:\n\n{truncate(team.ws.session_diff(), 15000)}")
            report.append(f"Reviewer: {review}")
            if "REQUEST_CHANGES" in review.upper().replace(" ", "_"):
                team.escalate("the reviewer requested changes")
            for name in team.review_agents():  # extra reviewers discovered over A2A (by skill tag)
                team.on_event("agent", f"-> {name} (A2A review agent)")
                diff_text = truncate(team.ws.session_diff(), 15000)
                extra = team.run_agent(name, f"Goal of the change: {goal or '(unspecified)'}\n"
                                             f"Review this diff:\n\n{diff_text}")
                report.append(f"{name.capitalize()} reviewer (A2A): {extra}")
                if "REQUEST_CHANGES" in extra.upper().replace(" ", "_"):
                    team.escalate(f"the {name} reviewer requested changes")
        return "\n\n".join(report)

    def _new_loop(self) -> AgentLoop:
        return AgentLoop("orchestrator", self.team.entry_prompt("orchestrator"), self.tools, self.team.llms["orchestrator"],
                         self.team.stats, 15, self.team.on_event, self.team.notes, self.team.cancel)

    def run(self, request: str) -> str:
        team = self.team
        context = ""
        if self.history:
            context = "Earlier in this session:\n" + "\n".join(self.history[-6:]) + "\n\n"
        answer = self._new_loop().run(context + "User request: " + request)
        # cascade: if the task ends with failing tests and a stronger tier exists, give it one more pass
        if team.cascade and team.cascade.can_escalate() and team.ws.changes and not team.cancel.is_set():
            res = team.run_tests()
            if res and not res[0] and team.escalate("tests still fail at the end of the task"):
                answer = self._new_loop().run(
                    context + "User request: " + request + "\n\nA first attempt (by a smaller model) changed the code "
                    f"but the tests still fail:\n{res[1][-4000:]}\n\nFinish the task: find and fix the remaining problem.")
        self.history.append(f"- User: {request[:300]}\n  You: {answer[:500]}")
        return answer


def run_task(root: str, request: str, mode: str = "multi", config: Config | None = None,
             approver=None, on_event=None, llm: LLMProvider | None = None) -> dict:
    """Headless entry point (used by evaluation)."""
    ws = Workspace(root, approver=approver) if approver else Workspace(root)
    ws.on_event = on_event
    team = Team(ws, config or Config.load(root), llm=llm, on_event=on_event)
    t0 = time.time()
    try:
        runner = Orchestrator(team) if mode == "multi" else SingleAgent(team)
        answer, error = runner.run(request), None
    except Exception as e:
        answer, error = "", f"{type(e).__name__}: {e}"
    return {"answer": answer, "error": error, "seconds": round(time.time() - t0, 1),
            "stats": team.stats.as_dict(), "changes": len(ws.changes)}
