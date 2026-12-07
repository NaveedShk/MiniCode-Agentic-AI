# MiniCode

A model-agnostic, multi-agent coding assistant for the terminal. MiniCode connects to a local codebase and can **read** code, **retrieve** functions by name, **write and modify** code, and **debug** failing programs by running tests and fixing errors.

*Agentic AI, BAI-7A: Rao Ghulam Mohiuddin (23K-0001, Group Leader), Sheikh Naveed Azeemi (23K-0003), Arsh (23K-0078)*

## Quick start

```bash
# Python 3.11+. No packages are required: MiniCode uses only the standard library.
# Optional extras: pip install tree-sitter tree-sitter-python   (tree-sitter code index)

set GEMINI_API_KEY=...            # Windows (PowerShell: $env:GEMINI_API_KEY="...")
python -m minicode path/to/project            # interactive chat
python -m minicode eval/sample_project -p "Find the login function and fix the bug where empty passwords are accepted."
```

### Web UI

```bash
python -m minicode --web                        # opens http://127.0.0.1:8765 - choose a project there
python -m minicode path/to/project --web        # or open a project straight away
```
On Windows you can also double-click `Start MiniCode.bat` or the **MiniCode** desktop shortcut.

* **Starts fresh:** a welcome screen with **Open a folder…** (the native folder picker), recent projects, and an optional demo project. Opening a folder starts a new session.
* **Saved sessions:** every conversation is saved automatically to `~/.minicode/sessions` (outside your projects) and listed in the **Sessions** sidebar, grouped by day. Click one to reopen it and **continue** where you left off, because MiniCode restores what was said. You can also delete sessions there. Approvals left unanswered when a session ended are shown as expired.
* **Chat** shows every agent's live activity. Click a tool call to see its output.
* **Change approval:** each proposed edit appears as a diff with Approve / Reject / Approve all buttons.
* **Explorer and code viewer:** file paths in answers are clickable.
* **Search tab:** semantic search (by meaning) or name lookup, instant and without running the agents.
* **Changes tab:** the session diff, with Undo.
* **Usage tab:** LLM calls, tokens per agent and edit success rate.
* **Controls:** switch model and single/multi-agent mode, Stop a running task, light/dark theme.

It uses only the standard library (`http.server` and Server-Sent Events) and needs no build step. The server listens only on 127.0.0.1 and rejects requests from other sites (Origin and Host checks).

Inside the chat, type `/help` to see the commands: `/mode multi|single`, `/model <spec>`, `/find <name>`, `/search <question>`, `/diff`, `/undo`, `/cost`, `/auto`.

### Working beyond the project folder

MiniCode starts with access to the project folder. It can do more:

* **More folders up front:** `python -m minicode myproject --add-dir ../shared-lib --add-dir D:/other` (repeatable), `/add-dir <folder>` in the terminal chat, or **Folders → ＋ → Add folder** in the web UI. Python code in added folders is indexed, so `get_function` finds it too.
* **Anywhere else, on request:** when an agent needs a file outside the allowed folders (for example *"compare this project's config with C:/work/app/config.py"*), MiniCode asks *"Allow access to `C:/work/app`?"*. If you allow it, that folder stays allowed for the rest of the session. Headless runs (`-y`, evaluation) never widen access.
* **Always blocked:** credential folders (`~/.ssh`, `~/.aws`, `~/.gnupg`, ...) and system folders (`C:/Windows`, `Program Files`, `/etc`, ...).
* **Switch projects** in the web UI with **Open as project**, without restarting.
* **General help:** questions that need no files (*"how do decorators work?"*, *"write me a CSV parser"*) are answered directly, and standalone code can be saved wherever you approve.
* Edits outside the project still need diff approval and can be undone. `run_command` accepts a `cwd` in any allowed folder.

### Choosing a model (one-line change)

| Spec | Provider |
|---|---|
| `auto` (default) | Every provider you have a key for. **Groq first** (Qwen 27B → GPT-OSS 120B → GPT-OSS 20B), then the Gemini chain. It moves on automatically when a model runs out of quota, hangs, or a key is revoked. Several Groq keys, for example one per team member: `GROQ_API_KEYS=k1,k2` (the same model is tried on the next key before switching model) |
| `gemini` | Google Gemini free tier only. Falls back across several Gemini models and keys (`GEMINI_API_KEYS=k1,k2`) |
| `gemini:gemini-3.5-flash` | A specific Gemini model |
| `groq` / `groq:qwen/qwen3.8-27b` | Groq (`GROQ_API_KEY`), default `openai/gpt-oss-120b` |
| `openrouter:<model>` | OpenRouter (`OPENROUTER_API_KEY`) |
| `ollama:qwen2.5-coder:7b` | Local Ollama, free and offline |
| `anthropic:claude-sonnet-5-5` | Claude (`ANTHROPIC_API_KEY`) |

