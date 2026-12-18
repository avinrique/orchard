"""PDF → text, with an OCR fallback for scanned pages.

Three tiers, cheapest first — a page only falls through to the next one when the
previous tier produced too little text (``cfg.pdf_min_page_chars``):

  1. **text layer** — ``pypdfium2`` (a pure wheel, no system deps) or, if that
     import is missing, poppler's ``pdftotext``. Instant and exact; most PDFs
     have one, so a normal 300-page report never pays for OCR.
  2. **tesseract** — used when the binary is on PATH (``brew install tesseract``).
     Fast and accurate on scanned text.
  3. **vision model** — renders the page to a PNG and asks the local vision
     model (moondream / llava / …) to transcribe it. Always available, slowest,
     and the weakest of the three on dense text.

Page rasterising goes through pypdfium2 + a tiny numpy→PNG writer (numpy is
already a dependency), falling back to poppler's ``pdftoppm``. No Pillow, no
ImageMagick, nothing to install.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# Asking for a transcript, not a description — vision models default to the
# latter ("a scanned invoice on white paper") which is useless as OCR.
VISION_OCR_PROMPT = (
    "Transcribe every piece of text visible in this page image, exactly as written, "
    "in natural reading order. Keep line breaks, numbers, dates and amounts exact. "
    "Do not describe the page, do not summarise, do not add commentary. "
    "If the page has no legible text, reply with exactly: NOTEXT"
)

TEXT = "text"
EMPTY = "empty"

_PDFIUM_TRIED = False
_PDFIUM = None


def _have(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def pdfium():
    """The pypdfium2 module, or None when it isn't installed (cached)."""
    global _PDFIUM_TRIED, _PDFIUM
    if not _PDFIUM_TRIED:
        _PDFIUM_TRIED = True
        try:
            import pypdfium2  # noqa: PLC0415 - optional, resolved once
            _PDFIUM = pypdfium2
        except Exception:
            _PDFIUM = None
    return _PDFIUM


def available() -> tuple[bool, str]:
    """(can we read PDFs at all, human-readable reason)."""
    if pdfium() is not None:
        return True, "pypdfium2"
    if _have("pdftotext"):
        return True, "pdftotext (text only — install pypdfium2 for OCR rendering)"
    return False, ("no PDF reader available — reinstall the_term (it depends on "
                   "pypdfium2) or `brew install poppler`")


def ocr_engines(cfg) -> list[str]:
    """OCR engines to try, in order, honouring ``cfg.ocr_engine``."""
    want = str(getattr(cfg, "ocr_engine", "auto") or "auto").lower()
    if want in ("tesseract", "vision"):
        return [want]
    if want in ("none", "off"):
        return []
    order = ["tesseract"] if _have("tesseract") else []
    order.append("vision")
    return order


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------

@dataclass
class Page:
    number: int      # 1-based
    text: str
    method: str      # "text" | "ocr:tesseract" | "ocr:vision" | "empty"


@dataclass
class Extraction:
    path: str
    total_pages: int = 0
    pages: list[Page] = field(default_factory=list)
    engine: str = ""                       # text-layer engine actually used
    notes: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return sum(len(p.text) for p in self.pages)

    @property
    def methods(self) -> dict[str, int]:
        """How many pages came from each method, e.g. {'text': 8, 'ocr:tesseract': 2}."""
        counts: dict[str, int] = {}
        for p in self.pages:
            if p.text.strip():
                counts[p.method] = counts.get(p.method, 0) + 1
        return counts

    def method_summary(self) -> str:
        m = self.methods
        return ", ".join(f"{v} × {k}" for k, v in sorted(m.items())) or "no text found"


# ---------------------------------------------------------------------------
# text layer
# ---------------------------------------------------------------------------

def page_count(path: str | Path) -> int:
    fp = pdfium()
    if fp is not None:
        try:
            pdf = fp.PdfDocument(str(path))
            try:
                return len(pdf)
            finally:
                pdf.close()
        except Exception:
            pass
    if _have("pdfinfo"):
        try:
            out = subprocess.run(["pdfinfo", str(path)], capture_output=True,
                                 text=True, timeout=20).stdout
            for line in out.splitlines():
                if line.lower().startswith("pages:"):
                    return int(line.split(":", 1)[1].strip())
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return 0


def _page_text_pdfium(page) -> str:
    """Text of one pypdfium2 page, tolerant of v4/v5 textpage API differences."""
    tp = page.get_textpage()
    try:
        for attr in ("get_text_bounded", "get_text_range"):
            fn = getattr(tp, attr, None)
            if fn is None:
                continue
            try:
                return fn() or ""
            except Exception:
                continue
        return ""
    finally:
        try:
            tp.close()
        except Exception:
            pass


