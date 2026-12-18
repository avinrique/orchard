"""Interactive REPL: prompt_toolkit input + slash commands, app-like TUI."""

from __future__ import annotations

import html
import os

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style

from .config import HISTORY_FILE
from .llm import OllamaError
from .voice import Voice, clean_for_speech

# (command, argument-hint, one-line description) — powers the /-menu + help
SLASH = [
    ("/help", "", "show commands"),
    ("/tools", "", "list available tools"),
    ("/context", "", "what it knows now (workspace + machine)"),
    ("/model", "<name>", "switch chat model"),
    ("/lite", "", "switch to the small/fast model"),
    ("/sleep", "", "unload the model (save battery)"),
    ("/ingest", "<path>", "add a PDF/doc to the library (OCR-aware)"),
    ("/docs", "(sync|open)", "list ingested documents"),
    ("/recall", "<query>", "search past activity + summarise"),
    ("/summary", "", "summarise recent activity"),
    ("/learn", "<text>", "teach a durable rule"),
    ("/lessons", "", "list learned rules"),
    ("/forget", "<text>", "forget rules containing text"),
    ("/save", "(name)", "save this conversation"),
    ("/resume", "(name)", "restore a conversation"),
    ("/sessions", "", "list saved conversations"),
    ("/reindex", "", "rebuild the knowledge index"),
    ("/say", "(text)", "speak text aloud (or the last reply)"),
    ("/voice", "", "toggle speaking replies aloud"),
    ("/listen", "", "record the mic and transcribe → send"),
    ("/cwd", "(path)", "show / change directory"),
    ("/yolo", "", "auto-run ALL commands"),
    ("/safe", "", "confirm state-changing (default)"),
    ("/run", "", "confirm every command"),
    ("/reset", "", "clear the conversation"),
    ("/clear", "", "clear the screen"),
    ("/exit", "", "quit (Ctrl-D)"),
]

_STYLE = Style.from_dict({
    "prompt": "bold #e8a24a",
    "": "#dfe2ea",
    "bottom-toolbar": "bg:#1b1e29 #a2a7b8 noreverse",
    "bottom-toolbar.on": "bg:#1b1e29 #e8a24a noreverse",
    "bottom-toolbar.dim": "bg:#1b1e29 #6d7386 noreverse",
    "completion-menu": "bg:#1b1e29",
    "completion-menu.completion": "bg:#1b1e29 #cfd3df",
    "completion-menu.completion.current": "bg:#e8a24a #14161f bold",
    "completion-menu.meta.completion": "bg:#20242f #7a8096",
    "completion-menu.meta.completion.current": "bg:#c9832a #14161f",
    "scrollbar.background": "bg:#20242f",
    "scrollbar.button": "bg:#3a3f4d",
})


class SlashCompleter(Completer):
    """Offers the slash-command menu the moment you type '/'."""

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/") or " " in text:
            return  # only complete the command word itself
        for name, arg, desc in SLASH:
            if name.startswith(text):
                meta = f"{arg}  {desc}".strip() if arg else desc
                yield Completion(name, start_position=-len(text),
                                 display=name, display_meta=meta)

_HELP = """[bold]slash commands[/]
  /help              show this help
  /reset             clear the conversation (keep the session)
  /clear             clear the screen
  /reindex           rebuild the knowledge index from your dev setup
  /context           show what the agent knows about this machine
  /tools             list available tools
  /model <name>      switch chat model (e.g. /model qwen2.5:3b)
  /lite              switch to the small/fast model (less RAM & power)
  /sleep             unload the model from memory now (save battery)
  /save (name)       save this conversation
  /resume (name)     restore a saved conversation
  /sessions          list saved conversations
  /ingest <path>     read a PDF/doc into the library (OCR-s scanned pages)
  /docs              list ingested documents · /docs sync · /docs open
  /recall <query>    search your past activity (memory) and summarise it
  /summary           summarise your recent activity
  /learn <text>      teach a durable preference/rule (applied every turn)
  /lessons           list what it has learned · /forget <text> to remove
  /say (text)        speak text aloud (no text = repeat the last reply)
  /voice             toggle speaking the agent's replies aloud (offline TTS)
  /listen            record the mic, transcribe it, and send as your message
  /cwd (path)        show or change the working directory
  /yolo              auto-run ALL commands this session (careful)
  /safe              require confirmation for state-changing commands
  /run               confirm every command
  /exit  /quit       leave (Ctrl-D also works)
"""


