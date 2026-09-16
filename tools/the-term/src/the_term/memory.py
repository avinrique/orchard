"""Persistent, cross-session memory: a growing RAG over past turns + actions.

Every completed turn (what you asked, what the agent did/answered, which commands
it ran) is embedded and appended here, so later you can ask "what did I do about
X?" / "how did we fix Y?" and get it back — plus summarise it.

Unlike the cookbook index (rebuilt wholesale), this store is append-only.
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import numpy as np

from .config import STATE_DIR
from .rag import DOC_PREFIX, QUERY_PREFIX

MEMORY_DIR = STATE_DIR / "memory"


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def record_text(r: dict) -> str:
    """Human/embeddable rendering of one memory record."""
    parts = [f"[{r.get('ts', '')}] in {r.get('cwd', '')}"]
    if r.get("user"):
        parts.append(f"Asked: {r['user']}")
    if r.get("answer"):
        parts.append(f"Result: {r['answer'][:500]}")
    cmds = r.get("commands") or []
    if cmds:
        parts.append("Commands: " + "; ".join(cmds[:12]))
    return "\n".join(parts)


class MemoryStore:
    def __init__(self, cfg, llm):
        self.cfg = cfg
        self.llm = llm
        self.dir = MEMORY_DIR
        self.records_path = self.dir / "records.jsonl"
        self.vecs_path = self.dir / "vecs.npy"
        self._vecs: np.ndarray | None = None
        self._records: list[dict] | None = None

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if self._records is not None:
            return
        records: list[dict] = []
        if self.records_path.exists():
            try:
                for line in self.records_path.read_text().splitlines():
                    line = line.strip()
                    if line:
                        records.append(json.loads(line))
            except (OSError, json.JSONDecodeError):
                records = []
        vecs = np.zeros((0, 0), dtype=np.float32)
        if self.vecs_path.exists():
            try:
                vecs = np.load(self.vecs_path)
            except (OSError, ValueError):
                vecs = np.zeros((0, 0), dtype=np.float32)
        # keep the two in lockstep; on drift, trust the shorter length
        if vecs.ndim == 2 and vecs.shape[0] != len(records):
            n = min(vecs.shape[0], len(records))
            vecs, records = vecs[:n], records[:n]
        self._vecs, self._records = vecs, records

    def count(self) -> int:
        self._load()
        return len(self._records or [])

    # ------------------------------------------------------------------
    def add(self, record: dict) -> None:
        """Embed and append one record (best-effort; never raises)."""
        try:
            self._load()
            record.setdefault("ts", _now())
            vec = self.llm.embed([DOC_PREFIX + record_text(record)])  # (1, D)
            if vec.size == 0:
                return
            self.dir.mkdir(parents=True, exist_ok=True)
            if self._vecs is None or self._vecs.size == 0:
                new_vecs = vec.astype(np.float32)
            elif self._vecs.shape[1] != vec.shape[1]:
                return  # embedding dim changed (model swap) — skip rather than corrupt
            else:
                new_vecs = np.vstack([self._vecs, vec]).astype(np.float32)
            # append record line, then rewrite vecs atomically
            with open(self.records_path, "a") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            tmp = self.vecs_path.with_suffix(".npy.tmp")
            with open(tmp, "wb") as fh:
                np.save(fh, new_vecs)
            tmp.replace(self.vecs_path)
            self._vecs = new_vecs
            self._records.append(record)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def search(self, query: str, k: int | None = None,
               min_score: float | None = None) -> list[dict]:
        self._load()
        if not self._records or self._vecs is None or self._vecs.size == 0:
            return []
        k = k or self.cfg.memory_top_k
        thresh = self.cfg.memory_min_score if min_score is None else min_score
        qvec = self.llm.embed([QUERY_PREFIX + query])
        if qvec.size == 0 or self._vecs.shape[1] != qvec.shape[1]:
            return []
        sims = self._vecs @ qvec[0]
        order = np.argsort(-sims)[: min(k, sims.shape[0])]
        out = []
        for idx in order:
            score = float(sims[idx])
            if score < thresh:
                continue
            i = int(idx)
            if i < len(self._records):
                out.append({**self._records[i], "score": score})
        return out

    def recent(self, n: int = 20) -> list[dict]:
        self._load()
        return list(self._records[-n:]) if self._records else []

    def format_context(self, records: list[dict], max_chars: int) -> str:
        blocks, total = [], 0
        for r in records:
            block = record_text(r)
            if total + len(block) > max_chars and blocks:
                break
            blocks.append(block)
            total += len(block)
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------
    def summarize(self, records: list[dict], focus: str | None = None) -> str:
        if not records:
            return "Nothing in memory yet."
        body = "\n\n".join(record_text(r) for r in records[:40])
        instr = ("Summarise this record of a user's past terminal-agent activity. "
                 "Be concrete: group by topic/project, note what was done and how "
                 "(key commands/decisions), and surface anything unresolved. Use short bullets.")
        if focus:
            instr += f" Focus on: {focus}."
        try:
            return self.llm.quick_chat([
                {"role": "system", "content": instr},
                {"role": "user", "content": body},
            ])
        except Exception as e:
            return f"(could not summarise: {e})"
