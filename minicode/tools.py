"""Tool layer + safety layer.

Every tool returns a string and never raises: errors go back to the model as text
("old_string not found", "matched 3 times", ...) so it can correct itself.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable

from .index import SKIP_DIRS, CodeIndex

MAX_OUTPUT = 12_000  # chars returned to the model per tool call
SAFE_COMMANDS = {"python", "python3", "py", "pytest", "pip", "git", "ls", "dir", "cat", "type", "echo",
                 "node", "npm", "ruff", "flake8", "mypy", "black"}
BLOCKED = [r"\brm\s+-rf\s+[/~]", r"\bformat\s+[a-z]:", r"\bdel\s+/s", r"\bshutdown\b", r"\bmkfs\b",
           r"git\s+push", r"\bcurl\b.*\|\s*(sh|bash)", r"Remove-Item.*-Recurse.*[A-Z]:\\\s*$", r":\(\)\s*\{"]


def truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n\n... [{len(text) - limit} chars truncated] ...\n\n{text[-half:]}"


def invalidate_bytecode(full: str):
    """Delete cached .pyc files for an edited module. Python validates them by mtime+size, so a same-size
    edit within the same second would otherwise keep running the OLD code."""
    if not full.endswith(".py"):
        return
    cache = os.path.join(os.path.dirname(full), "__pycache__")
    stem = os.path.basename(full)[:-3] + "."
    try:
        for f in os.listdir(cache):
            if f.startswith(stem) and f.endswith(".pyc"):
                os.remove(os.path.join(cache, f))
    except OSError:
        pass


def make_diff(path: str, old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        f"a/{path}", f"b/{path}", n=3))


# never accessible, even with approval: credential stores and OS folders
SENSITIVE_HOME_DIRS = [".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker", os.path.join(".config", "gcloud")]
SENSITIVE_FILES = {"id_rsa", "id_ed25519", "id_ecdsa", ".netrc", ".git-credentials", ".pgpass"}
if os.name == "nt":
    SYSTEM_DIRS = [os.environ.get("SystemRoot", r"C:\Windows"), r"C:\Program Files", r"C:\Program Files (x86)",
                   r"C:\ProgramData"]
else:
    SYSTEM_DIRS = ["/etc", "/bin", "/sbin", "/usr", "/boot", "/sys", "/proc", "/dev", "/var", "/lib", "/root"]


def _inside(path: str, folder: str) -> bool:
    try:
        p, f = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(folder))
        return os.path.commonpath([p, f]) == f
    except ValueError:  # different drives on Windows
        return False


class Approver:
    """Decides whether file changes, commands and outside-folder access may happen. Subclass for UIs.
    Headless default: edits/commands allowed, access outside the allowed folders denied."""

    def approve_edit(self, path: str, diff: str) -> bool:
        return True

    def approve_command(self, cmd: str) -> bool:
        return True

    def approve_access(self, folder: str) -> bool:
        return False


@dataclass
class Change:
    path: str
    before: str | None  # None => file did not exist
    after: str


@dataclass
class Workspace:
    root: str
    approver: Approver = field(default_factory=Approver)
    command_timeout: int = 60
    changes: list[Change] = field(default_factory=list)
    on_event: Callable[[str, str], None] | None = None  # (kind, text) for UI
    embedding: str = "auto"  # auto | gemini | none
    extra_dirs: list[str] = field(default_factory=list)  # more folders allowed up front (--add-dir)

    def __post_init__(self):
        self.root = os.path.abspath(self.root)
        wanted, self.extra_dirs = list(self.extra_dirs), []
        self.granted: list[str] = []  # folders the user allowed during this session
        for d in wanted:
            self.add_dir(d)
        self.index = CodeIndex(self.root)
        self._extra_indexes: dict[str, CodeIndex] = {}
        self._semantic = None

    @property
    def semantic(self):
        if self._semantic is None:
            from .semantic import SemanticSearch
            self._semantic = SemanticSearch(self.index, self.embedding)
        return self._semantic

    # ---- safety: project folder + allowed folders; anything else needs the user's OK ----
    @property
    def allowed_dirs(self) -> list[str]:
        return [self.root, *self.extra_dirs, *self.granted]

    @staticmethod
    def blocked_reason(full: str) -> str | None:
        home = os.path.expanduser("~")
        if any(_inside(full, os.path.join(home, d)) for d in SENSITIVE_HOME_DIRS) or \
                os.path.basename(full).lower() in SENSITIVE_FILES:
            return "credentials"
        if any(d and _inside(full, d) for d in SYSTEM_DIRS):
            return "system folder"
        return None

    def add_dir(self, folder: str) -> str:
        full = os.path.abspath(os.path.expanduser(folder))
        if not os.path.isdir(full):
            raise FileNotFoundError(f"Not a folder: {full}")
        reason = self.blocked_reason(full)
        if reason:
            raise PermissionError(f"{full} is a protected location ({reason}) and can't be added.")
        if not any(_inside(full, d) for d in self.allowed_dirs):
            self.extra_dirs.append(full)
        return full

    def resolve(self, path: str, ask: bool = True) -> str:
        """Absolute path for `path` (relative paths are relative to the project folder).
        Outside the allowed folders the user is asked once per folder; protected locations are refused."""
        p = os.path.expanduser(str(path))
        full = os.path.abspath(p if os.path.isabs(p) else os.path.join(self.root, p))
        if any(_inside(full, d) for d in self.allowed_dirs):
            return full
        reason = self.blocked_reason(full)
        if reason:
            raise PermissionError(f"Access to {full} is blocked ({reason}).")
        folder = full if os.path.isdir(full) else os.path.dirname(full)
        if ask and self.approver.approve_access(folder):
            self.granted.append(folder)
            self.emit("access", folder)
            return full
        raise PermissionError(f"Access outside the project folder was not allowed: {full}. The user can allow "
                              "it with /add-dir, or approve it when asked.")

    def rel(self, full: str) -> str:
        if _inside(full, self.root):
            return os.path.relpath(full, self.root).replace("\\", "/")
        return os.path.abspath(full).replace("\\", "/")

    def indexes(self) -> list[tuple[str, CodeIndex]]:
        """Code index for the project folder plus every folder added with add_dir."""
        for d in self.extra_dirs:
            if d not in self._extra_indexes:
                self._extra_indexes[d] = CodeIndex(d)
        return [(self.root, self.index)] + [(d, self._extra_indexes[d]) for d in self.extra_dirs]

    def emit(self, kind: str, text: str):
        if self.on_event:
            self.on_event(kind, text)

    def undo(self) -> str:
        if not self.changes:
            return "Nothing to undo."
        c = self.changes.pop()
        full = self.resolve(c.path)
        invalidate_bytecode(full)
        if c.before is None:
            os.remove(full)
            return f"Undid creation of {c.path}"
        with open(full, "w", encoding="utf-8", newline="") as fh:
            fh.write(c.before)
        return f"Restored {c.path}"

    def session_diff(self) -> str:
        first: dict[str, str | None] = {}
        for c in self.changes:
            first.setdefault(c.path, c.before)
        parts = []
        for p, before in first.items():
            try:
                with open(self.resolve(p), encoding="utf-8") as fh:
                    now = fh.read()
            except FileNotFoundError:
                now = ""
            parts.append(make_diff(p, before or "", now))
        return "\n".join(parts) or "(no changes this session)"


# ------------------------------------------------------------------ tools
@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., str]

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


S = {"type": "string"}
I = {"type": "integer"}


def build_tools(ws: Workspace) -> dict[str, Tool]:
    def list_files(path: str = ".", pattern: str = "*", max_entries: int = 300) -> str:
        base = ws.resolve(path)
        if not os.path.isdir(base):
            return f"Error: {path} is not a directory"
        out = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            for f in sorted(filenames):
                if fnmatch.fnmatch(f, pattern):
                    out.append(ws.rel(os.path.join(dirpath, f)))
                    if len(out) >= max_entries:
                        return "\n".join(out) + f"\n... (stopped at {max_entries} entries)"
        return "\n".join(out) or "(no files)"

    def read_file(path: str, start_line: int = 1, end_line: int = 0) -> str:
        full = ws.resolve(path)
        if not os.path.isfile(full):
            return f"Error: file not found: {path}"
        with open(full, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
        end = end_line if end_line and end_line > 0 else len(lines)
        start = max(1, start_line)
        body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1))
        return truncate(f"{path} (lines {start}-{min(end, len(lines))} of {len(lines)})\n{body}")

    def search_code(pattern: str, path: str = ".", file_glob: str = "*", max_results: int = 60) -> str:
        base = ws.resolve(path)
        rg = shutil.which("rg")
        if rg:
            try:
                r = subprocess.run([rg, "-n", "--no-heading", "-g", file_glob, "-m", "20", pattern, base],
                                   capture_output=True, text=True, timeout=30)
                lines = [l.replace(ws.root + os.sep, "").replace("\\", "/") for l in r.stdout.splitlines()]
                return "\n".join(lines[:max_results]) or "No matches."
            except Exception:
                pass
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        hits = []
        files = [base] if os.path.isfile(base) else (
            os.path.join(dp, f) for dp, dns, fs in os.walk(base)
            if not any(part in SKIP_DIRS for part in dp.split(os.sep)) for f in fs)
        for full in files:
            if not fnmatch.fnmatch(os.path.basename(full), file_glob):
                continue
            try:
                with open(full, encoding="utf-8") as fh:
                    for no, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append(f"{ws.rel(full)}:{no}: {line.rstrip()[:200]}")
                            if len(hits) >= max_results:
                                return "\n".join(hits) + "\n... (more results truncated)"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) or "No matches."

    def get_function(name: str, kind: str = "") -> str:
        found = []
        for root, idx in ws.indexes():
            for s in idx.find(name, kind or None):
                path = s.path if root == ws.root else os.path.join(root, s.path).replace("\\", "/")
                found.append((f"{s.kind} {s.qualname}  ({path}:{s.start}-{s.end})", idx, s))
        if not found:
            return f"No function/class named '{name}' found. Try search_code."
        out = [f"### {label}\n{idx.source(s)}" for label, idx, s in found[:5]]
        more = f"\n\n({len(found) - 5} more matches not shown)" if len(found) > 5 else ""
        return truncate("\n\n".join(out) + more)

    def semantic_search(query: str, top_k: int = 5) -> str:
        return truncate(ws.semantic.format(query, max(1, min(int(top_k), 10))))

    def locate_fault() -> str:
        from .faultloc import format_report, localize
        return truncate(format_report(localize(ws.root)))

    def code_outline(path: str = "") -> str:
        return truncate(ws.index.outline(path or None) or "(no Python symbols found)")

    def _apply(path: str, before: str | None, after: str) -> str:
        diff = make_diff(path, before or "", after)
        ws.emit("diff", diff)
        if not ws.approver.approve_edit(path, diff):
            return "User REJECTED this change. Ask what they want instead or try a different approach."
        full = ws.resolve(path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as fh:
            fh.write(after)
        invalidate_bytecode(full)
        ws.changes.append(Change(path, before, after))
        return f"Applied change to {path}.\n{truncate(diff, 4000)}"

    def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        full = ws.resolve(path)
        if not os.path.isfile(full):
            return f"Error: file not found: {path}. Use write_file to create new files."
        with open(full, encoding="utf-8", newline="") as fh:
            text = fh.read()
        # tolerate CRLF files when the model sends LF text
        if old_string not in text and "\r\n" in text:
            old_string, new_string = old_string.replace("\n", "\r\n"), new_string.replace("\n", "\r\n")
        count = text.count(old_string)
        if not old_string:
            return "Error: old_string is empty."
        if count == 0:
            return ("Error: old_string was not found in the file. Read the file again and copy the exact text "
                    "(including indentation, without the line-number prefixes).")
        if count > 1 and not replace_all:
            return f"Error: old_string matches {count} places. Include more surrounding lines to make it unique."
        return _apply(path, text, text.replace(old_string, new_string) if replace_all
                      else text.replace(old_string, new_string, 1))

    def write_file(path: str, content: str) -> str:
        full = ws.resolve(path)
        before = None
        if os.path.isfile(full):
            with open(full, encoding="utf-8", newline="") as fh:
                before = fh.read()
        return _apply(path, before, content)

    def run_command(command: str, timeout: int = 0, cwd: str = "") -> str:
        workdir = ws.resolve(cwd) if cwd else ws.root
        if not os.path.isdir(workdir):
            return f"Error: cwd is not a folder: {cwd}"
        for pat in BLOCKED:
            if re.search(pat, command, re.IGNORECASE):
                return "Error: this command is blocked by the safety policy."
        try:
            first = shlex.split(command, posix=os.name != "nt")[0].lower()
        except (ValueError, IndexError):
            first = ""
        first = os.path.basename(first).removesuffix(".exe")
        if first not in SAFE_COMMANDS or any(t in command for t in ("&&", "||", ";", "|", ">")):
            ws.emit("command", command)
            if not ws.approver.approve_command(command):
                return "User REJECTED running this command."
        parts = command.strip().split(None, 1)
        rest = parts[1] if len(parts) > 1 else ""
        if first in ("python", "python3", "py"):  # always use the interpreter MiniCode runs on
            command = f'"{sys.executable}" {rest}'
        elif first == "pytest":
            command = f'"{sys.executable}" -m pytest {rest}'
        try:
            r = subprocess.run(command, shell=True, cwd=workdir, capture_output=True, text=True,
                               timeout=timeout or ws.command_timeout, errors="replace",
                               env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired:
            return f"Error: command timed out after {timeout or ws.command_timeout}s"
        out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr.strip() else "")
        return truncate(f"exit code: {r.returncode}\n{out.strip()}")

    tools = [
        Tool("list_files", "List files recursively. Paths are relative to the project folder; absolute paths to "
                           "other folders also work (the user may be asked for permission).",
             _obj({"path": S, "pattern": {**S, "description": "glob such as *.py"}}, []), list_files),
        Tool("read_file", "Read a file with line numbers (project-relative or absolute path). "
                          "Use start_line/end_line for big files.",
             _obj({"path": S, "start_line": I, "end_line": I}, ["path"]), read_file),
        Tool("search_code", "Regex search across project files. Returns file:line: text.",
             _obj({"pattern": S, "path": S, "file_glob": S}, ["pattern"]), search_code),
        Tool("get_function", "Fetch the full source of a function, method or class by name "
                             "(e.g. 'login' or 'AuthService.login') using the code index.",
             _obj({"name": S, "kind": {**S, "enum": ["", "function", "class", "method"]}}, ["name"]), get_function),
        Tool("semantic_search", "Find code by MEANING when you don't know the name, e.g. 'where are passwords hashed', 'code that applies discounts'. Returns the best-matching functions/classes with source.",
             _obj({"query": S, "top_k": I}, ["query"]), semantic_search),
        Tool("locate_fault", "Run the project's unit tests with line coverage and rank the most suspicious "
                             "lines/functions (spectrum-based fault localisation). Also shows each failing test's "
                             "error and the actual variable values where it failed. Use it first when tests fail.",
             _obj({}, []), locate_fault),
        Tool("code_outline", "List all functions/classes (with line numbers) in a file or the whole project.",
             _obj({"path": S}, []), code_outline),
        Tool("edit_file", "Replace an exact, unique snippet of text in a file. old_string must match the file "
                          "exactly (no line-number prefixes). Fails loudly if missing or ambiguous.",
             _obj({"path": S, "old_string": S, "new_string": S, "replace_all": {"type": "boolean"}},
                  ["path", "old_string", "new_string"]), edit_file),
        Tool("write_file", "Create a new file or fully overwrite a file with the given content.",
             _obj({"path": S, "content": S}, ["path", "content"]), write_file),
        Tool("run_command", "Run a shell command (e.g. 'pytest -q', 'python main.py'). Runs in the project "
                            "folder unless cwd (another folder) is given. Returns exit code and output.",
             _obj({"command": S, "timeout": I, "cwd": S}, ["command"]), run_command),
    ]
    return {t.name: t for t in tools}


def call_tool(tools: dict[str, Tool], name: str, args: dict) -> str:
    tool = tools.get(name)
    if tool is None:
        return f"Error: unknown tool '{name}'. Available: {', '.join(tools)}"
    if "_invalid_json" in args:
        return "Error: your tool arguments were not valid JSON. Try again."
    try:
        return tool.fn(**args)
    except TypeError as e:
        return f"Error: bad arguments for {name}: {e}"
    except PermissionError as e:
        return f"Error: {e}"
    except Exception as e:  # tools never crash the agent
        return f"Error in {name}: {type(e).__name__}: {e}"
