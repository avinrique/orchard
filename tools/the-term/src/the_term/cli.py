"""Command-line entry point for the_term (`term`)."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown

from . import context as ctxmod
from .agent import Agent
from .config import Config
from .llm import LLM, OllamaError
from .rag import RagStore
from .ui import UI


def _prepare(cfg: Config, llm: LLM, ui: UI, need_embed: bool = True) -> bool:
    """Ensure the Ollama server is up and required models resolve. Returns ok."""
    try:
        llm.ensure_server(log=ui.note)
    except OllamaError as e:
        ui.error(str(e))
        return False

    try:
        installed = llm.installed_models()
    except OllamaError as e:
        ui.error(str(e))
        return False

    chat = llm.resolve_model(cfg.chat_model, installed)
    if chat is None:
        fb = llm.resolve_model(cfg.fallback_model, installed)
        if fb is None:
            ui.error(
                f"chat model '{cfg.chat_model}' not installed. "
                f"Run: ollama pull {cfg.chat_model.split(':')[0]}"
            )
            ui.note(f"installed models: {', '.join(installed) or '(none)'}")
            return False
        ui.warn(f"'{cfg.chat_model}' missing; falling back to '{fb}'.")
        chat = fb
    cfg.chat_model = chat

    if need_embed:
        emb = llm.resolve_model(cfg.embed_model, installed)
        if emb is None:
            ui.warn(
                f"embedding model '{cfg.embed_model}' not installed — RAG disabled. "
                f"Run: ollama pull {cfg.embed_model.split(':')[0]}"
            )
        else:
            cfg.embed_model = emb
    return True


def _ensure_index(cfg: Config, llm: LLM, rag: RagStore, ui: UI) -> None:
    """Build the knowledge index on first use, or rebuild when it's stale (e.g.
    an upgrade added the command cookbook)."""
    if rag.is_current():
        return
    stale = rag.exists()  # exists but wrong version -> upgraded
    if stale:
        ui.note("knowledge index is out of date — rebuilding…")
    if llm.resolve_model(cfg.embed_model, _safe_installed(llm)) is None:
        return
    docs = ctxmod.gather_documents(cfg)
    if not docs:
        return
    with ui.console.status(f"indexing your dev setup ({len(docs)} chunks)…"):
        try:
            n = rag.build(docs)
        except OllamaError as e:
            ui.warn(f"could not build knowledge index: {e}")
            return
    ui.note(f"indexed {n} chunks from your dev setup.")


def _safe_installed(llm: LLM) -> list[str]:
    try:
        return llm.installed_models()
    except OllamaError:
        return []


# ---------------------------------------------------------------------------
# subcommands
# ---------------------------------------------------------------------------

def cmd_chat(cfg: Config, args) -> int:
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui):
        return 1
    rag = RagStore(cfg, llm)
    _ensure_index(cfg, llm, rag, ui)
    if getattr(args, "classic", False):
        agent = Agent(cfg, llm, rag, ui)
        from .repl import Repl
        try:
            Repl(cfg, llm, rag, agent, ui).run()
        finally:
            # only force-unload in battery mode; otherwise stay warm for repeat use
            if str(cfg.keep_alive) in ("0", "0s"):
                llm.unload(cfg.chat_model)
                llm.unload(cfg.embed_model)
    else:
        from .app import run_app
        run_app(cfg, llm, rag)  # full-screen Textual app (default)
    return 0


def cmd_ask(cfg: Config, args) -> int:
    console = Console()
    ui = UI(cfg, console)
    if args.yolo:
        cfg.auto_run = "all"
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui):
        return 1
    rag = RagStore(cfg, llm)
    _ensure_index(cfg, llm, rag, ui)
    # non-interactive: no confirm callback -> state-changing commands are skipped
    agent = Agent(cfg, llm, rag, ui)
    agent.tool_ctx.confirm = None
    agent.tool_ctx.ask = None  # non-interactive: can't prompt for input
    question = " ".join(args.question).strip()
    if not question:
        ui.error("nothing to ask.")
        return 1
    try:
        agent.run_turn(question)
    except OllamaError as e:
        ui.abort()
        ui.error(str(e))
        return 1
    except KeyboardInterrupt:
        ui.abort()
        return 130
    finally:
        if str(cfg.keep_alive) in ("0", "0s"):
            llm.unload(cfg.chat_model)
            llm.unload(cfg.embed_model)
    return 0


def cmd_run(cfg: Config, args) -> int:
    """Autonomous plan+execute of a single goal (non-interactive)."""
    console = Console()
    ui = UI(cfg, console)
    if args.yolo:
        cfg.auto_run = "all"
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui):
        return 1
    rag = RagStore(cfg, llm)
    _ensure_index(cfg, llm, rag, ui)
    agent = Agent(cfg, llm, rag, ui)
    agent.tool_ctx.confirm = None  # non-interactive: gated steps are skipped
    agent.tool_ctx.ask = None
    goal = " ".join(args.goal).strip()
    if not goal:
        ui.error("nothing to run.")
        return 1
    try:
        agent.run_turn(goal, force_plan=True)
    except OllamaError as e:
        ui.abort()
        ui.error(str(e))
        return 1
    except KeyboardInterrupt:
        ui.abort()
        return 130
    finally:
        if str(cfg.keep_alive) in ("0", "0s"):
            llm.unload(cfg.chat_model)
            llm.unload(cfg.embed_model)
    return 0


def cmd_recall(cfg: Config, args) -> int:
    """Search persistent memory and summarise what's relevant."""
    from .memory import MemoryStore
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui, need_embed=True):
        return 1
    mem = MemoryStore(cfg, llm)
    query = " ".join(args.query).strip()
    hits = mem.search(query, k=10) if query else mem.recent(15)
    if not hits:
        ui.warn("nothing in memory matches that yet.")
        return 0
    ui.info(f"found {len(hits)} relevant moment(s):")
    for h in hits[:8]:
        ts = h.get("ts", "")
        user = (h.get("user") or "").strip().replace("\n", " ")
        console.print(f"  [dim]{ts}[/] {user[:90]}")
    console.print()
    console.print(Markdown(mem.summarize(hits, focus=query or None)))
    if str(cfg.keep_alive) in ("0", "0s"):
        llm.unload(cfg.chat_model); llm.unload(cfg.embed_model)
    return 0


