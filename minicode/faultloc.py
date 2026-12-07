"""Spectrum-based fault localisation (SBFL) + execution values, for the Debugger.

How it works
  1. Every unittest test of the project runs separately in a subprocess, with a line tracer
     (sys.settrace) recording which lines of the project's (non-test) code each test executes.
  2. Each line gets an Ochiai suspiciousness score:
         score(line) = failed(line) / sqrt(total_failed * (failed(line) + passed(line)))
     Lines executed by many failing and few passing tests rank highest.
  3. For each failing test we also capture the error, the project frames of the traceback and
     the local variable values at the deepest project frame ("what the values actually were").
  4. Lines are grouped into their enclosing functions (via the code index).

The tracer also enforces a per-test time budget, so a test stuck in an infinite loop is reported
as an error instead of hanging. Standard library only.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from collections import defaultdict

from .index import CodeIndex

MARKER = "@@MINICODE_FAULTLOC@@"

RUNNER = r'''
import json, os, sys, time, unittest, linecache
ROOT = os.path.abspath(sys.argv[1]); BUDGET = float(sys.argv[2]); MARKER = sys.argv[3]
sys.path.insert(0, ROOT); os.chdir(ROOT)
ROOTN = os.path.normcase(ROOT) + os.sep
SKIP = (os.sep + ".", os.sep + "venv", os.sep + "site-packages", os.sep + "__pycache__")

_cache = {}
def in_project(fn):
    r = _cache.get(fn)
    if r is None:
        if fn.startswith("<") or not os.path.isabs(fn):  # <frozen abc>, <string>, generated code
            r = _cache[fn] = False
            return r
        f = os.path.normcase(os.path.abspath(fn))
        r = _cache[fn] = f.startswith(ROOTN) and not any(s in f[len(ROOTN) - 1:] for s in SKIP)
    return r

def is_test_file(fn):
    rel = os.path.relpath(fn, ROOT).replace(os.sep, "/")
    base = rel.rsplit("/", 1)[-1]
    return base.startswith("test") or "/tests/" in "/" + rel or rel.startswith("tests/")

class TestTimeout(BaseException):
    pass

cov = set(); deadline = [0.0]; timeout_snapshot = {}
def tracer(frame, event, arg):
    fn = frame.f_code.co_filename
    if not in_project(fn):
        return None
    if event in ("line", "call"):
        cov.add((fn, frame.f_lineno))
    if time.perf_counter() > deadline[0]:
        # locals of a frame are not kept when the trace function raises, so snapshot them first
        timeout_snapshot.clear(); timeout_snapshot[id(frame)] = dict(frame.f_locals)
        raise TestTimeout("test exceeded %ss (infinite loop?)" % BUDGET)
    return tracer

def short(v):
    try:
        s = repr(v)
    except Exception as e:
        s = "<unrepresentable %s>" % type(e).__name__
    return s if len(s) <= 120 else s[:117] + "..."

class Result(unittest.TestResult):
    def __init__(self):
        super().__init__(); self.info = None
    def _grab(self, test, err, kind):
        etype, value, tb = err
        frames = []
        t = tb
        while t is not None:
            f = t.tb_frame
            if in_project(f.f_code.co_filename):
                frames.append((f, t.tb_lineno))
            t = t.tb_next
        code_frames = [x for x in frames if not is_test_file(x[0].f_code.co_filename)]
        pick = code_frames[-1] if code_frames else (frames[-1] if frames else None)
        local_vals = {}
        if pick:
            loc = pick[0].f_locals or timeout_snapshot.get(id(pick[0]), {})
            for k, v in list(loc.items())[:15]:
                if k.startswith("__") or k == "self" and is_test_file(pick[0].f_code.co_filename):
                    continue
                local_vals[k] = short(v)
        msg = str(value)
        if "Failed to import test module" in msg:  # the useful part (file, line, SyntaxError...) is at the end
            tail = [l for l in msg.strip().splitlines() if l.strip()][-6:]
            msg = "Failed to import: " + " | ".join(l.strip() for l in tail)
        self.info = {"kind": kind, "error": getattr(etype, "__name__", str(etype)),
                     "message": msg[:500],
                     "frames": [{"file": os.path.relpath(f.f_code.co_filename, ROOT).replace(os.sep, "/"),
                                 "line": ln, "function": f.f_code.co_name,
                                 "code": linecache.getline(f.f_code.co_filename, ln).strip()[:160],
                                 "test": is_test_file(f.f_code.co_filename)} for f, ln in frames[-6:]],
                     "locals_at": ({"file": os.path.relpath(pick[0].f_code.co_filename, ROOT).replace(os.sep, "/"),
                                    "line": pick[1], "function": pick[0].f_code.co_name} if pick else None),
                     "locals": local_vals}
    def addError(self, test, err):
        super().addError(test, err); self._grab(test, err, "error")
    def addFailure(self, test, err):
        super().addFailure(test, err); self._grab(test, err, "failure")

def flatten(s):
    for t in s:
        if isinstance(t, unittest.TestSuite):
            yield from flatten(t)
        else:
            yield t

suite = unittest.defaultTestLoader.discover(ROOT, pattern="test*.py", top_level_dir=ROOT)
out = []
for test in flatten(suite):
    cov.clear(); res = Result()
    deadline[0] = time.perf_counter() + BUDGET
    sys.settrace(tracer)
    try:
        test.run(res)
    except BaseException as e:  # never let one test kill the run
        res.info = {"kind": "error", "error": type(e).__name__, "message": str(e)[:400], "frames": [],
                    "locals_at": None, "locals": {}}
        res.errors.append((test, ""))
    finally:
        sys.settrace(None)
    status = "pass" if res.wasSuccessful() and not res.skipped else ("skip" if res.skipped else "fail")
    lines = sorted({(os.path.relpath(f, ROOT).replace(os.sep, "/"), ln) for f, ln in cov if not is_test_file(f)})
    out.append({"id": test.id(), "status": status, "info": res.info, "lines": lines})
sys.stdout.write("\n" + MARKER + json.dumps(out) + "\n")
'''


def _run_tests_with_coverage(root: str, budget: float, timeout: int) -> tuple[list[dict] | None, str]:
    fd, script = tempfile.mkstemp(suffix="_mc_faultloc.py")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(RUNNER)
    try:
        r = subprocess.run([sys.executable, "-I", "-B", script, root, str(budget), MARKER], cwd=root,
                           capture_output=True, text=True, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired:
        return None, f"test run with coverage timed out after {timeout}s"
    finally:
        try:
            os.remove(script)
        except OSError:
            pass
    for line in reversed(r.stdout.splitlines()):
        if line.startswith(MARKER):
            return json.loads(line[len(MARKER):]), ""
    return None, (r.stderr or r.stdout)[-1500:]


def localize(root: str, budget: float = 5.0, timeout: int = 120, top: int = 8) -> dict:
    """Run the tests with coverage and rank suspicious lines/functions. Returns a JSON-able dict."""
    root = os.path.abspath(root)
    tests, err = _run_tests_with_coverage(root, budget, timeout)
    if tests is None:
        return {"status": "unavailable", "reason": err}
    failed = [t for t in tests if t["status"] == "fail"]
    passed = [t for t in tests if t["status"] == "pass"]
    report = {"status": "ok" if failed else "all_pass", "n_tests": len(tests), "n_failed": len(failed),
              "n_passed": len(passed), "failures": [{"test": t["id"], **(t["info"] or {})} for t in failed]}
    if not failed:
        return report
    ef, ep = defaultdict(int), defaultdict(int)
    for t in failed:
        for f, ln in t["lines"]:
            ef[(f, ln)] += 1
    for t in passed:
        for f, ln in t["lines"]:
            ep[(f, ln)] += 1
    F = len(failed)
    scored = []
    for key, nf in ef.items():
        np_ = ep.get(key, 0)
        scored.append((nf / math.sqrt(F * (nf + np_)), nf, np_, key))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2], x[3]))

    index = CodeIndex(root)
    by_file = defaultdict(list)
    for s in index.symbols:
        if s.kind in ("function", "method"):
            by_file[s.path].append(s)

    def enclosing(path, line):
        cands = [s for s in by_file.get(path, []) if s.start <= line <= s.end]
        return min(cands, key=lambda s: s.end - s.start).qualname if cands else "<module>"

    src_cache: dict[str, list[str]] = {}

    def code_at(path, line):
        if path not in src_cache:
            try:
                with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
                    src_cache[path] = fh.read().splitlines()
            except OSError:
                src_cache[path] = []
        lines = src_cache[path]
        return lines[line - 1].strip() if 0 < line <= len(lines) else ""

    lines_out = []
    funcs: dict[tuple[str, str], dict] = {}
    for score, nf, np_, (path, line) in scored:
        fn = enclosing(path, line)
        code = code_at(path, line)
        if fn != "<module>" and code.startswith(("def ", "async def ", "class ", "@")):
            continue  # signature lines run on import / call; they carry no information
        entry = {"file": path, "line": line, "function": fn, "score": round(score, 3), "failed": nf,
                 "passed": np_, "code": code}
        lines_out.append(entry)
        k = (path, fn)
        if k not in funcs or score > funcs[k]["score"]:
            funcs[k] = {"file": path, "function": fn, "score": round(score, 3)}
    report["lines"] = lines_out[:top]
    ranked = sorted(funcs.values(), key=lambda x: -x["score"])
    # worst-case (pessimistic) rank: ties count against us, as is standard in SBFL evaluation
    for f in ranked:
        f["rank"] = sum(1 for g in ranked if g["score"] >= f["score"])
    report["functions"] = ranked[:top]
    return report


def format_report(rep: dict) -> str:
    """Compact text for the LLM."""
    if rep["status"] == "unavailable":
        return f"Fault localisation unavailable: {rep.get('reason', '')[:600]}"
    if rep["status"] == "all_pass":
        return f"All {rep['n_tests']} tests pass - nothing to localise."
    out = [f"Fault localisation (spectrum-based, Ochiai): {rep['n_failed']} of {rep['n_tests']} tests fail."]
    out.append("\nFailing tests:")
    for f in rep["failures"][:5]:
        out.append(f"- {f['test']}: {f.get('error', '')}: {f.get('message', '')[:300]}")
        code_frames = [fr for fr in f.get("frames", []) if not fr.get("test")]
        for fr in code_frames[-3:]:
            out.append(f"    at {fr['file']}:{fr['line']} in {fr['function']}: {fr['code']}")
        if f.get("locals"):
            at = f.get("locals_at") or {}
            vals = ", ".join(f"{k}={v}" for k, v in f["locals"].items())
            out.append(f"    values in {at.get('function', '?')} (line {at.get('line', '?')}): {vals}")
    if rep.get("functions"):
        out.append("\nMost suspicious functions (1.0 = executed by every failing test and no passing test):")
        for f in rep["functions"][:5]:
            tie = " (tied)" if sum(1 for g in rep["functions"] if g["score"] == f["score"]) > 1 else ""
            out.append(f"- {f['function']} in {f['file']}  score {f['score']}{tie}")
    if rep.get("lines"):
        out.append("\nMost suspicious lines:")
        for l in rep["lines"][:8]:
            out.append(f"- {l['file']}:{l['line']} ({l['function']}) score {l['score']} "
                       f"[failing {l['failed']}, passing {l['passed']}]: {l['code']}")
    out.append("\nThese are statistical hints from test coverage - confirm by reading the code before editing.")
    return "\n".join(out)