class Repl:
    def __init__(self, cfg, llm, rag, agent, ui):
        self.cfg = cfg
        self.llm = llm
        self.rag = rag
        self.agent = agent
        self.ui = ui
        self.voice = Voice(cfg)
        self._last_reply = ""
        self.session = PromptSession(
            history=FileHistory(str(HISTORY_FILE)),
            style=_STYLE,
            completer=SlashCompleter(),
            complete_while_typing=True,
            complete_style=CompleteStyle.COLUMN,
            bottom_toolbar=self._toolbar,
            reserve_space_for_menu=6,
        )

    # -- app-like status bar -------------------------------------------
    def _short_cwd(self) -> str:
        p = self.agent.tool_ctx.cwd
        home = os.path.expanduser("~")
        if p.startswith(home):
            p = "~" + p[len(home):]
        parts = p.split("/")
        if len(parts) > 4:
            p = parts[0] + "/…/" + "/".join(parts[-2:])
        return p

    def _toolbar(self):
        e = html.escape
        AM, DIM = "#e8a24a", "#6d7386"
        model = self.cfg.chat_model
        git = self.agent.ws_brief
        sep = f"  <style fg='{DIM}'>·</style>  "
        bits = [f"<b>{e(model)}</b>", e(self._short_cwd())]
        if git:
            bits.append(f"<style fg='{AM}'>⎇ {e(git)}</style>")
        bits.append(f"run:<style fg='{AM}'>{e(self.cfg.auto_run)}</style>")
        line = sep.join(bits)
        line += (f"  <style fg='{DIM}'>·  type / for commands · Ctrl-D to quit</style>")
        return HTML(" " + line + " ")

    # ------------------------------------------------------------------
    def run(self) -> None:
        self.ui.banner()
        import threading
        threading.Thread(target=self.agent.warmup, daemon=True).start()  # prime cache
        while True:
            try:
                text = self.session.prompt([("class:prompt", "› ")])
            except KeyboardInterrupt:
                continue  # Ctrl-C on an empty prompt: ignore
            except EOFError:
                break  # Ctrl-D: quit
            text = text.strip()
            if not text:
                continue
            if text.startswith("/"):
                try:
                    if self._slash(text):
                        break
                except Exception as e:  # a broken slash command must not kill the REPL
                    self.ui.error(f"{type(e).__name__}: {e}")
                continue
            self._chat(text)
        self.ui.note("bye.")

    # ------------------------------------------------------------------
    def _chat(self, text: str) -> None:
        try:
            reply = self.agent.run_turn(text)
            if reply:
                self._last_reply = reply
                if self.cfg.tts_enabled:
                    self.voice.speak(clean_for_speech(reply))
        except KeyboardInterrupt:
            self.ui.abort()
            self.ui.note("(stopped)")
        except OllamaError as e:
            self.ui.abort()
            self.ui.error(str(e))
        except Exception as e:  # keep the REPL alive
            self.ui.abort()
            self.ui.error(f"{type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    def _slash(self, text: str) -> bool:
        """Handle a slash command. Return True to exit the REPL."""
        parts = text.split()
        cmd, args = parts[0].lower(), parts[1:]

        if cmd in ("/exit", "/quit", "/q"):
            return True
        if cmd == "/help":
            self.ui.console.print(_HELP)
        elif cmd == "/reset":
            self.agent.reset()
            self.ui.info("conversation cleared.")
        elif cmd == "/clear":
            self.ui.console.clear()
        elif cmd == "/reindex":
            self._reindex()
        elif cmd == "/context":
            self.agent.refresh_workspace()
            self.ui.console.print("[cyan]workspace:[/]")
            self.ui.console.print(self.agent.workspace_card)
            self.ui.console.print("[cyan]machine:[/]")
            self.ui.console.print(self.agent.setup_card)
        elif cmd == "/tools":
            for t in self.agent.tools:
                f = t["function"]
                self.ui.console.print(f"  [cyan]{f['name']}[/] — {f['description'][:90]}")
        elif cmd == "/save":
            self._save(args[0] if args else "last")
        elif cmd == "/resume":
            self._resume(args[0] if args else "last")
        elif cmd == "/sessions":
            from . import session
            names = session.list_sessions()
            self.ui.info("saved sessions: " + (", ".join(names) if names else "(none)"))
        elif cmd == "/ingest":
            self._ingest(" ".join(args))
        elif cmd == "/docs":
            self._docs(args)
        elif cmd == "/recall":
            self._recall(" ".join(args))
        elif cmd == "/summary":
            self._summary()
        elif cmd == "/learn":
            self._learn(" ".join(args))
        elif cmd == "/lessons":
            self._lessons()
        elif cmd == "/forget":
            self._forget(" ".join(args))
        elif cmd == "/model":
            if not args:
                self.ui.info(f"chat model: {self.cfg.chat_model}")
            else:
                self._switch_model(args[0])
        elif cmd == "/lite":
            self._switch_model(self.cfg.lite_model)
        elif cmd == "/sleep":
            self.llm.unload(self.cfg.chat_model)
            self.llm.unload(self.cfg.embed_model)
            self.ui.info("unloaded models from memory.")
        elif cmd == "/say":
            self._say(" ".join(args))
        elif cmd == "/voice":
            self._toggle_voice()
        elif cmd == "/listen":
            self._listen()
        elif cmd == "/cwd":
            self._cwd(args[0] if args else None)
        elif cmd == "/yolo":
            self.cfg.auto_run = "all"
            self.ui.warn("auto-run = ALL (every command runs without asking, except catastrophic ones).")
        elif cmd == "/safe":
            self.cfg.auto_run = "readonly"
            self.ui.info("auto-run = readonly (state-changing commands ask first).")
        elif cmd == "/run":
            self.cfg.auto_run = "none"
            self.ui.info("auto-run = none (every command asks first).")
        else:
            self.ui.warn(f"unknown command: {cmd} — try /help")
        return False

    # ------------------------------------------------------------------
    def _ingest(self, raw: str) -> None:
        """/ingest <path> — read a PDF/doc into the searchable library."""
        store = getattr(self.agent, "docs", None)
        if store is None:
            self.ui.warn("the document library is disabled (docs_enabled=false).")
            return
        raw = raw.strip().strip('"').strip("'")
        if not raw:
            inbox = store.ensure_dirs()
            self.ui.info(f"usage: /ingest <path>   ·   or drop files in {inbox} "
                         "and run /docs sync")
            return
        with self.ui.console.status(f"reading {os.path.basename(raw)}…") as st:
            def progress(done, total, note, _st=st):
                _st.update(f"{note or 'page'} {done}/{total}")
            result = store.ingest(raw, progress=progress)
        if result.get("error"):
            self.ui.error(f"{result.get('name', raw)}: {result['error']}")
            return
        if result.get("skipped"):
            self.ui.note(f"{result['name']} is already ingested "
                         f"({result.get('chunks', 0)} chunks).")
            return
        self.ui.info(f"📄 {result['name']} — {result.get('pages', 0)} page(s) → "
                     f"{result.get('chunks', 0)} chunks [{result.get('method', 'text')}]")
        for note in result.get("notes") or []:
            self.ui.warn(note)

    def _docs(self, args: list[str]) -> None:
        """/docs · /docs sync · /docs open"""
        store = getattr(self.agent, "docs", None)
        if store is None:
            self.ui.warn("the document library is disabled (docs_enabled=false).")
            return
        sub = (args[0].lower() if args else "")
        inbox = store.ensure_dirs()
        if sub == "open":
            import subprocess
            try:
                subprocess.run(["open", str(inbox)], timeout=10)
                self.ui.info(f"opened {inbox}")
            except (OSError, subprocess.SubprocessError) as e:
                self.ui.error(f"could not open {inbox}: {e}")
            return
        if sub == "sync":
            with self.ui.console.status(f"scanning {inbox}…") as st:
                def progress(done, total, note, _st=st):
                    _st.update(f"{note or 'page'} {done}/{total}")
                results = store.sync(progress=progress)
            if not results:
                self.ui.note(f"nothing new in {inbox}.")
                return
            for r in results:
                if r.get("error"):
                    self.ui.error(f"{r.get('name', '?')}: {r['error']}")
                else:
                    self.ui.info(f"📄 {r.get('name')} — {r.get('pages', 0)} page(s) → "
                                 f"{r.get('chunks', 0)} chunks "
                                 f"[{r.get('method', 'text')}]")
            return
        entries = store.documents()
        if not entries:
            self.ui.note(f"no documents yet — drop files in {inbox} and run /docs sync, "
                         "or /ingest <path>.")
            return
        self.ui.console.print(f"[bold]documents[/] [dim]({store.count()} chunks)[/]")
        for d in entries:
            self.ui.console.print(f"  [cyan]{d.get('name')}[/] {d.get('pages', 0)}p · "
                                  f"{d.get('chunks', 0)} chunks · "
                                  f"{d.get('method') or 'text'}")
        self.ui.console.print(f"  [dim]inbox: {inbox}[/]")

    # ------------------------------------------------------------------
    def _reindex(self) -> None:
        from . import context as ctxmod
        docs = ctxmod.gather_documents(self.cfg)
        if not docs:
            self.ui.warn("no source documents found to index.")
            return
        with self.ui.console.status(f"embedding {len(docs)} chunks…"):
            try:
                n = self.rag.build(docs)
            except OllamaError as e:
                self.ui.error(f"indexing failed: {e}")
                return
        self.ui.info(f"indexed {n} chunks from your dev setup.")

    def _switch_model(self, name: str) -> None:
        try:
            installed = self.llm.installed_models()
        except OllamaError as e:
            self.ui.error(str(e))
            return
        resolved = self.llm.resolve_model(name, installed)
        if not resolved:
            self.ui.error(f"model '{name}' is not installed. Have: {', '.join(installed)}")
            return
        old = self.cfg.chat_model
        if old and old != resolved:
            self.llm.unload(old)  # free the old model's RAM immediately
        self.cfg.chat_model = resolved
        self.ui.info(f"chat model → {resolved}")

    def _learn(self, text: str) -> None:
        if self.agent.lessons is None:
            self.ui.warn("learning is disabled.")
            return
        if not text.strip():
            self.ui.warn("usage: /learn <preference or rule>")
            return
        if self.agent.lessons.add(text.strip(), source="user"):
            self.ui.info(f"learned: {text.strip()}")
        else:
            self.ui.warn("already knew something like that.")

    def _lessons(self) -> None:
        store = self.agent.lessons
        if store is None:
            self.ui.warn("learning is disabled.")
            return
        lessons = store.all()
        if not lessons:
            self.ui.info("nothing learned yet — teach me with /learn.")
            return
        for l in lessons:
            self.ui.console.print(f"  [dim]{l.get('ts','')}[/] [{l.get('kind','')}] {l['text']}")

    def _forget(self, query: str) -> None:
        store = self.agent.lessons
        if store is None or not query.strip():
            self.ui.warn("usage: /forget <text>")
            return
        n = store.forget(query.strip())
        self.ui.info(f"forgot {n} lesson(s).")

    def _recall(self, query: str) -> None:
        from rich.markdown import Markdown
        mem = self.agent.memory
        if mem is None:
            self.ui.warn("memory is disabled.")
            return
        hits = mem.search(query, k=10) if query.strip() else mem.recent(15)
        if not hits:
            self.ui.warn("nothing in memory matches that yet.")
            return
        for h in hits[:8]:
            user = (h.get("user") or "").strip().replace("\n", " ")
            self.ui.console.print(f"  [dim]{h.get('ts','')}[/] {user[:90]}")
        self.ui.console.print(Markdown(mem.summarize(hits, focus=query or None)))

    def _summary(self) -> None:
        from rich.markdown import Markdown
        mem = self.agent.memory
        if mem is None:
            self.ui.warn("memory is disabled.")
            return
        records = mem.recent(30)
        if not records:
            self.ui.warn("no memory yet.")
            return
        self.ui.console.print(Markdown(mem.summarize(records)))

    def _save(self, name: str) -> None:
        from . import session
        try:
            path = session.save_session(name, self.agent.history, self.agent.summary,
                                        self.cfg.chat_model, self.agent.tool_ctx.cwd)
        except OSError as e:
            self.ui.error(f"could not save: {e}")
            return
        self.ui.info(f"saved session '{name}' ({len(self.agent.history)} messages).")

    def _resume(self, name: str) -> None:
        from . import session
        data = session.load_session(name)
        if data is None:
            self.ui.error(f"no saved session '{name}'. Try /sessions.")
            return
        self.agent.history = data.get("history", [])
        self.agent.summary = data.get("summary", "")
        cwd = data.get("cwd")
        if cwd and os.path.isdir(cwd):
            self.agent.tool_ctx.cwd = cwd
        model = data.get("chat_model")
        if model and model != self.cfg.chat_model:
            try:
                installed = self.llm.installed_models()
            except OllamaError:
                installed = []
            resolved = self.llm.resolve_model(model, installed)
            if resolved:
                self.cfg.chat_model = resolved
            else:
                self.ui.warn(f"saved model '{model}' not installed; "
                             f"keeping {self.cfg.chat_model}.")
        self.ui.info(f"resumed '{name}' ({len(self.agent.history)} messages).")

    # -- voice ---------------------------------------------------------
    def _say(self, text: str) -> None:
        text = text.strip() or self._last_reply
        if not text:
            self.ui.warn("nothing to say yet — pass text or chat first.")
            return
        if not self.voice.speak(clean_for_speech(text)):
            self.ui.warn(self.voice.error or "TTS unavailable.")

    def _toggle_voice(self) -> None:
        self.cfg.tts_enabled = not self.cfg.tts_enabled
        if self.cfg.tts_enabled and not self.voice.tts_available:
            self.cfg.tts_enabled = False
            self.ui.warn(self.voice.error or "TTS unavailable — voice mode not enabled.")
            return
        state = "on" if self.cfg.tts_enabled else "off"
        self.ui.info(f"🔊 speaking replies: {state} (voice: {self.cfg.tts_voice})")

    def _listen(self) -> None:
        if not self.voice.mic_available:
            self.ui.warn(self.voice.error or "mic unavailable — pip install sounddevice.")
            return
        if not self.voice.stt_available:
            self.ui.warn("STT unavailable — pip install faster-whisper.")
            return
        import threading
        stop = threading.Event()
        holder: dict = {}

        def _worker():
            holder["path"] = self.voice.record(seconds=60, stop_event=stop)

        th = threading.Thread(target=_worker)
        th.start()
        try:
            input("  🎤 recording… press Enter to stop ")
        except (EOFError, KeyboardInterrupt):
            pass
        stop.set()
        th.join()
        path = holder.get("path")
        if not path:
            self.ui.warn(f"no audio captured ({self.voice.error or 'check mic permissions'}).")
            return
        with self.ui.console.status("transcribing…"):
            text = self.voice.transcribe(path)
        try:
            os.remove(path)
        except OSError:
            pass
        if not text:
            self.ui.warn(f"heard nothing ({self.voice.error or 'silence?'}).")
            return
        self.ui.info(f"🗣  {text}")
        self._chat(text)

    def _cwd(self, path: str | None) -> None:
        if path is None:
            self.ui.info(self.agent.tool_ctx.cwd)
            return
        target = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(target):
            self.ui.error(f"not a directory: {target}")
            return
        self.agent.tool_ctx.cwd = target
        self.agent.refresh_workspace()
        self.ui.info(f"cwd → {target}")
