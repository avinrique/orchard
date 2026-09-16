"""Tiny local RAG store.

Embeddings are produced by ``nomic-embed-text`` via the LLM wrapper and stored
as a normalised float32 matrix on disk. Retrieval is an exact cosine search
(a dot product, since vectors are pre-normalised) — plenty fast for a personal
knowledge base of a few thousand chunks.

nomic-embed-text is trained with task prefixes, so we prepend
``search_document:`` when indexing and ``search_query:`` when querying.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np

DOC_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "

# Bump when the indexed content/shape changes (e.g. cookbook added) so existing
# installs rebuild automatically instead of serving a stale index.
INDEX_VERSION = 2


class RagStore:
    def __init__(self, config, llm):
        from .config import INDEX_DIR
        self.cfg = config
        self.llm = llm
        self.dir = INDEX_DIR
        self.vec_path = self.dir / "embeddings.npy"
        self.meta_path = self.dir / "meta.json"
        self.version_path = self.dir / "version"
        self._vecs: np.ndarray | None = None
        self._meta: list[dict] | None = None

    # ------------------------------------------------------------------
    def exists(self) -> bool:
        return self.vec_path.exists() and self.meta_path.exists()

    def is_current(self) -> bool:
        """True if an index exists AND was built by this INDEX_VERSION."""
        if not self.exists():
            return False
        try:
            return self.version_path.read_text().strip() == str(INDEX_VERSION)
        except OSError:
            return False

    def _set_empty(self) -> None:
        self._vecs = np.zeros((0, 0), dtype=np.float32)
        self._meta = []

    def _ensure_loaded(self) -> bool:
        if self._vecs is not None and self._meta is not None:
            # cached state is always kept consistent below, so this is safe
            return self._vecs.size > 0
        if not self.exists():
            self._set_empty()
            return False
        try:
            vecs = np.load(self.vec_path)
            meta = json.loads(self.meta_path.read_text())
        except (OSError, ValueError, json.JSONDecodeError):
            self._set_empty()
            return False
        # An inconsistent index (e.g. an interrupted build) must never be used —
        # cache it as empty so the cache-hit path above stays correct too.
        if getattr(vecs, "ndim", 0) != 2 or vecs.shape[0] != len(meta):
            self._set_empty()
            return False
        self._vecs, self._meta = vecs, meta
        return vecs.size > 0

    # ------------------------------------------------------------------
    def _save_atomic(self, vecs: np.ndarray, meta: list[dict]) -> None:
        """Persist vecs+meta so a crash mid-write never leaves them inconsistent:
        write both temp files first, then os.replace them into place."""
        vtmp = self.vec_path.with_name(self.vec_path.name + ".tmp")
        mtmp = self.meta_path.with_name(self.meta_path.name + ".tmp")
        # write via a file handle so np.save doesn't re-append a .npy suffix
        with open(vtmp, "wb") as fh:
            np.save(fh, vecs)
        mtmp.write_text(json.dumps(meta, ensure_ascii=False))
        os.replace(vtmp, self.vec_path)
        os.replace(mtmp, self.meta_path)
        # stamp version last, so a crash mid-write leaves the index looking stale
        try:
            self.version_path.write_text(str(INDEX_VERSION))
        except OSError:
            pass

    def build(self, documents: list[dict], progress=None) -> int:
        """Embed and persist ``documents`` (list of {source, text})."""
        self.dir.mkdir(parents=True, exist_ok=True)
        if not documents:
            self._save_atomic(np.zeros((0, 0), dtype=np.float32), [])
            self._set_empty()
            return 0

        texts = [DOC_PREFIX + d["text"] for d in documents]
        vecs_list: list[np.ndarray] = []
        batch = 32
        done = 0
        for i in range(0, len(texts), batch):
            part = texts[i:i + batch]
            is_last = i + batch >= len(texts)
            # unload the embed model after the final batch
            vecs_list.append(self.llm.embed(part, keep_alive="0" if is_last else None))
            done += len(part)
            if progress:
                progress(done, len(texts))
        vecs = np.vstack(vecs_list).astype(np.float32)

        meta = [{"source": d["source"], "text": d["text"]} for d in documents]
        self._save_atomic(vecs, meta)
        self._vecs, self._meta = vecs, meta
        return len(meta)

    # ------------------------------------------------------------------
    def search(self, query: str, k: int | None = None,
               min_score: float | None = None) -> list[dict]:
        """Return up to ``k`` chunks scoring above ``min_score``.

        Each result: {"source", "text", "score"}.
        """
        if not self._ensure_loaded():
            return []
        k = k or self.cfg.rag_top_k
        thresh = self.cfg.rag_min_score if min_score is None else min_score

        qvec = self.llm.embed([QUERY_PREFIX + query])  # warm keep_alive (see llm)
        if qvec.size == 0 or self._vecs.shape[1] != qvec.shape[1]:
            return []
        sims = self._vecs @ qvec[0]  # cosine (both normalised)
        n = sims.shape[0]
        top = np.argsort(-sims)[: min(k, n)]
        out: list[dict] = []
        for idx in top:
            score = float(sims[idx])
            if score < thresh:
                continue
            i = int(idx)
            if i >= len(self._meta):  # defensive: never index past meta
                continue
            m = self._meta[i]
            out.append({"source": m["source"], "text": m["text"], "score": score})
        return out

    def format_context(self, results: list[dict], max_chars: int) -> str:
        """Render retrieved chunks into a prompt-ready block, capped in size."""
        blocks: list[str] = []
        total = 0
        for r in results:
            src = Path(r["source"]).name if "/" in r["source"] else r["source"]
            block = f"[from {src}]\n{r['text']}"
            if total + len(block) > max_chars and blocks:
                break
            blocks.append(block)
            total += len(block)
        return "\n\n".join(blocks)