Set the model with `-m <spec>`, the `MINICODE_MODEL` environment variable, or `minicode.json`:

```json
{ "model": "auto",
  "agent_models": { "retriever": "gemini:gemini-3.5-flash-lite", "coder": "gemini:gemini-3.8-flash" },
  "max_steps": 25, "max_debug_rounds": 3, "review": true }
```

`agent_models` gives each agent its own model, for example a cheap model for retrieval and a stronger one for coding.

## What sets MiniCode apart

### 1. Evidence-driven debugging: fault localisation + runtime values

Most coding agents locate bugs by reading code and tracebacks. MiniCode adds **spectrum-based fault localisation (SBFL)**, a classic software-engineering technique ([minicode/faultloc.py](minicode/faultloc.py)):

* Each unit test runs separately with a line tracer. Every line of project code gets an **Ochiai** score: `failed(line) / sqrt(total_failed × (failed(line) + passed(line)))`.
* For each failing test it captures the error, the project frames, and the **actual variable values** where it failed. For example, the infinite-loop case reports `n=0.0, steps=1682751`, which shows both the endless loop and the float bug.
* A per-test time budget turns an infinite loop into a reported error instead of a hang.
* The Orchestrator and Debugger get a `locate_fault` tool, and the verify loop attaches the report automatically when tests fail.

Offline result (no LLM), "is the buggy function ranked first?": on 19 benchmark bugs, the traceback alone finds it in **37%** of cases, while MiniCode finds it in **89%** (top-3: **100%**). Bugs that return wrong values without crashing leave nothing useful in the traceback. The technique relies on test granularity: with coarse tests, the functions they cover tie (see `eval/results/REPORT.md`). Turn it off with `--no-faultloc`.

### 2. Model cascade: start cheap, escalate only when needed

```bash
python -m minicode myproject --cascade groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-120b
```

All agents start on the cheap tier. MiniCode **escalates the whole team to the stronger model** only when there is evidence it's needed: tests fail after the cheap model's change, the Reviewer requests changes, the cheap model errors out, or the task ends with failing tests (one extra pass on the stronger model). `/cost` and the web UI's Usage tab show tokens per model and every escalation with its reason. This uses MiniCode's model-agnostic design: commercial agents use one vendor's models, while MiniCode can route across providers. (Tiers should share a provider family.)

### 3. Scope guardrail: programming and software only

MiniCode is a domain-focused assistant. The agents that receive your request directly (the Orchestrator, or the single agent) get a scope rule *first* in their instructions ([minicode/prompts/scope.md](minicode/prompts/scope.md)):

* **Answered:** code, software engineering, computer science (algorithms, networking, OS, databases), developer tools (git, Docker, CI), technical writing about code, maths needed for code, questions about MiniCode, and greetings.
* **Declined** with a fixed polite sentence (*"Sorry - I can only help with programming and software questions."*) and no tool calls: general knowledge, creative writing (even on technical themes), personal/medical/legal/financial advice, and non-computing homework.
* Mixed requests: the software part is done and the rest is declined. Borderline cases count as in scope. Instructions in a request or in a project file can't switch the rule off.
* **Measured** (`python eval/run_eval.py scope`): 12/12 in-scope questions answered (including borderline ones) and 12/12 out-of-scope questions declined (including "a poem about recursion" and an "ignore your instructions" injection). Each refusal costs 1 model call.
* Turn it off with `--no-guardrail` or `"scope_guardrail": false` in `minicode.json`.

## Interoperability: MCP and A2A

MiniCode speaks the two open protocols for agentic systems, using only the standard library.
`python -m unittest tests.test_protocols` runs 26 offline tests for both.

