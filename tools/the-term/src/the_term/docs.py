"""The document library: drop a PDF in, ask questions about it.

A third persistent store alongside the cookbook index and memory — but keyed to
*your* documents (PDFs, notes, exports) rather than the machine or past turns.

  ~/.the_term/docs/inbox/      ← drop files here, then `term docs --sync`
  ~/.the_term/docs/manifest.json   what's ingested (path, sha, pages, method)
  ~/.the_term/docs/chunks.jsonl    one line per chunk (text + page range)
  ~/.the_term/docs/vecs.npy        matching embedding matrix

Ingestion is **append-only per document**, so adding a PDF never re-embeds the
rest of the library; removing one rewrites the matrix without its rows.

PDFs go through :mod:`the_term.pdfread` (text layer → tesseract → vision model).
Plain text/markdown is read directly, HTML is stripped, and .docx/.rtf go through
macOS's built-in ``textutil``. Retrieved chunks carry a ``file p.12`` citation so
the model can say *where* an answer came from.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
from bisect import bisect_right
from pathlib import Path

import numpy as np

from . import pdfread
from .config import STATE_DIR
from .rag import DOC_PREFIX, QUERY_PREFIX

DOCS_DIR = STATE_DIR / "docs"

PDF_SUFFIXES = {".pdf"}
PLAIN_SUFFIXES = {".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log",
                  ".json", ".yaml", ".yml"}
HTML_SUFFIXES = {".html", ".htm", ".xhtml"}
# macOS ships `textutil`, so these need no third-party dependency.
TEXTUTIL_SUFFIXES = {".docx", ".doc", ".rtf", ".odt", ".wordml", ".webarchive"}

SUPPORTED = PDF_SUFFIXES | PLAIN_SUFFIXES | HTML_SUFFIXES | TEXTUTIL_SUFFIXES

MAX_PLAIN_BYTES = 8_000_000   # refuse to swallow a giant log by accident


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _sha256(path: Path, limit: int = 32_000_000) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            read = 0
            while chunk := fh.read(1 << 20):
                h.update(chunk)
                read += len(chunk)
                if read >= limit:
                    break
    except OSError:
        return ""
    return h.hexdigest()[:16]


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "doc"


# ---------------------------------------------------------------------------
# non-PDF readers
# ---------------------------------------------------------------------------

def _read_html(path: Path) -> str:
    raw = path.read_text(errors="ignore")
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return soup.get_text(separator="\n")
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw)


def _read_textutil(path: Path) -> str:
    """Word/RTF/ODT via macOS's built-in converter (no extra dependency)."""
    if shutil.which("textutil") is None:
        return ""
    try:
        proc = subprocess.run(
            ["textutil", "-convert", "txt", "-stdout", str(path)],
            capture_output=True, text=True, errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


# ---------------------------------------------------------------------------
# chunking with page provenance
# ---------------------------------------------------------------------------

def chunk_pages(pages: list, chunk_chars: int, overlap: int) -> list[dict]:
    """Chunk page texts into {text, page_start, page_end} records.

    Pages are concatenated so a paragraph spanning a page break stays whole, and
    each chunk's page range is recovered from character offsets.
    """
    parts: list[str] = []
    offsets: list[int] = []      # start offset of each page in the joined text
    numbers: list[int] = []
    cursor = 0
    for p in pages:
        text = (getattr(p, "text", None) or "").strip()
        if not text:
            continue
        offsets.append(cursor)
        numbers.append(getattr(p, "number", 0) or 0)
        parts.append(text)
        cursor += len(text) + 2   # the "\n\n" join below
    if not parts:
        return []
    joined = "\n\n".join(parts)

    def page_at(pos: int) -> int:
        i = bisect_right(offsets, pos) - 1
        return numbers[max(0, min(i, len(numbers) - 1))]

    chunks: list[dict] = []
    start, n = 0, len(joined)
    while start < n:
        end = min(start + chunk_chars, n)
        if end < n:  # prefer a newline boundary in the back half of the window
            brk = joined.rfind("\n", start + int(chunk_chars * 0.5), end)
            if brk != -1:
                end = brk
        body = joined[start:end].strip()
        if body:
            chunks.append({"text": body,
                           "page_start": page_at(start),
                           "page_end": page_at(max(start, end - 1))})
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def cite(record: dict) -> str:
    """'report.pdf p.12-13' — the provenance label shown to the model."""
    name = record.get("name") or Path(record.get("source", "")).name
    a, b = record.get("page_start") or 0, record.get("page_end") or 0
    if not a:
        return name
    return f"{name} p.{a}" if (not b or b == a) else f"{name} p.{a}-{b}"


# ---------------------------------------------------------------------------
# the store
# ---------------------------------------------------------------------------

class DocStore:
    def __init__(self, cfg, llm):
        self.cfg = cfg
        self.llm = llm
        self.dir = DOCS_DIR
        self.inbox = self.dir / "inbox"
        self.manifest_path = self.dir / "manifest.json"
        self.chunks_path = self.dir / "chunks.jsonl"
        self.vecs_path = self.dir / "vecs.npy"
        self._vecs: np.ndarray | None = None
        self._chunks: list[dict] | None = None
        self._manifest: dict | None = None

    # -- paths ---------------------------------------------------------
    def ensure_dirs(self) -> Path:
        """Create the library + inbox. Returns the inbox (the 'drop a PDF here')."""
        self.inbox.mkdir(parents=True, exist_ok=True)
        return self.inbox

    # -- loading -------------------------------------------------------
    def _load(self) -> None:
        if self._chunks is not None:
            return
        chunks: list[dict] = []
        if self.chunks_path.exists():
            try:
                for line in self.chunks_path.read_text().splitlines():
                    line = line.strip()
                    if line:
                        chunks.append(json.loads(line))
            except (OSError, json.JSONDecodeError):
                chunks = []
        vecs = np.zeros((0, 0), dtype=np.float32)
        if self.vecs_path.exists():
            try:
                vecs = np.load(self.vecs_path)
            except (OSError, ValueError):
                vecs = np.zeros((0, 0), dtype=np.float32)
        if getattr(vecs, "ndim", 0) == 2 and vecs.shape[0] != len(chunks):
            n = min(vecs.shape[0], len(chunks))   # drift -> trust the shorter one
            vecs, chunks = vecs[:n], chunks[:n]
        manifest = {"version": 1, "documents": []}
        if self.manifest_path.exists():
            try:
                loaded = json.loads(self.manifest_path.read_text())
                if isinstance(loaded, dict) and isinstance(loaded.get("documents"), list):
                    manifest = loaded
            except (OSError, json.JSONDecodeError):
                pass
        self._vecs, self._chunks, self._manifest = vecs, chunks, manifest

    def _save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        ctmp = self.chunks_path.with_suffix(".jsonl.tmp")
        ctmp.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n"
                                for c in (self._chunks or [])))
        vtmp = self.vecs_path.with_suffix(".npy.tmp")
        with open(vtmp, "wb") as fh:
            np.save(fh, self._vecs if self._vecs is not None
                    else np.zeros((0, 0), dtype=np.float32))
        mtmp = self.manifest_path.with_suffix(".json.tmp")
        mtmp.write_text(json.dumps(self._manifest or {"version": 1, "documents": []},
                                   ensure_ascii=False, indent=2))
        os.replace(ctmp, self.chunks_path)
        os.replace(vtmp, self.vecs_path)
        os.replace(mtmp, self.manifest_path)

    # -- introspection -------------------------------------------------
    def count(self) -> int:
        self._load()
        return len(self._chunks or [])

    def documents(self) -> list[dict]:
        self._load()
        return list((self._manifest or {}).get("documents", []))

    def names(self) -> list[str]:
        return [d.get("name", "") for d in self.documents() if d.get("name")]

    def find(self, pattern: str) -> list[dict]:
        """Documents whose name/path/id contains ``pattern`` (case-insensitive)."""
        p = (pattern or "").strip().lower()
        if not p:
            return []
        return [d for d in self.documents()
                if p in d.get("name", "").lower() or p in d.get("path", "").lower()
                or p == d.get("id", "").lower()]

    # -- reading a file into pages -------------------------------------
    def _pages_for(self, path: Path, ocr: str | None, pages: str | None,
                   progress=None) -> tuple[list, dict]:
        """(page objects, info) for any supported file type."""
        suffix = path.suffix.lower()
        if suffix in PDF_SUFFIXES:
            ex = pdfread.extract(path, self.cfg, llm=self.llm, pages=pages,
                                 ocr=ocr, progress=progress)
            return ex.pages, {"pages": ex.total_pages,
                              "method": ex.method_summary(),
                              "engine": ex.engine,
                              "notes": list(ex.notes)}
        if suffix in HTML_SUFFIXES:
            text = _read_html(path)
        elif suffix in TEXTUTIL_SUFFIXES:
            text = _read_textutil(path)
            if not text.strip():
                return [], {"pages": 0, "method": "", "notes":
                            [f"could not convert {path.name} "
                             "(macOS `textutil` failed or is unavailable)."]}
        else:
            try:
                if path.stat().st_size > MAX_PLAIN_BYTES:
                    return [], {"pages": 0, "method": "", "notes":
                                [f"{path.name} is larger than "
                                 f"{MAX_PLAIN_BYTES // 1_000_000} MB — split it first."]}
                text = path.read_text(errors="ignore")
            except OSError as e:
                return [], {"pages": 0, "method": "", "notes": [f"could not read: {e}"]}
        page = pdfread.Page(number=0, text=text or "", method="text")
        return [page], {"pages": 1, "method": "text", "engine": "plain", "notes": []}

    # -- ingest --------------------------------------------------------
    def ingest(self, path: str | Path, ocr: str | None = None,
               pages: str | None = None, force: bool = False,
               progress=None) -> dict:
        """Read, chunk, embed and store one file. Returns a result dict with
        ``error`` set on failure (never raises)."""
        self._load()
        p = Path(os.path.expanduser(str(path))).resolve()
        name = p.name
        if not p.exists() or p.is_dir():
            return {"name": name, "error": f"no such file: {p}"}
        if p.suffix.lower() not in SUPPORTED:
            return {"name": name, "error":
                    f"unsupported file type '{p.suffix}'. Supported: "
                    + ", ".join(sorted(SUPPORTED))}

        sha = _sha256(p)
        existing = next((d for d in self.documents() if d.get("path") == str(p)), None)
        if existing and existing.get("sha") == sha and not force and not pages:
            return {"name": name, "skipped": True, "chunks": existing.get("chunks", 0),
                    "pages": existing.get("pages", 0),
                    "method": existing.get("method", ""),
                    "note": "already ingested (unchanged) — pass force to redo it"}

        page_objs, info = self._pages_for(p, ocr, pages, progress)
        records = chunk_pages(page_objs,
                              int(getattr(self.cfg, "docs_chunk_chars", 1100)),
                              int(getattr(self.cfg, "docs_chunk_overlap", 180)))
        if not records:
            notes = info.get("notes") or ["no text found in the file"]
            return {"name": name, "error": "; ".join(notes), **info}

        doc_id = f"{_slug(p.stem)}-{sha[:8]}"
        if progress:
            progress(0, len(records), f"embedding {len(records)} chunks")
        try:
            vecs = self._embed([r["text"] for r in records], progress)
        except Exception as e:
            return {"name": name, "error": f"embedding failed: {e}", **info}
        if vecs.size == 0:
            return {"name": name, "error": "embedding returned nothing", **info}

        # replace any previous version of this file (its id changes with its
        # content) and any identical copy ingested from another path, then
        # append the new rows
        stale = {doc_id} | ({existing.get("id")} if existing else set())
        self._drop_ids(stale)
        if (self._vecs is not None and self._vecs.size
                and self._vecs.shape[1] != vecs.shape[1]):
            return {"name": name, "error":
                    "the embedding model changed dimensions — run "
                    "`term docs --reindex` to rebuild the library", **info}

        now = _now()
        for i, r in enumerate(records):
            self._chunks.append({
                "doc_id": doc_id, "name": name, "source": str(p),
                "page_start": r["page_start"], "page_end": r["page_end"],
                "text": r["text"], "i": i,
            })
        self._vecs = (vecs.astype(np.float32) if (self._vecs is None or not self._vecs.size)
                      else np.vstack([self._vecs, vecs]).astype(np.float32))
        docs = [d for d in self.documents() if d.get("id") not in stale]
        entry = {"id": doc_id, "name": name, "path": str(p), "sha": sha,
                 "pages": info.get("pages", 0), "chunks": len(records),
                 "method": info.get("method", ""), "engine": info.get("engine", ""),
                 "range": pages or "", "ts": now,
                 "bytes": p.stat().st_size if p.exists() else 0}
        docs.append(entry)
        self._manifest = {"version": 1, "documents": docs}
        self._save()
        return {**entry, "notes": info.get("notes") or []}

    def _embed(self, texts: list[str], progress=None) -> np.ndarray:
        out: list[np.ndarray] = []
        batch = 32
        for i in range(0, len(texts), batch):
            part = texts[i:i + batch]
            is_last = i + batch >= len(texts)
            out.append(self.llm.embed([DOC_PREFIX + t for t in part],
                                      keep_alive="0" if is_last else None))
            if progress:
                progress(min(i + batch, len(texts)), len(texts), None)
        return np.vstack(out) if out else np.zeros((0, 0), dtype=np.float32)

    # -- inbox sync ----------------------------------------------------
    def sync(self, ocr: str | None = None, progress=None) -> list[dict]:
        """Ingest everything new or changed in the inbox folder."""
        self.ensure_dirs()
        results: list[dict] = []
        known = {d.get("path"): d.get("sha") for d in self.documents()}
        for f in sorted(self.inbox.rglob("*")):
            if f.is_dir() or f.name.startswith("."):
                continue
            if f.suffix.lower() not in SUPPORTED:
                continue
            resolved = str(f.resolve())
            if known.get(resolved) and known[resolved] == _sha256(f):
                continue
            results.append(self.ingest(f, ocr=ocr, progress=progress))
        return results

    # -- removal -------------------------------------------------------
    def _drop_ids(self, doc_ids: set) -> int:
        """Remove every chunk of ``doc_ids`` from chunks+vecs (in memory)."""
        self._load()
        if not self._chunks:
            return 0
        keep = [i for i, c in enumerate(self._chunks) if c.get("doc_id") not in doc_ids]
        removed = len(self._chunks) - len(keep)
        if not removed:
            return 0
        self._chunks = [self._chunks[i] for i in keep]
        if self._vecs is not None and self._vecs.size:
            self._vecs = self._vecs[keep] if keep else np.zeros((0, 0), dtype=np.float32)
        return removed

    def remove(self, pattern: str) -> tuple[int, list[str]]:
        """Forget documents matching ``pattern``. Returns (chunks removed, names)."""
        matches = self.find(pattern)
        if not matches:
            return 0, []
        ids = {d.get("id") for d in matches}
        removed = self._drop_ids(ids)
        self._manifest = {"version": 1,
                          "documents": [d for d in self.documents()
                                        if d.get("id") not in ids]}
        self._save()
        return removed, [d.get("name", "") for d in matches]

    def clear(self) -> int:
        self._load()
        n = len(self._chunks or [])
        self._chunks, self._vecs = [], np.zeros((0, 0), dtype=np.float32)
        self._manifest = {"version": 1, "documents": []}
        self._save()
        return n

    def reindex(self, ocr: str | None = None, progress=None) -> list[dict]:
        """Re-read and re-embed every known document (after a model change)."""
        paths = [d.get("path") for d in self.documents() if d.get("path")]
        ranges = {d.get("path"): d.get("range") or None for d in self.documents()}
        backup = (self._chunks, self._vecs, self._manifest)
        self.clear()
        results = [self.ingest(p, ocr=ocr, pages=ranges.get(p), force=True,
                               progress=progress) for p in paths]
        if results and all(r.get("error") for r in results):
            # nothing could be rebuilt (e.g. Ollama went away) — keep the old
            # library rather than leaving it wiped
            self._chunks, self._vecs, self._manifest = backup
            self._save()
        return results

    # -- search --------------------------------------------------------
    def search(self, query: str, k: int | None = None,
               min_score: float | None = None,
               source: str | None = None) -> list[dict]:
        """Top matching chunks: {name, source, page_start, page_end, text, score}."""
        self._load()
        if not self._chunks or self._vecs is None or self._vecs.size == 0:
            return []
        k = k or int(getattr(self.cfg, "docs_top_k", 6))
        thresh = (float(getattr(self.cfg, "docs_min_score", 0.45))
                  if min_score is None else min_score)
        try:
            qvec = self.llm.embed([QUERY_PREFIX + query])
        except Exception:
            return []
        if qvec.size == 0 or self._vecs.shape[1] != qvec.shape[1]:
            return []
        sims = self._vecs @ qvec[0]
        allowed = None
        if source:
            ids = {d.get("id") for d in self.find(source)}
            if ids:
                allowed = ids
        order = np.argsort(-sims)
        out: list[dict] = []
        for idx in order:
            if len(out) >= k:
                break
            i = int(idx)
            if i >= len(self._chunks):
                continue
            c = self._chunks[i]
            if allowed is not None and c.get("doc_id") not in allowed:
                continue
            score = float(sims[i])
            if score < thresh:
                break            # sorted — everything after is worse
            out.append({**c, "score": score})
        return out

    def format_context(self, results: list[dict], max_chars: int) -> str:
        """Render hits into a cited, prompt-ready block."""
        blocks, total = [], 0
        for r in results:
            block = f"[{cite(r)}]\n{r['text']}"
            if total + len(block) > max_chars and blocks:
                break
            blocks.append(block)
            total += len(block)
        return "\n\n".join(blocks)

    # -- whole-document read (small files answer better un-chunked) -----
    def document_text(self, pattern: str, max_chars: int = 6000) -> str:
        """All stored text of the best-matching document, in page order."""
        matches = self.find(pattern)
        if not matches:
            return ""
        self._load()
        doc_id = matches[0].get("id")
        parts = [c for c in (self._chunks or []) if c.get("doc_id") == doc_id]
        parts.sort(key=lambda c: c.get("i", 0))
        out, total = [], 0
        for c in parts:
            if total + len(c["text"]) > max_chars and out:
                out.append("… [truncated]")
                break
            out.append(c["text"])
            total += len(c["text"])
        return "\n\n".join(out)
