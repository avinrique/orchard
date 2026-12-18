"""Configuration for the_term.

Config lives in ``~/.the_term/config.json`` and is created with sensible
defaults on first run. Everything the agent needs to run is derived from here.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

HOME = Path.home()
STATE_DIR = HOME / ".the_term"
CONFIG_PATH = STATE_DIR / "config.json"
INDEX_DIR = STATE_DIR / "index"
HISTORY_FILE = STATE_DIR / "repl_history"


def _devtools_json() -> str:
    """devtools.json lives next to the `dev` script (orchard/tools/dev)."""
    dev = shutil.which("dev")
    if dev:
        return str(Path(os.path.realpath(dev)).parent / "devtools.json")
    return str(HOME / ".config" / "orchard" / "devtools.json")


def _default_sources() -> list[str]:
    """Files/dirs whose contents make the agent aware of this machine.

    Only paths that exist are indexed, so a missing entry is harmless.
    """
    return [
        _devtools_json(),
        str(HOME / "CLAUDE.md"),
        str(HOME / ".claude" / "CLAUDE.md"),
        str(HOME / "projects"),  # directory: indexed as a project listing + READMEs
    ]


def _coerce(field, value, default):
    """Best-effort coerce a config value to the default's type; fall back to the
    default on mismatch so a hand-edited config can't poison every turn."""
    # bool before int — bool is a subclass of int
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return default
    if isinstance(default, int):
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        if isinstance(value, bool):
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    if isinstance(default, list):
        return [str(x) for x in value] if isinstance(value, list) else default
    return value


