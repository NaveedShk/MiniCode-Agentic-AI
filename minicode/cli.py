"""Terminal chat interface for MiniCode."""
from __future__ import annotations

import argparse
import os
import sys

from .agent import Config, Orchestrator, SingleAgent, Team
from .index import BACKEND
from .llm import LLMError, make_provider
from .tools import Approver, Workspace

if os.name == "nt":
    os.system("")  # enable ANSI colours on Windows terminals
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

C = {"dim": "\033[2m", "red": "\033[31m", "green": "\033[32m", "yellow": "\033[33m", "blue": "\033[34m",
     "cyan": "\033[36m", "bold": "\033[1m", "end": "\033[0m"}


def c(color: str, text: str) -> str:
    return f"{C[color]}{text}{C['end']}"


def print_diff(diff: str):
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            print(c("green", line))
        elif line.startswith("-") and not line.startswith("---"):
            print(c("red", line))
        elif line.startswith("@@"):
            print(c("cyan", line))
        else:
            print(c("dim", line))


class CLIApprover(Approver):
    def __init__(self):
        self.auto_edits = False

    def _ask(self, question: str) -> str:
        try:
            return input(c("yellow", question)).strip().lower()
        except EOFError:
            return "n"

    def approve_edit(self, path, diff):
        print(c("bold", f"\nProposed change to {path}:"))
        print_diff(diff)
        if self.auto_edits:
            print(c("dim", "(auto-approved)"))
            return True
        a = self._ask("Apply this change? [y]es / [n]o / [a]lways this session: ")
        if a.startswith("a"):
            self.auto_edits = True
            return True
        return a.startswith("y")

    def approve_command(self, cmd):
        return self._ask(f"\nAllow command: {cmd} ? [y/n]: ").startswith("y")

    def approve_access(self, folder):
        print(c("bold", f"\nMiniCode wants to access a folder outside the project:"))
        print(c("cyan", f"  {folder}"))
        return self._ask("Allow access to this folder for this session? [y/n]: ").startswith("y")


def on_event(kind: str, text: str):
    if kind == "tool":
        print(c("blue", f"  * {text}"))
    elif kind == "agent":
        print(c("cyan", f"  >> {text}"))
    elif kind == "thought":
        print(c("dim", f"  {text[:400]}"))
    elif kind == "result" and os.environ.get("MINICODE_VERBOSE"):
        print(c("dim", f"    {text}"))


HELP = """Commands:
  /mode multi|single   switch between multi-agent orchestrator and single-agent baseline
  /model <spec>        switch model, e.g. auto, gemini, gemini:gemini-2.5-pro, groq, ollama:qwen2.5-coder:7b, anthropic
  /find <name>         instantly look up a function/class in the code index (no LLM call)
  /add-dir <folder>    also allow MiniCode to work in another folder (others are asked for)
  /dirs                list the folders MiniCode may access
  /search <question>   semantic search: find code by meaning, e.g. /search where are passwords hashed
  /diff                show all changes made this session
  /undo                revert the last file change
  /cost                token usage so far
  /auto                toggle auto-approval of edits
  /help, /exit"""