def _text_pypdfium(path: str, wanted: list[int]) -> dict[int, str] | None:
    fp = pdfium()
    if fp is None:
        return None
    try:
        pdf = fp.PdfDocument(str(path))
    except Exception:
        return None
    out: dict[int, str] = {}
    try:
        n = len(pdf)
        for num in wanted:
            if not 1 <= num <= n:
                continue
            page = pdf[num - 1]
            try:
                out[num] = _page_text_pdfium(page)
            except Exception:
                out[num] = ""
            finally:
                try:
                    page.close()
                except Exception:
                    pass
    finally:
        try:
            pdf.close()
        except Exception:
            pass
    return out


def _text_pdftotext(path: str, wanted: list[int]) -> dict[int, str] | None:
    """Whole-document `pdftotext`, split on the form-feed page separator."""
    if not _have("pdftotext"):
        return None
    try:
        proc = subprocess.run(["pdftotext", "-layout", str(path), "-"],
                              capture_output=True, text=True, errors="replace",
                              timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    parts = proc.stdout.split("\f")
    want = set(wanted)
    return {i + 1: t for i, t in enumerate(parts) if (i + 1) in want}


# ---------------------------------------------------------------------------
# rasterising (for OCR)
# ---------------------------------------------------------------------------

def _png_bytes(arr: np.ndarray) -> bytes:
    """Encode an H×W uint8 (grayscale) array as PNG — zlib + struct, no Pillow."""
    arr = np.ascontiguousarray(arr, dtype=np.uint8)
    h, w = arr.shape[0], arr.shape[1]
    # one filter byte (0 = None) in front of every scanline
    raw = np.hstack([np.zeros((h, 1), np.uint8), arr.reshape(h, w)]).tobytes()

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def _to_gray(arr: np.ndarray) -> np.ndarray:
    """Normalise whatever pypdfium2 handed us (L / BGR / BGRA) to H×W gray."""
    if arr.ndim == 2:
        return arr
    if arr.ndim == 3:
        if arr.shape[2] == 1:
            return arr[:, :, 0]
        rgb = arr[:, :, :3].astype(np.float32)
        # BGR vs RGB doesn't matter for luminance beyond a tiny weight swap;
        # pdfium gives BGR(A), so weight accordingly.
        gray = rgb[:, :, 2] * 0.299 + rgb[:, :, 1] * 0.587 + rgb[:, :, 0] * 0.114
        return gray.clip(0, 255).astype(np.uint8)
    raise ValueError(f"unexpected bitmap shape {arr.shape}")


def render_page(path: str, number: int, dpi: int = 200,
                max_px: int | None = None) -> bytes | None:
    """Render page ``number`` (1-based) to grayscale PNG bytes, or None."""
    fp = pdfium()
    if fp is not None:
        try:
            pdf = fp.PdfDocument(str(path))
        except Exception:
            pdf = None
        if pdf is not None:
            try:
                if 1 <= number <= len(pdf):
                    page = pdf[number - 1]
                    try:
                        scale = max(0.2, dpi / 72.0)
                        if max_px:
                            longest = max(page.get_width(), page.get_height()) or 1
                            scale = min(scale, max_px / longest)
                        bitmap = page.render(scale=scale)
                        arr = _to_gray(bitmap.to_numpy())
                        return _png_bytes(arr)
                    except Exception:
                        pass
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
            finally:
                try:
                    pdf.close()
                except Exception:
                    pass

    if _have("pdftoppm"):
        tmpdir = tempfile.mkdtemp(prefix="the_term_pdf_")
        prefix = os.path.join(tmpdir, "page")
        try:
            r = subprocess.run(
                ["pdftoppm", "-f", str(number), "-l", str(number), "-r", str(dpi),
                 "-gray", "-png", "-singlefile", str(path), prefix],
                capture_output=True, timeout=120)
            out = prefix + ".png"
            if r.returncode == 0 and os.path.exists(out):
                return Path(out).read_bytes()
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return None


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------

def _tesseract(png: bytes, lang: str = "eng", timeout: int = 120) -> str:
    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="the_term_ocr_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(png)
        proc = subprocess.run(["tesseract", tmp, "stdout", "-l", lang],
                              capture_output=True, text=True, errors="replace",
                              timeout=timeout)
        return proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _vision_ocr(png: bytes, llm, model: str | None) -> str:
    if llm is None:
        return ""
    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="the_term_ocr_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(png)
        text = llm.vision(tmp, VISION_OCR_PROMPT, model=model) or ""
    except Exception:
        return ""
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    stripped = text.strip()
    if stripped.upper().startswith("NOTEXT"):
        return ""
    return text


def ocr_page(path: str, number: int, cfg, llm=None,
             engines: list[str] | None = None) -> tuple[str, str]:
    """OCR one page. Returns (text, method) — ('', 'empty') when nothing worked."""
    engines = ocr_engines(cfg) if engines is None else engines
    if not engines:
        return "", EMPTY
    dpi = int(getattr(cfg, "ocr_dpi", 300) or 300)
    min_chars = int(getattr(cfg, "pdf_min_page_chars", 60) or 60)
    cached: dict[int, bytes | None] = {}

    def png_for(engine: str) -> bytes | None:
        # vision models downscale internally, so don't waste time rendering huge
        # bitmaps for them; tesseract wants the full-resolution page.
        max_px = int(getattr(cfg, "ocr_vision_max_px", 1400) or 1400) \
            if engine == "vision" else None
        key = max_px or 0
        if key not in cached:
            cached[key] = render_page(path, number, dpi=dpi, max_px=max_px)
        return cached[key]

    best, best_method = "", EMPTY
    for engine in engines:
        png = png_for(engine)
        if not png:
            continue
        if engine == "tesseract":
            text = _tesseract(png, lang=str(getattr(cfg, "ocr_lang", "eng") or "eng"),
                              timeout=int(getattr(cfg, "ocr_timeout", 120) or 120))
        else:
            text = _vision_ocr(png, llm, _ocr_model(cfg))
        if len(text.strip()) > len(best.strip()):
            best, best_method = text, f"ocr:{engine}"
        if len(best.strip()) >= min_chars:
            break  # good enough — don't pay for the slower engine
    return best, best_method


def _ocr_model(cfg) -> str | None:
    model = str(getattr(cfg, "ocr_model", "") or "").strip()
    return model or None


# ---------------------------------------------------------------------------
# the entry point
# ---------------------------------------------------------------------------

def parse_pages(spec: str | None, total: int) -> list[int]:
    """'3', '2-9', '1,4,7-9' → a sorted page list (1-based, clamped to total)."""
    if not spec:
        return list(range(1, total + 1))
    wanted: set[int] = set()
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                lo = int(a) if a else 1
                hi = int(b) if b else total
            except ValueError:
                continue
            wanted.update(range(max(1, lo), min(total, hi) + 1))
        else:
            try:
                n = int(part)
            except ValueError:
                continue
            if 1 <= n <= total:
                wanted.add(n)
    return sorted(wanted) or list(range(1, total + 1))


def extract(path: str | Path, cfg, llm=None, pages: str | None = None,
            ocr: str | None = None, progress=None) -> Extraction:
    """Read a PDF into per-page text, OCR-ing pages whose text layer is thin.

    ``ocr``: 'auto' (default, from config), 'force' (OCR every page, ignoring
    the text layer) or 'off'. ``progress(done, total, note)`` is optional.
    """
    path = str(path)
    ex = Extraction(path=path)
    ok, why = available()
    if not ok:
        ex.notes.append(why)
        return ex

    total = page_count(path)
    if total <= 0:
        ex.notes.append("could not read the PDF (encrypted or corrupt?)")
        return ex
    ex.total_pages = total
    wanted = parse_pages(pages, total)

    mode = str(ocr or getattr(cfg, "ocr_mode", "auto") or "auto").lower()
    min_chars = int(getattr(cfg, "pdf_min_page_chars", 60) or 60)
    budget = int(getattr(cfg, "ocr_max_pages", 40) or 40)
    engines = ocr_engines(cfg) if mode != "off" else []

    layer: dict[int, str] = {}
    if mode != "force":
        layer = _text_pypdfium(path, wanted) or {}
        ex.engine = "pypdfium2" if layer else ""
        if not any(v.strip() for v in layer.values()):
            fallback = _text_pdftotext(path, wanted)
            if fallback and any(v.strip() for v in fallback.values()):
                layer, ex.engine = fallback, "pdftotext"

    ocr_done = 0
    for i, num in enumerate(wanted, start=1):
        text = (layer.get(num) or "")
        method = TEXT if text.strip() else EMPTY
        thin = len(text.strip()) < min_chars
        if engines and (mode == "force" or thin):
            if ocr_done >= budget:
                if f"OCR budget ({budget} pages) reached" not in ex.notes:
                    ex.notes.append(
                        f"OCR budget ({budget} pages) reached — later scanned pages "
                        "were skipped. Raise ocr_max_pages or pass a page range.")
            else:
                if progress:
                    progress(i - 1, len(wanted), f"OCR page {num}")
                ocr_text, ocr_method = ocr_page(path, num, cfg, llm, engines)
                ocr_done += 1
                if len(ocr_text.strip()) > len(text.strip()):
                    text, method = ocr_text, ocr_method
        ex.pages.append(Page(number=num, text=(text or "").strip(), method=method))
        if progress:
            progress(i, len(wanted), None)

    if not ex.chars:
        ex.notes.append(
            "no text could be extracted. If this is a scan, check that OCR is "
            "enabled (ocr_mode) and that `tesseract` is installed or a vision "
            "model is available.")
    return ex