@dataclass
class Config:
    # --- Ollama connection ---
    host: str = "http://127.0.0.1:11434"
    auto_serve: bool = True  # start `ollama serve` on demand if it is down

    # --- Models ---
    chat_model: str = "qwen2.5:latest"          # tool-calling capable (7B)
    embed_model: str = "nomic-embed-text:latest"  # RAG embeddings
    # fallback must ALSO support tool-calling (dolphin3 does not) -> qwen2.5
    fallback_model: str = "qwen2.5:latest"
    lite_model: str = "qwen2.5:3b"              # /lite -> smaller, ~half the RAM
    # moondream (1.7GB) is small + fast and fits alongside the chat model on 16GB
    # (llava:7b at 4.7GB thrashes memory → model reloads → very slow). Override freely.
    vision_model: str = "moondream:latest"

    # --- Generation ---
    num_ctx: int = 8192          # context window (kept modest for a 16GB Air)
    temperature: float = 0.2     # low -> reliable tool-call formatting on small models
    top_p: float = 0.8
    top_k: int = 20
    repeat_penalty: float = 1.05
    num_predict: int = 1024      # cap tokens per response (power/battery lever)
    max_tool_iters: int = 8      # max tool round-trips per user turn

    # --- Efficiency (Apple-Silicon / battery) ---
    # keep_alive: how long the model stays resident after a call. "5m" keeps it
    # warm across a session (snappy; Ollama auto-unloads when idle); "0" unloads
    # after every turn (lowest idle RAM, but reloads ~2-4s each turn).
    keep_alive: str = "5m"
    flash_attention: bool = True   # OLLAMA_FLASH_ATTENTION when we spawn the server
    kv_cache_type: str = "q8_0"    # OLLAMA_KV_CACHE_TYPE (halves KV-cache RAM); "" to disable

    # --- Planning ---
    # off = the tool loop already chains multi-step actions (no extra model call);
    # auto = also pre-decompose "then/and" requests into a task list (slower).
    # `term run` forces planning regardless.
    planning: str = "off"

    # --- Capabilities ---
    allow_file_edits: bool = True   # expose write_file / apply_edit tools
    allow_vision: bool = True       # expose describe_image tool
    allow_web: bool = True          # web_search / fetch_url tools (internet)
    journal_enabled: bool = True    # log executed commands to ~/.the_term/journal.md

    # --- Memory (persistent, cross-session RAG over past turns + actions) ---
    memory_enabled: bool = True
    memory_top_k: int = 6
    memory_min_score: float = 0.5   # cosine threshold for recall
    memory_max_chars: int = 2200    # cap recalled context injected per turn

    # --- Learning (distilled preferences/rules injected into every prompt) ---
    lessons_enabled: bool = True
    lessons_autocapture: bool = True   # distil a rule when you say "always/never/…"
    max_lessons: int = 100             # cap; oldest drop off
    lessons_prompt_chars: int = 1200   # how much of the lessons to keep in-prompt

    # --- Command execution safety ---
    # readonly -> auto-run only safe/read-only commands, confirm the rest
    # all      -> run everything (still confirms catastrophic commands)
    # none     -> confirm every command
    auto_run: str = "readonly"
    command_timeout: int = 90    # seconds
    # Cap command/file output fed BACK to the model. Big outputs blow up the next
    # prompt AND tempt the small model to echo them verbatim (slow generation),
    # which caused 20-40s latency spikes. 2000 chars (~500 tok) is plenty to answer.
    max_output_chars: int = 2000

    # --- RAG ---
    rag_top_k: int = 5
    rag_min_score: float = 0.45   # threshold for the explicit search_knowledge tool
    rag_max_chars: int = 3500     # cap context returned by the tool
    chunk_chars: int = 900
    chunk_overlap: int = 150
    # Per-turn auto-injection: only fires for setup/environment-intent questions.
    # (nomic-embed compresses cosine scores, so an absolute threshold alone is
    # noisy — we gate on query intent as well.)
    rag_autoinject: bool = True
    rag_autoinject_min_score: float = 0.55
    rag_autoinject_max_chars: int = 1600

    # --- Documents (your PDF/doc library + OCR) ---
    # Drop files in ~/.the_term/docs/inbox and run `term docs --sync`, or
    # `term ingest <file>` directly. Ingested text is chunked, embedded and
    # searchable via the search_documents tool (with `file p.12` citations).
    docs_enabled: bool = True
    docs_top_k: int = 6
    docs_min_score: float = 0.42      # cosine threshold for the explicit tool
    docs_max_chars: int = 4000        # cap context returned by the tool
    docs_chunk_chars: int = 1100      # bigger than cookbook chunks: prose, not recipes
    docs_chunk_overlap: int = 180
    docs_autoinject: bool = True      # inject hits when a turn is about a document
    docs_autoinject_min_score: float = 0.5
    docs_autoinject_max_chars: int = 2600

    # --- OCR (scanned / image-only PDF pages) ---
    # mode:   auto  -> OCR only pages whose text layer is thinner than
    #                  pdf_min_page_chars (cheap: most PDFs never OCR)
    #         force -> OCR every page, ignoring any text layer
    #         off   -> text layer only
    # engine: auto  -> `tesseract` if installed (fast, accurate), else the
    #                  vision model; vision/tesseract pin one.
    ocr_mode: str = "auto"
    ocr_engine: str = "auto"
    ocr_model: str = ""          # blank -> vision_model; a dedicated OCR-strong
                                 # VLM (e.g. `ollama pull qwen2.5vl`) does better
    ocr_lang: str = "eng"        # tesseract language(s), e.g. "eng+deu"
    ocr_dpi: int = 300           # render resolution for OCR (tesseract is
                                 # trained at ~300dpi; 200 measurably loses glyphs)
    ocr_vision_max_px: int = 1400  # downscale before a vision model (it resizes anyway)
    ocr_max_pages: int = 40      # per-document OCR budget (power/time guard)
    ocr_timeout: int = 120       # seconds per page, per engine
    pdf_min_page_chars: int = 60   # below this, a page counts as "needs OCR"

    # --- Context management ---
    # summarise oldest turns once history exceeds this fraction of num_ctx
    summarize_at_ratio: float = 0.6
    response_reserve_tokens: int = 1024

    # --- Voice (local, offline speech I/O; all optional, off by default) ---
    # TTS: Kokoro via kokoro-onnx. STT: faster-whisper. Mic: sounddevice.
    # Missing deps/models degrade gracefully (the feature just reports unavailable).
    tts_enabled: bool = False        # speak the agent's replies aloud
    tts_voice: str = "af_heart"      # /say --voices lists them
    tts_speed: float = 1.0           # 0.5–2.0
    tts_lang: str = "en-us"
    tts_model_path: str = ""         # blank -> ~/models/kokoro/kokoro-v1.0.onnx
    tts_voices_path: str = ""        # blank -> ~/models/kokoro/voices-v1.0.bin
    stt_model: str = "small"         # faster-whisper model for /listen (or large-v3-turbo)
    stt_seconds: int = 8             # fixed record window used by the full-screen app

    # --- UI ---
    render_markdown: bool = True
    show_thinking: bool = False
    expand_tools: bool = True     # show command output expanded (verbose) by default

    # --- Knowledge sources ---
    sources: list[str] = field(default_factory=_default_sources)

    # ------------------------------------------------------------------
    @classmethod
    def load(cls) -> "Config":
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text())
            except (json.JSONDecodeError, OSError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            defaults = cls()
            kwargs = {}
            for f in fields(cls):
                if f.name in data:
                    kwargs[f.name] = _coerce(f, data[f.name], getattr(defaults, f.name))
            cfg = cls(**kwargs)
        else:
            cfg = cls()
            cfg.save()
        return cfg

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        os.replace(tmp, CONFIG_PATH)

    # convenience
    @property
    def response_budget_chars(self) -> int:
        # rough token->char factor of ~3.5
        return int((self.num_ctx - self.response_reserve_tokens) * 3.5)

    @property
    def summarize_at_chars(self) -> int:
        return int(self.num_ctx * self.summarize_at_ratio * 3.5)
