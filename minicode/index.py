"""Code index: finds functions / classes / methods by name.

Uses tree-sitter when `tree_sitter` + `tree_sitter_python` are installed, otherwise
falls back to Python's built-in `ast` module (same output either way).
"""
from __future__ import annotations

import ast
import difflib
import os
from dataclasses import dataclass

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "env", "node_modules", ".mypy_cache", ".pytest_cache",
             "build", "dist", ".minicode", ".idea", ".vscode"}

try:  # optional backend
    import tree_sitter_python as _tspy
    from tree_sitter import Language as _Lang, Parser as _Parser
    _TS_LANG = _Lang(_tspy.language())
    BACKEND = "tree-sitter"
except Exception:  # pragma: no cover - depends on environment
    _TS_LANG = None
    BACKEND = "ast"


@dataclass
class Symbol:
    name: str        # short name, e.g. "login"
    qualname: str    # e.g. "AuthService.login"
    kind: str        # function | class | method
    path: str        # relative path
    start: int       # 1-based line
    end: int

    def label(self) -> str:
        return f"{self.kind} {self.qualname}  ({self.path}:{self.start}-{self.end})"


def iter_py_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for f in filenames:
            if f.endswith(".py"):
                yield os.path.join(dirpath, f)


def _symbols_ast(src: str, rel: str) -> list[Symbol]:
    out: list[Symbol] = []

    def visit(node, prefix: str, in_class: bool):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                is_cls = isinstance(child, ast.ClassDef)
                kind = "class" if is_cls else ("method" if in_class else "function")
                q = f"{prefix}{child.name}"
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                out.append(Symbol(child.name, q, kind, rel, start, child.end_lineno or child.lineno))
                visit(child, q + ".", is_cls)

    visit(ast.parse(src), "", False)
    return out


def _symbols_ts(src: str, rel: str) -> list[Symbol]:
    parser = _Parser(_TS_LANG)
    tree = parser.parse(src.encode())
    out: list[Symbol] = []

    def visit(node, prefix: str, in_class: bool):
        for child in node.children:
            target, start_node = child, child
            if child.type == "decorated_definition":
                target = child.child_by_field_name("definition") or child
            if target.type in ("function_definition", "class_definition"):
                name = target.child_by_field_name("name").text.decode()
                is_cls = target.type == "class_definition"
                kind = "class" if is_cls else ("method" if in_class else "function")
                q = f"{prefix}{name}"
                out.append(Symbol(name, q, kind, rel, start_node.start_point[0] + 1, start_node.end_point[0] + 1))
                body = target.child_by_field_name("body")
                if body is not None:
                    visit(body, q + ".", is_cls)
            elif child.type in ("block", "module", "if_statement"):
                visit(child, prefix, in_class)

    visit(tree.root_node, "", False)
    return out


class CodeIndex:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.symbols: list[Symbol] = []
        self._mtimes: dict[str, float] = {}
        self.refresh()

    def refresh(self):
        """(Re)index changed files only."""
        seen = set()
        for full in iter_py_files(self.root):
            rel = os.path.relpath(full, self.root).replace("\\", "/")
            seen.add(rel)
            mt = os.path.getmtime(full)
            if self._mtimes.get(rel) == mt:
                continue
            self._mtimes[rel] = mt
            self.symbols = [s for s in self.symbols if s.path != rel]
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    src = fh.read()
                self.symbols += _symbols_ts(src, rel) if _TS_LANG else _symbols_ast(src, rel)
            except (SyntaxError, ValueError):
                pass  # unparsable file: still searchable with search_code
        for rel in set(self._mtimes) - seen:
            del self._mtimes[rel]
            self.symbols = [s for s in self.symbols if s.path != rel]

    def find(self, name: str, kind: str | None = None) -> list[Symbol]:
        """Exact qualname > exact short name > case-insensitive > substring > fuzzy."""
        self.refresh()
        pool = [s for s in self.symbols if not kind or s.kind == kind]
        n = name.strip().removesuffix("()")
        for pred in (lambda s: s.qualname == n,
                     lambda s: s.name == n,
                     lambda s: s.qualname.lower() == n.lower() or s.name.lower() == n.lower(),
                     lambda s: n.lower() in s.qualname.lower()):
            hits = [s for s in pool if pred(s)]
            if hits:
                return hits
        names = {s.name for s in pool}
        close = difflib.get_close_matches(n, names, n=5, cutoff=0.6)
        return [s for s in pool if s.name in close]

    def source(self, sym: Symbol) -> str:
        with open(os.path.join(self.root, sym.path), encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
        return "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(sym.start, min(sym.end, len(lines)) + 1))

    def outline(self, path: str | None = None) -> str:
        self.refresh()
        syms = [s for s in self.symbols if path is None or s.path == path]
        return "\n".join(f"{s.path}:{s.start}  {'  ' * s.qualname.count('.')}{s.kind} {s.name}" for s in syms)