def cmd_summary(cfg: Config, args) -> int:
    """Summarise recent activity from memory."""
    from .memory import MemoryStore
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui, need_embed=True):
        return 1
    mem = MemoryStore(cfg, llm)
    n = args.n or 30
    records = mem.recent(n)
    if not records:
        ui.warn("no memory yet — use the agent a bit and it will remember.")
        return 0
    ui.info(f"summarising the last {len(records)} moment(s) "
            f"(of {mem.count()} total):")
    console.print(Markdown(mem.summarize(records)))
    if str(cfg.keep_alive) in ("0", "0s"):
        llm.unload(cfg.chat_model); llm.unload(cfg.embed_model)
    return 0


def cmd_teach(cfg: Config, args) -> int:
    """Add a durable lesson/preference the agent should apply."""
    from .learning import LessonStore
    console = Console()
    ui = UI(cfg, console)
    store = LessonStore(cfg)
    text = " ".join(args.lesson).strip()
    if not text:
        # no arg -> list current lessons
        lessons = store.all()
        if not lessons:
            ui.warn("nothing learned yet. Try: term teach \"always use ripgrep\"")
            return 0
        console.print(f"[bold]learned ({len(lessons)}):[/]")
        for l in lessons:
            console.print(f"  [dim]{l.get('ts','')}[/] [{l.get('kind','')}] {l['text']}")
        return 0
    if store.add(text, source="user"):
        ui.info(f"learned: {text}")
    else:
        ui.warn("already knew something like that.")
    return 0


def cmd_lessons(cfg: Config, args) -> int:
    from .learning import LessonStore
    console = Console()
    store = LessonStore(cfg)
    if args.forget:
        n = store.forget(args.forget)
        Console().print(f"forgot {n} lesson(s) matching '{args.forget}'.")
        return 0
    lessons = store.all()
    if not lessons:
        UI(cfg, console).warn("nothing learned yet.")
        return 0
    console.print(f"[bold]learned ({len(lessons)}):[/]")
    for l in lessons:
        console.print(f"  [dim]{l.get('ts','')}[/] [{l.get('kind','')}] {l['text']}")
    return 0


def cmd_index(cfg: Config, args) -> int:
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui):
        return 1
    rag = RagStore(cfg, llm)
    docs = ctxmod.gather_documents(cfg)
    if not docs:
        ui.warn("no source documents found. Check `sources` in ~/.the_term/config.json.")
        return 1
    with ui.console.status(f"embedding {len(docs)} chunks…"):
        try:
            n = rag.build(docs)
        except OllamaError as e:
            ui.error(str(e))
            return 1
    ui.info(f"indexed {n} chunks from: {', '.join(cfg.sources)}")
    return 0