def main(argv=None):
    p = argparse.ArgumentParser(prog="minicode", description="MiniCode multi-agent coding assistant")
    p.add_argument("path", nargs="?", default=None,
                   help="project folder (terminal: default current folder; --web: choose in the browser)")
    p.add_argument("-m", "--model", help="model spec, e.g. gemini or gemini:gemini-2.5-pro")
    p.add_argument("--mode", choices=["multi", "single"], default="multi")
    p.add_argument("-p", "--prompt", help="run one request non-interactively and exit")
    p.add_argument("-y", "--yes", action="store_true", help="auto-approve edits and commands")
    p.add_argument("--web", action="store_true", help="open the web UI instead of the terminal chat")
    p.add_argument("--port", type=int, default=8765, help="port for --web (with --a2a-serve: default 9101)")
    p.add_argument("--add-dir", action="append", default=[], metavar="FOLDER",
                   help="also allow this folder (repeatable). Other folders are allowed on request.")
    p.add_argument("--cascade", metavar="CHEAP,STRONG",
                   help="model cascade, e.g. groq:openai/gpt-oss-20b,groq:openai/gpt-oss-120b "
                        "(start cheap, escalate when tests fail or the reviewer rejects)")
    p.add_argument("--no-faultloc", action="store_true", help="disable fault localisation")
    p.add_argument("--no-browser", action="store_true", help="with --web: don't open a browser")
    p.add_argument("--no-guardrail", action="store_true",
                   help="allow questions outside programming/software (scope guardrail off)")
    g = p.add_argument_group("MCP / A2A")
    g.add_argument("--mcp-server", action="store_true",
                   help="run as an MCP server over stdio (for Claude Code, Claude Desktop, Cursor, ...)")
    g.add_argument("--a2a-serve", metavar="ROLE", choices=["retriever", "coder", "debugger", "reviewer", "security", "team"],
                   help="publish one agent (or the whole team) as an A2A agent over HTTP")
    g.add_argument("--host", default="127.0.0.1", help="with --a2a-serve: address to listen on")
    g.add_argument("--allow-write", action="store_true",
                   help="with --mcp-server / --a2a-serve: allow file edits and commands (default read-only). "
                        "A2A: each edit/command is approved by the calling agent's user")
    g.add_argument("--auto-approve", action="store_true",
                   help="with --a2a-serve --allow-write: don't ask the caller, approve every edit/command")
    g.add_argument("--mcp-http", action="store_true",
                   help="with --mcp-server: serve over HTTP at http://HOST:PORT/mcp instead of stdio (default port 8790)")
    g.add_argument("--a2a-agent", action="append", default=[], metavar="NAME=URL",
                   help="use a remote A2A agent, e.g. reviewer=http://127.0.0.1:9101 (repeatable)")
    g.add_argument("--a2a-card", metavar="URL", help="print the Agent Card of an A2A agent and exit")
    args = p.parse_args(argv)
    if args.mcp_server:
        from .mcp import serve as mcp_serve
        return mcp_serve(os.path.abspath(args.path or "."), args.allow_write, args.model, args.mcp_http,
                         args.host, args.port if args.port != 8765 else 8790)
    if args.a2a_serve:
        from .a2a import serve as a2a_serve
        port = args.port if args.port != 8765 else 9101
        return a2a_serve(os.path.abspath(args.path or "."), args.a2a_serve, args.host, port,
                         args.allow_write, args.model, args.auto_approve)
    if args.a2a_card:
        import json as _json
        from .a2a import A2AClient
        print(_json.dumps(A2AClient(args.a2a_card).card(), indent=2))
        return 0
    if args.web:
        from .web import main as web_main
        return web_main(([args.path] if args.path else []) + ["--port", str(args.port)] + (["-m", args.model] if args.model else [])
                        + [x for d in args.add_dir for x in ("--add-dir", d)]
                        + (["--cascade", args.cascade] if args.cascade else [])
                        + (["--no-faultloc"] if args.no_faultloc else [])
                        + (["--no-browser"] if args.no_browser else [])
                        + (["--no-guardrail"] if args.no_guardrail else []))

    root = os.path.abspath(args.path or ".")
    config = Config.load(root)
    if args.model:
        config.model = args.model
    if args.cascade:
        config.cascade = [s.strip() for s in args.cascade.split(",") if s.strip()]
    if args.no_faultloc:
        config.fault_localization = False
    if args.no_guardrail:
        config.scope_guardrail = False
    for item in args.a2a_agent:
        name, _, url = item.partition("=")
        if url:
            config.a2a_agents = {**config.a2a_agents, name.strip(): url.strip()}
    approver = Approver() if args.yes else CLIApprover()
    try:
        ws = Workspace(root, approver=approver, on_event=on_event, extra_dirs=args.add_dir)
    except (FileNotFoundError, PermissionError) as e:
        print(c("red", str(e)))
        return 1
    try:
        team = Team(ws, config, on_event=on_event)
    except LLMError as e:
        print(c("red", f"Model setup failed: {e}"))
        return 1
    mode = args.mode
    orch = Orchestrator(team)
    single = SingleAgent(team)

    def ask(text: str):
        try:
            ans = (orch if mode == "multi" else single).run(text)
            print("\n" + c("bold", "MiniCode: ") + ans + "\n")
        except LLMError as e:
            print(c("red", f"LLM error: {e}"))
        except KeyboardInterrupt:
            print(c("yellow", "\nInterrupted."))

    if args.prompt:
        ask(args.prompt)
        return 0

    m = team.llms["orchestrator"]
    print(c("bold", "MiniCode") + c("dim", f"  project: {root}"))
    print(c("dim", f"model: {m.name}:{m.model} | mode: {mode} | index: {BACKEND}, "
                   f"{len(ws.index.symbols)} symbols | /help for commands"))
    while True:
        try:
            line = input(c("green", "\nyou> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.startswith("/"):
            cmd, _, arg = line[1:].partition(" ")
            arg = arg.strip()
            if cmd in ("exit", "quit", "q"):
                break
            elif cmd == "help":
                print(HELP)
            elif cmd == "mode" and arg in ("multi", "single"):
                mode = arg
                print(f"mode = {mode}")
            elif cmd == "model" and arg:
                try:
                    prov = make_provider(arg)
                    for k in team.llms:
                        team.llms[k] = prov
                    single = SingleAgent(team)
                    print(f"model = {prov.name}:{prov.model}")
                except LLMError as e:
                    print(c("red", str(e)))
            elif cmd == "search" and arg:
                print(team.all_tools["semantic_search"].fn(arg))
            elif cmd == "find" and arg:
                print(team.all_tools["get_function"].fn(arg))
            elif cmd == "add-dir" and arg:
                try:
                    print(f"allowed: {ws.add_dir(arg.strip(chr(34)))}")
                except (FileNotFoundError, PermissionError) as e:
                    print(c("red", str(e)))
            elif cmd == "dirs":
                print("project: " + ws.root)
                for d in ws.extra_dirs:
                    print("added:   " + d)
                for d in ws.granted:
                    print("granted: " + d)
            elif cmd == "diff":
                print_diff(ws.session_diff())
            elif cmd == "undo":
                print(ws.undo())
            elif cmd == "cost":
                s = team.stats
                print(f"LLM calls: {s.llm_calls}, tool calls: {s.tool_calls}, tokens in/out: "
                      f"{s.input_tokens}/{s.output_tokens}")
                for a, v in s.per_agent.items():
                    print(f"  {a:<13} calls={v['calls']:<4} in={v['in']:<8} out={v['out']}")
                print("by model:")
                for m, v in s.per_model.items():
                    print(f"  {m:<30} calls={v['calls']:<4} in={v['in']:<8} out={v['out']}")
                for e in s.escalations:
                    print(f"  escalated to {e['to']}: {e['reason']}")
            elif cmd == "auto" and isinstance(approver, CLIApprover):
                approver.auto_edits = not approver.auto_edits
                print(f"auto-approve edits = {approver.auto_edits}")
            else:
                print(HELP)
            continue
        ask(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
