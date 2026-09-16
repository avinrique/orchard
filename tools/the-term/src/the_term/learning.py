"""Learning: a small, curated store of durable lessons the agent should apply.

Distinct from `memory` (a raw log of what happened), this holds distilled rules —
the user's preferences, corrections, and lasting facts — which are injected into
EVERY system prompt so future behaviour actually changes.

Kept as a human-readable, hand-editable JSONL at ~/.the_term/lessons.jsonl.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path

from .config import STATE_DIR

LESSONS_PATH = STATE_DIR / "lessons.jsonl"

_KINDS = ("preference", "fact", "correction")


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


class LessonStore:
    def __init__(self, cfg):
        self.cfg = cfg
        self.path = LESSONS_PATH
        self._lessons: list[dict] | None = None

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if self._lessons is not None:
            return
        lessons: list[dict] = []
        if self.path.exists():
            try:
                for line in self.path.read_text().splitlines():
                    line = line.strip()
                    if line:
                        lessons.append(json.loads(line))
            except (OSError, json.JSONDecodeError):
                lessons = []
        self._lessons = lessons

    def _rewrite(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(json.dumps(l, ensure_ascii=False)
                                     for l in self._lessons) + ("\n" if self._lessons else ""))
            tmp.replace(self.path)
        except OSError:
            pass

    # ------------------------------------------------------------------
    def add(self, text: str, kind: str = "preference", source: str = "user") -> bool:
        """Store a lesson if it's new. Returns True if added."""
        text = (text or "").strip()
        if not text:
            return False
        self._load()
        norm = _norm(text)
        if not norm:
            return False
        for l in self._lessons:
            ln = _norm(l.get("text", ""))
            if ln and (ln == norm or norm in ln or ln in norm):
                return False  # duplicate or subsumed by an existing lesson
        rec = {"ts": _now(), "text": text,
               "kind": kind if kind in _KINDS else "preference", "source": source}
        self._lessons.append(rec)
        # cap: keep the most recent max_lessons
        cap = getattr(self.cfg, "max_lessons", 100)
        if len(self._lessons) > cap:
            self._lessons = self._lessons[-cap:]
            self._rewrite()
        else:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return True

    def all(self) -> list[dict]:
        self._load()
        return list(self._lessons)

    def count(self) -> int:
        self._load()
        return len(self._lessons)

    def forget(self, query: str) -> int:
        """Remove lessons whose text contains ``query`` (case-insensitive)."""
        self._load()
        q = query.strip().lower()
        if not q:
            return 0
        before = len(self._lessons)
        self._lessons = [l for l in self._lessons if q not in l.get("text", "").lower()]
        removed = before - len(self._lessons)
        if removed:
            self._rewrite()
        return removed

    def format_for_prompt(self, max_chars: int) -> str:
        """Most-recent-first lesson bullets, capped to ``max_chars``."""
        self._load()
        if not self._lessons:
            return ""
        lines, total = [], 0
        for l in reversed(self._lessons):
            line = f"- {l['text']}"
            if total + len(line) > max_chars and lines:
                break
            lines.append(line)
            total += len(line)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# auto-capture: detect that the user is stating a durable rule
# ---------------------------------------------------------------------------

_TEACHING = re.compile(
    r"\b(always|never|from now on|going forward|in future|henceforth|"
    r"remember (that|to)|note that|keep in mind|make sure (to|you)|"
    r"i (prefer|always want|want you to|.?d like you to)|by default|"
    r"whenever (i|you)|don.?t ever)\b",
    re.IGNORECASE,
)

_EXTRACT_SYSTEM = (
    "The user may be stating a durable preference, rule, or correction for how you "
    "(a terminal agent) should behave in FUTURE turns. If so, output ONE concise "
    "imperative instruction to remember, e.g. 'Always exclude .venv and node_modules "
    "when counting files.' If there is nothing durable worth remembering, output "
    "exactly NONE. Output only the instruction or NONE — no preamble."
)


def looks_like_teaching(text: str) -> bool:
    return bool(_TEACHING.search(text or ""))


def extract_lesson(user_text: str, llm) -> str | None:
    """Ask the model to distil a durable instruction, or None."""
    try:
        out = llm.quick_chat([
            {"role": "system", "content": _EXTRACT_SYSTEM},
            {"role": "user", "content": user_text},
        ]).strip()
    except Exception:
        return None
    if not out or out.upper().startswith("NONE") or len(out) > 300:
        return None
    return out