def _doc_store(cfg: Config, ui: UI):
    """(store, llm) with the embed model verified — documents need embeddings."""
    from .docs import DocStore
    llm = LLM(cfg)
    if not _prepare(cfg, llm, ui, need_embed=True):
        return None, None
    installed = _safe_installed(llm)
    if llm.resolve_model(cfg.embed_model, installed) is None:
        ui.error(f"the document library needs the embedding model. Run: "
                 f"ollama pull {cfg.embed_model.split(':')[0]}")
        return None, None
    return DocStore(cfg, llm), llm


def _report_ingest(ui: UI, result: dict) -> bool:
    """Print one ingest outcome. Returns True on success."""
    name = result.get("name", "?")
    if result.get("error"):
        ui.error(f"{name}: {result['error']}")
        return False
    if result.get("skipped"):
        ui.note(f"{name} — already ingested ({result.get('chunks', 0)} chunks); "
                "pass --force to redo it")
        return True
    ui.info(f"{name} — {result.get('pages', 0)} page(s) → "
            f"{result.get('chunks', 0)} chunks  [{result.get('method', 'text')}]")
    for note in result.get("notes") or []:
        ui.warn(note)
    return True


def cmd_ingest(cfg: Config, args) -> int:
    """Read PDFs/docs into the searchable library (OCR-ing scanned pages)."""
    from . import pdfread
    console = Console()
    ui = UI(cfg, console)
    store, llm = _doc_store(cfg, ui)
    if store is None:
        return 1
    ok, why = pdfread.available()
    if not ok:
        ui.warn(f"PDF support: {why}")
    inbox = store.ensure_dirs()

    paths = list(args.path)
    if args.copy:
        copied = []
        for raw in paths:
            src = Path(os.path.expanduser(raw))
            if not src.is_file():
                ui.error(f"no such file: {src}")
                continue
            dest = inbox / src.name
            try:
                shutil.copy2(src, dest)
            except OSError as e:
                ui.error(f"could not copy {src}: {e}")
                continue
            copied.append(str(dest))
        if not copied:
            return 1
        ui.note(f"copied into {inbox}")
        paths = copied

    failures = 0
    for raw in paths:
        with ui.console.status(f"reading {Path(raw).name}…") as st:
            def progress(done, total, note, _st=st):
                _st.update(f"{note or 'page'} {done}/{total}")
            result = store.ingest(raw, ocr=args.ocr, pages=args.pages,
                                  force=args.force, progress=progress)
        if not _report_ingest(ui, result):
            failures += 1
    if str(cfg.keep_alive) in ("0", "0s"):
        llm.unload(cfg.embed_model)
    return 1 if failures and failures == len(paths) else 0


def cmd_docs(cfg: Config, args) -> int:
    """List / sync / prune the document library."""
    import subprocess
    from . import pdfread
    console = Console()
    ui = UI(cfg, console)

    if args.path or args.open:
        from .docs import DOCS_DIR
        inbox = DOCS_DIR / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        if args.path:
            console.print(str(inbox))
        if args.open:
            try:
                subprocess.run(["open", str(inbox)], timeout=10)
            except (OSError, subprocess.SubprocessError) as e:
                ui.error(f"could not open {inbox}: {e}")
                return 1
        return 0

    store, llm = _doc_store(cfg, ui)
    if store is None:
        return 1
    inbox = store.ensure_dirs()

    if args.clear:
        n = store.clear()
        ui.info(f"cleared the library ({n} chunks removed). Files in {inbox} are kept.")
        return 0

    if args.remove:
        removed, names = store.remove(args.remove)
        if not names:
            ui.warn(f"no ingested document matches '{args.remove}'.")
            return 1
        ui.info(f"forgot {', '.join(names)} ({removed} chunks).")
        return 0

    if args.reindex:
        docs = store.documents()
        if not docs:
            ui.warn("nothing ingested yet.")
            return 0
        with ui.console.status("re-reading every document…") as st:
            def progress(done, total, note, _st=st):
                _st.update(f"{note or 'page'} {done}/{total}")
            results = store.reindex(ocr=args.ocr, progress=progress)
        for r in results:
            _report_ingest(ui, r)
        return 0

    if args.sync:
        with ui.console.status(f"scanning {inbox}…") as st:
            def progress(done, total, note, _st=st):
                _st.update(f"{note or 'page'} {done}/{total}")
            results = store.sync(ocr=args.ocr, progress=progress)
        if not results:
            ui.note(f"nothing new in {inbox} — drop files there and re-run "
                    "`term docs --sync`.")
            return 0
        for r in results:
            _report_ingest(ui, r)
        return 0

    # default: show the library
    entries = store.documents()
    console.print(f"[bold]document library[/]  [dim]({store.count()} searchable chunks)[/]")
    if not entries:
        console.print("  [dim](empty)[/]")
    for d in entries:
        console.print(f"  [cyan]{d.get('name')}[/]  {d.get('pages', 0)} page(s) · "
                      f"{d.get('chunks', 0)} chunks · {d.get('method') or 'text'} "
                      f"[dim]· {d.get('ts', '')}[/]")
        console.print(f"    [dim]{d.get('path', '')}[/]")
    console.print(f"\n  drop files here: [cyan]{inbox}[/]  "
                  "[dim](then `term docs --sync`)[/]")
    reader_ok, reader_why = pdfread.available()
    engines = pdfread.ocr_engines(cfg) or ["(none)"]
    console.print(f"  pdf reader: {'ok — ' if reader_ok else ''}{reader_why}")
    console.print(f"  ocr: mode={cfg.ocr_mode} · engines={', '.join(engines)} "
                  f"· vision model={cfg.ocr_model or cfg.vision_model}")
    return 0