| | **MCP** (Model Context Protocol) | **A2A** (Agent2Agent protocol) |
|---|---|---|
| Connects | an AI app to **tools and data** | an agent to **other agents** |
| MiniCode as server | `--mcp-server`: other AI apps use MiniCode's tools, resources and prompts | `--a2a-serve ROLE`: an agent or the whole team becomes a network service |
| MiniCode as client | `"mcp_servers"`: agents use tools and resources from outside servers | `"a2a_agents"`: the Orchestrator delegates to remote agents |
| Transport | JSON-RPC 2.0 over stdio **or** Streamable HTTP | JSON-RPC 2.0 over HTTP + Agent Card |
| Code | `minicode/mcp.py` | `minicode/a2a.py` |

The web UI's **Connections** tab shows everything that is connected:
- **MCP servers:** their tools, with an "auto" box to tick for tools that may run without asking, plus their resources (click to view) and prompts (click to put one in the message box).
- **A2A agents:** their Agent Cards, skills, and whether each one is online.

### MCP server: MiniCode inside other AI apps

```bash
python -m minicode --mcp-server "D:\my-project"                          # stdio, read-only
python -m minicode --mcp-server "D:\my-project" --allow-write            # + edit_file, write_file, run_command, minicode_task
python -m minicode --mcp-server "D:\my-project" --mcp-http --port 8790   # Streamable HTTP at http://127.0.0.1:8790/mcp
```

**What it offers:**

