"""Session persistence (save/resume a conversation) and a command journal."""

from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path

from .config import STATE_DIR

SESSIONS_DIR = STATE_DIR / "sessions"
JOURNAL_PATH = STATE_DIR / "journal.md"

_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_.-]+")


def _slug(name: str) -> str:
    name = _SAFE_NAME.sub("-", name.strip()).strip("-")
    return name or "session"


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------

def save_session(name: str, history: list[dict], summary: str,
                 chat_model: str, cwd: str) -> Path:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = SESSIONS_DIR / f"{_slug(name)}.json"
    data = {
        "version": 1,
        "name": name,
        "chat_model": chat_model,
        "cwd": cwd,
        "summary": summary,
        "history": history,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)
    return path


def load_session(name: str) -> dict | None:
    path = SESSIONS_DIR / f"{_slug(name)}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("history"), list):
        return None
    return data


def list_sessions() -> list[str]:
    if not SESSIONS_DIR.is_dir():
        return []
    try:
        return sorted(p.stem for p in SESSIONS_DIR.glob("*.json"))
    except OSError:
        return []


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------

def append_journal(command: str, exit_code: int, cwd: str = "") -> None:
    """Append one executed command to the journal (best-effort, never raises)."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status = "ok" if exit_code == 0 else f"exit {exit_code}"
        line = f"- `{ts}` [{status}] `{command}`"
        if cwd:
            line += f"  ({cwd})"
        with open(JOURNAL_PATH, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