def cmd_config(cfg: Config, args) -> int:
    console = Console()
    if args.path:
        from .config import CONFIG_PATH
        console.print(str(CONFIG_PATH))
        return 0
    import json
    from dataclasses import asdict
    console.print_json(json.dumps(asdict(cfg)))
    return 0


def cmd_models(cfg: Config, args) -> int:
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    try:
        llm.ensure_server(log=ui.note)
        installed = llm.installed_models()
    except OllamaError as e:
        ui.error(str(e))
        return 1
    console.print("[bold]installed ollama models[/]")
    for m in installed:
        marks = []
        if llm._base(m) == llm._base(cfg.chat_model):
            marks.append("chat")
        if llm._base(m) == llm._base(cfg.embed_model):
            marks.append("embed")
        suffix = f"  [cyan]({', '.join(marks)})[/]" if marks else ""
        console.print(f"  {m}{suffix}")
    return 0


def cmd_doctor(cfg: Config, args) -> int:
    """Report the efficiency/health posture at a glance."""
    import subprocess
    console = Console()
    ui = UI(cfg, console)
    llm = LLM(cfg)
    console.print("[bold cyan]the_term doctor[/]")
    console.print(f"  chat model : {cfg.chat_model}   (lite: {cfg.lite_model})")
    console.print(f"  embed model: {cfg.embed_model}")
    console.print(f"  keep_alive : {cfg.keep_alive}   "
                  f"({'unload each turn' if cfg.keep_alive in ('0', 0) else 'stay warm'})")
    console.print(f"  num_ctx    : {cfg.num_ctx}   num_predict: {cfg.num_predict}   "
                  f"temp: {cfg.temperature}")
    console.print(f"  flash-attn : {cfg.flash_attention}   kv-cache: {cfg.kv_cache_type or 'f16'}")
    console.print("  [dim](env applies to a server the app starts; a pre-existing "
                  "`ollama serve` keeps its own settings)[/]")

    server_up = llm.is_up()
    console.print(f"  server     : {'up' if server_up else 'not running'}")
    if server_up:
        try:
            ps = llm.client.ps()
            loaded = getattr(ps, "models", None) or []
            if loaded:
                console.print("  loaded now :")
                for m in loaded:
                    name = getattr(m, "model", "?")
                    size = getattr(m, "size", 0) or 0
                    vram = getattr(m, "size_vram", 0) or 0
                    console.print(f"    - {name}  {size/1e9:.1f} GB "
                                  f"({vram/1e9:.1f} GB on GPU)")
            else:
                console.print("  loaded now : nothing (memory free)")
        except Exception:
            pass

    from . import pdfread
    reader_ok, reader_why = pdfread.available()
    engines = pdfread.ocr_engines(cfg) or ["(none)"]
    console.print(f"  pdf reader : {'ok — ' if reader_ok else ''}{reader_why}")
    console.print(f"  ocr        : mode={cfg.ocr_mode} · engines={', '.join(engines)} "
                  f"· model={cfg.ocr_model or cfg.vision_model}")
    try:
        from .docs import DocStore
        store = DocStore(cfg, llm)
        console.print(f"  documents  : {len(store.documents())} ingested, "
                      f"{store.count()} chunks   (inbox: {store.inbox})")
    except Exception:
        pass

    try:
        batt = subprocess.run(["pmset", "-g", "batt"], capture_output=True,
                              text=True, timeout=5).stdout.strip().splitlines()
        line = next((l.strip() for l in batt if "%" in l), "")
        if line:
            console.print(f"  battery    : {line}")
    except (OSError, subprocess.SubprocessError):
        pass
    return 0


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="term",
        description="the_term — a local, RAG-aware terminal agent powered by Ollama.",
    )
    sub = p.add_subparsers(dest="command")

    ch = sub.add_parser("chat", help="start the interactive agent (default)")
    ch.add_argument("--classic", action="store_true",
                    help="use the plain scrolling REPL instead of the full-screen app")

    a = sub.add_parser("ask", help="one-shot question (non-interactive)")
    a.add_argument("question", nargs="+", help="the question / instruction")
    a.add_argument("--yolo", action="store_true",
                   help="allow running state-changing commands without confirmation")

    r = sub.add_parser("run", help="autonomously plan + execute a goal")
    r.add_argument("goal", nargs="+", help="the goal to accomplish")
    r.add_argument("--yolo", action="store_true",
                   help="allow running state-changing commands without confirmation")

    rc = sub.add_parser("recall", help="search your past activity and summarise it")
    rc.add_argument("query", nargs="*", help="what to recall (empty = recent)")

    sm = sub.add_parser("summary", help="summarise recent activity from memory")
    sm.add_argument("-n", type=int, default=30, help="how many recent moments (default 30)")

    t = sub.add_parser("teach", help="teach a durable preference/rule (no arg = list)")
    t.add_argument("lesson", nargs="*", help="the rule to remember")

    ls = sub.add_parser("lessons", help="list learned preferences/rules")
    ls.add_argument("--forget", metavar="TEXT", help="forget lessons containing TEXT")

    ing = sub.add_parser("ingest", help="add PDFs/docs to the searchable library (OCR-aware)")
    ing.add_argument("path", nargs="+", help="file(s) to ingest")
    ing.add_argument("--ocr", choices=["auto", "force", "off"],
                     help="OCR policy for scanned pages (default: config ocr_mode)")
    ing.add_argument("--pages", metavar="RANGE",
                     help="only these pages, e.g. '1-20' or '3,7,10-12'")
    ing.add_argument("--force", action="store_true",
                     help="re-ingest even if the file is unchanged")
    ing.add_argument("--copy", action="store_true",
                     help="copy the file into the library inbox first")

    dc = sub.add_parser("docs", help="list / sync / prune the document library")
    dc.add_argument("--sync", action="store_true",
                    help="ingest new or changed files from the inbox folder")
    dc.add_argument("--reindex", action="store_true",
                    help="re-read and re-embed every known document")
    dc.add_argument("--remove", metavar="TEXT", help="forget documents matching TEXT")
    dc.add_argument("--clear", action="store_true", help="forget every document")
    dc.add_argument("--path", action="store_true", help="print the inbox folder path")
    dc.add_argument("--open", action="store_true", help="open the inbox in Finder")
    dc.add_argument("--ocr", choices=["auto", "force", "off"],
                    help="OCR policy used by --sync / --reindex")

    sub.add_parser("index", help="(re)build the dev-setup knowledge index")

    c = sub.add_parser("config", help="show configuration")
    c.add_argument("--path", action="store_true", help="print the config file path")

    sub.add_parser("models", help="list installed ollama models")
    sub.add_parser("doctor", help="show efficiency/health posture (models, RAM, battery)")
    sub.add_parser("version", help="print version")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = Config.load()

    command = args.command or "chat"
    try:
        if command == "chat":
            return cmd_chat(cfg, args)
        if command == "ask":
            return cmd_ask(cfg, args)
        if command == "run":
            return cmd_run(cfg, args)
        if command == "recall":
            return cmd_recall(cfg, args)
        if command == "summary":
            return cmd_summary(cfg, args)
        if command == "teach":
            return cmd_teach(cfg, args)
        if command == "lessons":
            return cmd_lessons(cfg, args)
        if command == "ingest":
            return cmd_ingest(cfg, args)
        if command == "docs":
            return cmd_docs(cfg, args)
        if command == "index":
            return cmd_index(cfg, args)
        if command == "config":
            return cmd_config(cfg, args)
        if command == "models":
            return cmd_models(cfg, args)
        if command == "doctor":
            return cmd_doctor(cfg, args)
        if command == "version":
            from . import __version__
            print(__version__)
            return 0
    except KeyboardInterrupt:
        return 130
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