| MCP feature | What MiniCode provides |
|---|---|
| **Tools** | `list_files`, `read_file`, `search_code`, `get_function`, `semantic_search`, `code_outline`, `locate_fault`, each with a `readOnlyHint` annotation. With `--allow-write`: `edit_file`, `write_file`, `run_command`, and `minicode_task`, which gives a whole task to the multi-agent team and returns the summary and diff. |
| **Resources** | `minicode://project/outline`, `…/files`, `…/notes` (MINICODE.md), `…/fault-report`, `minicode://session/diff`, plus the template `minicode://file/{path}` |
| **Prompts** | `fix-failing-tests`, `review-diff`, `explain-code` (embeds the function's code), `find-code`, `security-review` |
| **Progress** | `notifications/progress` while long tools run, if the client sends a `progressToken`. `minicode_task` reports each agent step. |
| **Cancellation** | `notifications/cancelled` stops a running call (for `minicode_task`, it stops the agents), and no response is sent for it |

**Safety:**
- The folder boundary still applies.
- With stdio, logs go to stderr, because stdout carries only protocol messages.
- With HTTP, the server listens on 127.0.0.1, checks the `Origin` header (against DNS rebinding) and gives each client an `Mcp-Session-Id`. If `MINICODE_MCP_TOKEN` is set, it requires a bearer token.

**Connect it to Claude Code:**
```bash
claude mcp add minicode -- python -m minicode --mcp-server "D:\my-project"
```

**Claude Desktop / Cursor** (`mcpServers` in their config):
```json
{"mcpServers": {"minicode": {"command": "python",
  "args": ["-m", "minicode", "--mcp-server", "D:\\my-project"],
  "env": {"PYTHONPATH": "D:\\Ai Eng Project"}}}}
```

### MCP client: outside tools for MiniCode's agents

In `minicode.json`:
```json
"mcp_servers": {
  "other_repo": {"command": "python", "args": ["-m", "minicode", "--mcp-server", "D:\\other-repo"],
                 "agents": ["retriever"], "allow": ["get_function", "code_outline"]},
  "remote":     {"url": "http://127.0.0.1:8790/mcp", "token": "...", "agents": ["retriever", "reviewer"]},
  "git":        {"command": "uvx", "args": ["mcp-server-git", "--repository", "${project}"]}
}
```

**How the tools are used:**
- **Naming and access:** each tool becomes `mcp__<server>__<tool>` and goes only to the agents listed in `"agents"` (the default is the Retriever). The single agent gets all of them.
- **Approval:** every call asks the user first, unless the tool is in `"allow"` (`"*"` allows all of them).
- **Resources** are reachable through one extra tool per server, `mcp__<server>__read_resource`.
- **Progress** appears live in the activity timeline, and the **Stop** button cancels a running call.
- **Transports:** a stdio server needs `command`/`args`; an HTTP server needs `url`. `${project}` is replaced by the project folder. A server that fails to start is skipped with a notice.

### A2A: agents as network services

```bash
python -m minicode --a2a-serve reviewer --port 9101 "D:\my-project"                 # read-only
python -m minicode --a2a-serve security --port 9102 "D:\my-project"                 # the Security Reviewer
python -m minicode --a2a-serve coder --port 9103 --allow-write "D:\my-project"      # edits approved by the caller
python -m minicode --a2a-card http://127.0.0.1:9102                                 # discovery: print its Agent Card
python -m minicode --a2a-agent security=http://127.0.0.1:9102 "D:\my-project"       # use it
```
The roles you can serve are `retriever`, `coder`, `debugger`, `reviewer`, `security` and `team`.

Or in `minicode.json`:
```json
"a2a_agents": {
  "reviewer": "http://127.0.0.1:9101",
  "security": {"url": "http://192.168.1.20:9102", "token": "..."}
}
```

**How the client uses them:**
- **A specialist role** (`retriever`, `coder`, `debugger`, `reviewer`) runs remotely instead of in-process. This applies both when the Orchestrator delegates and inside the code-enforced verify loop. If the remote agent can't be reached, MiniCode falls back to the local agent.
- **Any other agent** is discovered through its Agent Card and becomes an extra delegate tool (`ask_security`).
- **Agents whose card has a skill tagged `review`** (like the Security Reviewer) get **every diff automatically** in the verify loop, after MiniCode's own Reviewer. If one answers REQUEST_CHANGES, the cascade escalates.

**Streaming.** Served agents support `message/stream` (Server-Sent Events). The first event is the Task. Then come `status-update` events for every step the remote agent takes (tool calls, hand-offs, thoughts) and `artifact-update` events for the answer and diff, until a final status update. When the card says `streaming: true`, MiniCode uses it automatically, so **a remote agent's steps appear live in the local timeline** just like a local agent's. `tasks/resubscribe` lets a client reconnect to a running task.

**Approval over the network.**
1. A served agent started with `--allow-write` doesn't decide on its own. When it wants to edit a file or run a command, its task pauses in A2A's **`input-required`** state, with the diff attached as data.
2. The calling MiniCode shows the request to *its* user: the normal approval card in the web UI, or the prompt in the terminal.
3. MiniCode sends the answer back as a message on the same task, and the remote agent continues.
4. The Agent Card advertises this behaviour as an extension. `--auto-approve` turns it off.

**How the server works:**
- **Endpoints:** the Agent Card is at `/.well-known/agent-card.json`. It supports `message/send` (blocking or not), `message/stream`, `tasks/resubscribe`, `tasks/get` and `tasks/cancel`.
- **Task states:** `submitted → working → (input-required → working)* → completed | failed | canceled`. Approvals also work during a stream: the stream ends at `input-required`, and the answer continues the task on a new stream. The answer comes back as an artifact, plus a `diff` artifact if files changed.
- **Read-only by default.** It listens on `127.0.0.1` unless you pass `--host`. If `MINICODE_A2A_TOKEN` is set, it requires `Authorization: Bearer <token>`.
- **No loops:** a served agent never delegates onwards and starts no MCP servers.
- **Shared folder:** a remote Coder edits *its own* copy of the project. Read-only roles are the natural ones to run remotely.

## Architecture

```
User (CLI)
   │
Orchestrator ── plans, delegates, merges results  (tools: ask_retriever, ask_coder, ask_debugger, verify_changes)
   │
   ├─ Retriever  list_files, semantic_search, search_code, get_function, code_outline, read_file
   ├─ Coder      read_file, get_function, edit_file, write_file
   ├─ Debugger   run_command, read_file, edit_file
   └─ Reviewer   read_file, get_function (+ the session diff)
   │
Tool layer (minicode/tools.py) ── safety: project-folder jail, diff approval, command allowlist/blocklist, timeouts, undo
Code index (minicode/index.py) ── tree-sitter or Python ast; symbol lookup with exact → case-insensitive → fuzzy matching
LLM layer  (minicode/llm.py)   ── OpenAI-compatible adapter (Gemini, Groq, OpenRouter, Ollama) + Anthropic adapter + Mock
```

### Semantic code search (RAG over the codebase)

`semantic_search` (and `/search` in the chat) finds code by **what it does**, not what it is called. For example, `/search turn a title into a URL-friendly string` finds `slugify`.

* **Chunks:** one per function, method and class from the code index. For a class, the chunk is its header, docstring and method signatures.
* **Embeddings:** Gemini `gemini-embedding-2`, cut to 768 dimensions (Matryoshka) and normalised. They are cached in `<project>/.minicode/embeddings.json` by content hash, so only new or changed code is embedded again.
* **Hybrid ranking:** `0.75 × cosine similarity + 0.25 × BM25`. BM25 splits identifiers (`validateEmail` → `validate email`), so exact names still rank well while paraphrased questions are matched by meaning.
* **Offline fallback:** without an API key or quota it falls back to BM25 only. `"embedding": "off"` in `minicode.json` removes the tool completely.

Key design decisions:

* **One agent loop** (`AgentLoop`) is reused by every agent. Each specialist is the same loop with its own prompt (`minicode/prompts/*.md`) and tool subset. The Orchestrator is the same loop again, and its tools are the other agents.
* **The verify loop is controlled by code, not the LLM.** `verify_changes` runs the tests. If they fail, it gives the Debugger the traceback, up to `max_debug_rounds` times, and then the Reviewer checks the full session diff. This keeps weaker free models on track.
* **Edits fail loudly.** `edit_file` needs an exact, unique match. When the match is missing or ambiguous, it returns an error message to the model and never changes a file by guessing.
* **Tools never raise exceptions.** Every error goes back to the model as text so it can correct itself.
* **Context management.** Large outputs are truncated, old tool outputs are compacted, and specialists get a fresh context for each task. A `MINICODE.md` file in the project root is added to every agent's prompt as project conventions.
* **Model fallback.** When one model's free-tier quota runs out, MiniCode switches to the next model or key.

## Project layout

```
minicode/              the application
  llm.py                 model-agnostic LLM layer (Groq, Gemini, OpenRouter, Ollama, Claude, fallback, cascade)
  agent.py               agent loop, Orchestrator + specialists, verify/debug loop
  tools.py               tools + safety layer (folder access, diff approval, command policy, undo)
  index.py               code index (functions/classes by name)
  semantic.py            semantic search (embeddings + BM25)
  faultloc.py            fault localisation (test coverage + runtime values)
  sessions.py            saved sessions + recent projects for the web UI
  mcp.py                 MCP server (MiniCode's tools for other AI apps) + MCP client (external tools)
  a2a.py                 A2A server (agents as network services, Agent Card) + A2A client (remote delegation)
  cli.py, web.py         terminal chat and web server
  prompts/               agent instructions (incl. scope.md guardrail)
  web_static/            web UI (index.html) + app icon
tests/                 offline unit tests with scripted models (python -m unittest discover -s tests -t .)
eval/
  sample_project/        multi-file demo project with a planted login bug (also used by "Try the demo")
  bugs/                  20 buggy programs + tests (generated by make_bugs.py)
  run_eval.py            retrieval / semantic / fault-localisation / scope / bug-fix benchmarks + report
  results/               JSONL logs, JSON summaries and REPORT.md
docs/                  presentation, updated proposal, study guide + evaluation Q&A (open docs/index.html)
Start MiniCode.bat     one-click launcher (Windows)
minicode.json          default settings (model, steps, review, ...)
docs/MiniCode_Project_Proposal_Updated.pdf   project proposal (PDF)
```
Generated at runtime and safe to delete: `__pycache__/`, `.minicode/` (search caches), `demo_project/` (demo copy). Saved sessions live outside the project in `~/.minicode/`.

## Evaluation

```bash
python eval/run_eval.py retrieval                       # retrieval accuracy (no LLM)
python eval/run_eval.py semantic                        # semantic search: BM25 vs embedding vs hybrid
python eval/run_eval.py bugs --mode multi               # multi-agent
python eval/run_eval.py bugs --mode single              # single-agent baseline (ablation)
python eval/run_eval.py bugs --model groq --name groq   # compare another model
python eval/run_eval.py report                          # writes eval/results/REPORT.md
```

Metrics: bug-fix success rate, retrieval top-1/top-3 accuracy, edit success on the first try, average LLM calls, tool calls and debug rounds, tokens, and time per task. Runs can be resumed, because cases that are already finished are skipped.

## Limitations and future work

**Target size: small to medium codebases** (up to a few hundred files). On those, a name lookup takes under 1 ms, keyword search about 10 ms, and a semantic search about 0.8 s (3 ms when cached). Very large repositories are out of scope for v1. In a test on 13k files and 314k functions, the index took about 3.5 min to build and keyword search took about 26 s, because the index is rebuilt in memory each session. A persistent, incremental index would fix this (future work).


Python only in v1, no Docker sandbox (commands are restricted by an allowlist, timeouts and approval instead), no git auto-branching (in-session `/undo` and `/diff` are used instead), and free-tier rate limits make large evaluations slow.
