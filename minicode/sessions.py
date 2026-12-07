"""Saved sessions + recent projects for the web UI.

Stored in the user's MiniCode folder (~/.minicode, or $MINICODE_HOME), never inside a project:
    ~/.minicode/sessions/<id>.json   one conversation: project, turns, full event transcript
    ~/.minicode/recent.json          recently opened project folders
Writes are atomic (temp file + rename), so a crash never leaves a half-written session.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime


def data_dir() -> str:
    return os.environ.get("MINICODE_HOME") or os.path.join(os.path.expanduser("~"), ".minicode")


def _write_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def sanitize_events(events: list[dict]) -> list[dict]:
    """Make a saved transcript safe to replay: approvals that were never answered can't be answered
    any more (the agent that asked is gone), and the session is not 'working'."""
    skip = {"changed", "dirs", "project", "cleared", "session"}
    out = [e for e in events if e.get("type") not in skip]
    resolved = {e.get("id") for e in out if e.get("type") == "approval_resolved"}
    for e in list(out):
        if e.get("type") == "approval" and e.get("id") not in resolved:
            out.append({"type": "approval_resolved", "id": e.get("id"), "decision": "expired"})
    if any(e.get("type") == "status" for e in out):
        out.append({"type": "status", "busy": False})
    return out


class SessionStore:
    MAX_RECENT = 12

    def __init__(self, base: str | None = None):
        self.base = base or data_dir()
        self.dir = os.path.join(self.base, "sessions")
        os.makedirs(self.dir, exist_ok=True)
        self.recent_path = os.path.join(self.base, "recent.json")

    # ---- sessions ----
    @staticmethod
    def new_id() -> str:
        return datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)

    def _path(self, sid: str) -> str:
        if not re.fullmatch(r"[\w-]{6,64}", sid or ""):
            raise ValueError("invalid session id")
        return os.path.join(self.dir, sid + ".json")

    def save(self, session: dict) -> None:
        _write_json(self._path(session["id"]), session)

    def load(self, sid: str) -> dict:
        with open(self._path(sid), encoding="utf-8") as fh:
            return json.load(fh)

    def delete(self, sid: str) -> bool:
        try:
            os.remove(self._path(sid))
            return True
        except FileNotFoundError:
            return False

    def list(self, limit: int = 200) -> list[dict]:
        files = [os.path.join(self.dir, f) for f in os.listdir(self.dir) if f.endswith(".json")]
        files.sort(key=os.path.getmtime, reverse=True)
        out = []
        for f in files[:limit]:
            try:
                with open(f, encoding="utf-8") as fh:
                    s = json.load(fh)
            except (OSError, ValueError):
                continue
            out.append({"id": s["id"], "title": s.get("title") or "Untitled session", "root": s.get("root", ""),
                        "name": os.path.basename(s.get("root", "")) or "?", "updated": s.get("updated", 0),
                        "turns": len(s.get("turns", [])), "exists": os.path.isdir(s.get("root", ""))})
        return out

    # ---- recent projects ----
    def recent(self) -> list[dict]:
        try:
            with open(self.recent_path, encoding="utf-8") as fh:
                items = json.load(fh)
        except (OSError, ValueError):
            items = []
        return [i for i in items if os.path.isdir(i.get("path", ""))]

    def add_recent(self, root: str) -> None:
        items = [i for i in self.recent() if os.path.normcase(i["path"]) != os.path.normcase(root)]
        items.insert(0, {"path": root, "name": os.path.basename(root) or root, "opened": time.time()})
        _write_json(self.recent_path, items[: self.MAX_RECENT])
