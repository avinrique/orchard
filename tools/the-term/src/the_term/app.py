"""Textual full-screen TUI — an app-like interface with mouse support.

Each command the agent runs is a *collapsible* panel: click its title to expand
and see the full output. Assistant replies stream in as markdown. A worker thread
runs the (blocking) agent turn while the UI stays responsive.

Launched by `term` / `term chat`; the classic prompt_toolkit REPL is `--classic`.
"""

from __future__ import annotations

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.suggester import SuggestFromList
from textual.widgets import Button, Collapsible, Header, Input, Static

# slash commands the app understands (name, one-line description)
APP_SLASH = [
    ("/help", "show commands"), ("/tools", "list tools"),
    ("/context", "what it knows"), ("/model", "switch model"),
    ("/lite", "small/fast model"), ("/sleep", "unload model"),
    ("/ingest", "add a PDF/doc (OCR)"), ("/docs", "ingested documents"),
    ("/recall", "search past activity"), ("/summary", "summarise recent"),
    ("/learn", "teach a rule"), ("/lessons", "list rules"),
    ("/yolo", "auto-run all"), ("/safe", "confirm changes"),
    ("/run", "confirm every cmd"),
    ("/say", "speak text / last reply"), ("/voice", "toggle spoken replies"),
    ("/listen", "mic → transcribe → send"),
    ("/reset", "clear conversation"),
    ("/clear", "clear screen"), ("/exit", "quit"),
]

from rich.markdown import Markdown
from rich.text import Text

from . import safety
from .voice import Voice, clean_for_speech


# ---------------------------------------------------------------------------
# confirmation modal
# ---------------------------------------------------------------------------

class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [("y", "yes", "Yes"), ("n", "no", "No"), ("escape", "no", "No")]

    def __init__(self, title: str, body, subtitle: str = "", danger: bool = False):
        super().__init__()
        self._title = title
        self._body = body
        self._subtitle = subtitle
        self._danger = danger

    def compose(self) -> ComposeResult:
        box_cls = "dialog danger" if self._danger else "dialog"
        yield VerticalScroll(
            Static(self._title, classes="dlg-title"),
            Static(self._body, classes="dlg-body"),
            Static(self._subtitle, classes="dlg-sub"),
            Horizontal(
                Button("Run  (y)", id="yes", variant="error" if self._danger else "warning"),
                Button("Cancel  (n)", id="no"),
                classes="btns",
            ),
            classes=box_cls, id="dialog",
        )

    def on_mount(self) -> None:
        self.query_one("#dialog").border_title = "confirm"

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class AskScreen(ModalScreen[str]):
    """A modal that asks the user a question and returns their typed answer."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, question: str):
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        yield VerticalScroll(
            Static(self._question, classes="dlg-title"),
            Input(placeholder="type your answer and press Enter…", id="answer"),
            classes="dialog", id="dialog",
        )

    def on_mount(self) -> None:
        self.query_one("#dialog").border_title = "input needed"
        self.query_one("#answer", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss("")


# ---------------------------------------------------------------------------
# the app
# ---------------------------------------------------------------------------

class TermApp(App):
    CSS = """
    Screen { background: #14161f; }
    #tasks { height: auto; max-height: 40%; margin: 1 1 0 1; padding: 0 1;
             border: round #2c3140; background: #171a23; color: #dfe2ea; }
    #tasks.hidden { display: none; }
    #log { height: 1fr; padding: 1 2; align: left bottom; scrollbar-color: #3a3f4d #14161f; }
    #slashmenu { height: auto; max-height: 2; background: #171a23; padding: 0 2; }
    #slashmenu.hidden { display: none; }
    #statusbar { height: 1; background: #1b1e29; color: #a2a7b8; padding: 0 1; }
    #prompt { height: 3; margin: 0 1 1 1; border: round #2c3140; background: #1b1e29; }
    #prompt:focus { border: round #e8a24a; }
    .user { color: #e8a24a; text-style: bold; margin: 1 0 0 0; }
    .assistant { margin: 0 0 1 0; color: #dfe2ea; }
    .note { color: #6d7386; }
    .warn { color: #d9963a; }
    .err  { color: #d76257; text-style: bold; }
    .plan { color: #54b6a9; border: round #2c3140; padding: 0 1; margin: 1 0; }
    .step { color: #54b6a9; }
    .stepdone { color: #5bb37e; }
    Collapsible { border: round #2c3140; background: #171a23; margin: 1 0; padding: 0 1; }
    Collapsible > CollapsibleTitle { color: #87c9bf; }
    Collapsible.err > CollapsibleTitle { color: #d76257; }
    .cmdout { color: #cfd3df; }
    ConfirmScreen, AskScreen { align: center middle; background: #0b0c11 70%; }
    AskScreen #answer { margin-top: 1; }
    #dialog { width: 76; max-width: 90%; height: auto; max-height: 80%; padding: 1 2;
              background: #1b1e29; border: round #d9963a; }
    #dialog.danger { border: round #d76257; }
    .dlg-title { text-style: bold; color: #e8a24a; }
    .dialog.danger .dlg-title { color: #d76257; }
    .dlg-body { color: #dfe2ea; margin: 1 0; }
    .dlg-sub { color: #6d7386; }
    .btns { height: auto; margin: 1 0 0 0; }
    .btn { padding: 0 2; margin: 0 2 0 0; background: #20242f; color: #dfe2ea; }
    .btn.yes { color: #5bb37e; }
    .btn.no  { color: #a2a7b8; }
    """

    BINDINGS = [
        ("ctrl+c", "quit", "quit"),
        ("ctrl+l", "clear_log", "clear"),
        ("ctrl+y", "copy_answer", "copy reply"),
        ("ctrl+b", "copy_command", "copy last cmd"),
    ]

    def __init__(self, cfg, llm, rag):
        super().__init__()
        self.cfg = cfg
        self.llm = llm
        self.rag = rag
        self.agent = None          # set by run_app()
        self.voice = Voice(cfg)
        self._assistant = None     # current streaming Static
        self._abuf = ""
        self._last_render = 0
        self._busy = False
        self._last_answer = ""     # for ctrl+y copy
        self._last_command = ""    # for ctrl+b copy

    # -- layout --------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="tasks", classes="hidden")
        yield VerticalScroll(id="log")
        yield Static(id="slashmenu", classes="hidden")
        yield Static(id="statusbar")
        yield Input(placeholder="Ask, or type / for commands…", id="prompt",
                    suggester=SuggestFromList([c for c, _ in APP_SLASH],
                                              case_sensitive=False))

    def on_input_changed(self, event: Input.Changed) -> None:
        """Show a live menu of matching slash commands as you type '/'."""
        menu = self.query_one("#slashmenu", Static)
        text = event.value
        if text.startswith("/") and " " not in text:
            matches = [(c, d) for c, d in APP_SLASH if c.startswith(text.lower())]
            if matches:
                menu.update(Text.from_markup("  ".join(
                    f"[#e8a24a]{c}[/][#6d7386] {d}[/]" for c, d in matches[:6])))
                menu.remove_class("hidden")
                return
        menu.add_class("hidden")
        menu.update("")

    # -- live task list (pinned, persists while a task runs) -----------
    def update_tasks(self, tasks: list[dict]) -> None:
        w = self.query_one("#tasks", Static)
        if not tasks:
            w.add_class("hidden"); w.update(""); return
        icon = {"pending": ("#6d7386", "○"), "running": ("#e8a24a", "▶"),
                "done": ("#5bb37e", "✓"), "failed": ("#d76257", "✗")}
        done = sum(1 for t in tasks if t["status"] == "done")
        lines = [f"[b]tasks[/]  [#6d7386]{done}/{len(tasks)} done[/]"]
        for t in tasks:
            col, ic = icon.get(t["status"], ("#dfe2ea", "•"))
            lines.append(f"[{col}]{ic} {t['text']}[/]")
        w.update(Text.from_markup("\n".join(lines)))
        w.remove_class("hidden")

    async def ask_user_screen(self, question: str) -> str:
        return await self.push_screen_wait(AskScreen(question))

    def on_mount(self) -> None:
        self.title = "the_term"
        self._refresh_status()
        self._welcome()
        self.query_one("#prompt", Input).focus()
        self._warmup()  # load the model + prime the cache while the user reads

    @work(thread=True)
    def _warmup(self) -> None:
        if self.agent is None:
            return
        self.call_from_thread(self._refresh_status, "warming up the model…")
        self.agent.warmup()
        self.call_from_thread(self._refresh_status)

    def _welcome(self) -> None:
        self._mount(Static(Text.from_markup(
            "[bold #e8a24a]the_term[/]  — type / for commands · click a panel to expand · "
            "[dim]Ctrl-Y copy reply · Ctrl-B copy cmd · Ctrl-L clear · Ctrl-C quit · "
            "⌥-drag to select text[/]"), classes="note"))

    # -- helpers -------------------------------------------------------
    def _log(self) -> VerticalScroll:
        return self.query_one("#log", VerticalScroll)

    def _mount(self, widget) -> None:
        self._log().mount(widget)
        self._log().scroll_end(animate=False)

    def _short_cwd(self) -> str:
        import os
        p = self.agent.tool_ctx.cwd if self.agent else os.getcwd()
        home = os.path.expanduser("~")
        if p.startswith(home):
            p = "~" + p[len(home):]
        return p

    def _refresh_status(self, activity: str | None = None) -> None:
        if activity:
            self.query_one("#statusbar", Static).update(
                Text.from_markup(f"[#e8a24a]⠿ {activity}[/]"))
            return
        git = getattr(self.agent, "ws_brief", "") if self.agent else ""
        gitpart = f"  ·  ⎇ {git}" if git else ""
        tok = ""
        if self.agent and (self.agent.ctx_tokens or self.agent.out_tokens):
            tok = (f"  ·  [#54b6a9]ctx {self.agent.ctx_tokens} tok · "
                   f"out {self.agent.out_tokens}[/]")
        self.query_one("#statusbar", Static).update(Text.from_markup(
            f"[#a2a7b8]{self.cfg.chat_model}[/]  ·  {self._short_cwd()}{gitpart}"
            f"  ·  run:[#e8a24a]{self.cfg.auto_run}[/]{tok}"))

    # -- widget builders (called on the UI thread) ---------------------
    def add_user(self, text: str) -> None:
        self._mount(Static(Text(f"› {text}"), classes="user"))

    def start_assistant(self) -> None:
        self._abuf = ""
        self._last_render = 0
        self._assistant = Static("", classes="assistant")
        self._mount(self._assistant)

    def stream_assistant(self, delta: str) -> None:
        if self._assistant is None:
            self.start_assistant()
        self._abuf += delta
        if delta.endswith("\n") or (len(self._abuf) - self._last_render) >= 24:
            self._assistant.update(Markdown(self._abuf))
            self._last_render = len(self._abuf)
            self._log().scroll_end(animate=False)

    def end_assistant(self) -> None:
        if self._assistant is not None and self._abuf.strip():
            self._assistant.update(Markdown(self._abuf))
        elif self._assistant is not None:
            self._assistant.remove()
        self._assistant = None
        self._log().scroll_end(animate=False)

    def add_tool(self, command: str, output: str, exit_code: int) -> None:
        self._last_command = command
        n = len(output.splitlines())
        ok = exit_code == 0
        mark = "✓" if ok else f"✗ exit {exit_code}"
        title = f"$ {command}   {mark} · {n} line{'s' if n != 1 else ''}"
        coll = Collapsible(Static(Text(output), classes="cmdout"), title=title,
                           collapsed=not getattr(self.cfg, "expand_tools", True))
        if not ok:
            coll.add_class("err")
        self._mount(coll)

    def add_note(self, text: str, cls: str = "note") -> None:
        self._mount(Static(Text.from_markup(text), classes=cls))

    def add_plan(self, steps: list[str]) -> None:
        body = "plan\n" + "\n".join(f"  {i+1}. {s}" for i, s in enumerate(steps))
        self._mount(Static(body, classes="plan"))

    async def confirm(self, title: str, body, subtitle: str, danger: bool) -> bool:
        return bool(await self.push_screen_wait(
            ConfirmScreen(title, body, subtitle, danger)))

    # -- input / worker ------------------------------------------------
    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        self.query_one("#prompt", Input).value = ""
        if not text or self._busy:
            return
        if text.startswith("/"):
            self._slash(text)
            return
        self.add_user(text)
        self._set_busy(True)
        self._refresh_status("thinking…")  # immediate feedback (esp. first cold load)
        self._run_turn(text)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.query_one("#prompt", Input).disabled = busy
        if not busy:
            self._refresh_status()
            self.query_one("#prompt", Input).focus()

    @work(thread=True, exclusive=True)
    def _run_turn(self, text: str) -> None:
        try:
            self._last_answer = self.agent.run_turn(text) or ""
            if self._last_answer and self.cfg.tts_enabled:
                self.voice.speak(clean_for_speech(self._last_answer))
        except Exception as e:
            self.call_from_thread(self.add_note, f"error: {e}", "err")
        self.call_from_thread(self._refresh_status)
        self.call_from_thread(self._set_busy, False)

    # -- slash commands ------------------------------------------------
    def _slash(self, text: str) -> None:
        parts = text.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("/exit", "/quit", "/q"):
            self.exit()
        elif cmd == "/clear":
            self.action_clear_log()
        elif cmd == "/reset":
            self.agent.reset()
            self.add_note("conversation cleared.")
        elif cmd == "/yolo":
            self.cfg.auto_run = "all"; self._refresh_status(); self.add_note("auto-run: ALL", "warn")
        elif cmd == "/safe":
            self.cfg.auto_run = "readonly"; self._refresh_status(); self.add_note("auto-run: readonly")
        elif cmd == "/run":
            self.cfg.auto_run = "none"; self._refresh_status(); self.add_note("auto-run: confirm every command")
        elif cmd == "/lite":
            self._switch_model(self.cfg.lite_model)
        elif cmd == "/model":
            if args:
                self._switch_model(args[0])
            else:
                self.add_note(f"chat model: {self.cfg.chat_model}")
        elif cmd == "/sleep":
            self.llm.unload(self.cfg.chat_model); self.llm.unload(self.cfg.embed_model)
            self.add_note("unloaded models from memory.")
        elif cmd == "/context":
            self.agent.refresh_workspace()
            self.add_note(self.agent.workspace_card + "\n" + self.agent.setup_card)
        elif cmd == "/tools":
            self.add_note("\n".join(f"• {t['function']['name']}" for t in self.agent.tools))
        elif cmd == "/lessons":
            ls = self.agent.lessons.all() if self.agent.lessons else []
            self.add_note("\n".join(f"• {l['text']}" for l in ls) or "nothing learned yet.")
        elif cmd == "/learn":
            if args and self.agent.lessons:
                self.agent.lessons.add(" ".join(args), source="user")
                self.add_note(f"📌 learned: {' '.join(args)}")
        elif cmd == "/say":
            self._say(" ".join(args))
        elif cmd == "/voice":
            self._toggle_voice()
        elif cmd == "/listen":
            self._listen()
        elif cmd == "/ingest":
            raw = " ".join(args).strip().strip('"').strip("'")
            store = getattr(self.agent, "docs", None)
            if store is None:
                self.add_note("the document library is disabled.", "warn")
            elif not raw:
                self.add_note(f"usage: /ingest <path> — or drop files in "
                              f"{store.ensure_dirs()} and run /docs sync")
            else:
                self._set_busy(True)
                self.add_note(f"📄 reading {raw}…")
                self._run_docs("ingest", raw)
        elif cmd == "/docs":
            sub = (args[0].lower() if args else "")
            store = getattr(self.agent, "docs", None)
            if store is None:
                self.add_note("the document library is disabled.", "warn")
            elif sub == "sync":
                self._set_busy(True)
                self.add_note("📄 syncing the inbox…")
                self._run_docs("sync", "")
            elif sub == "open":
                import subprocess
                inbox = store.ensure_dirs()
                try:
                    subprocess.run(["open", str(inbox)], timeout=10)
                    self.add_note(f"opened {inbox}")
                except Exception as e:
                    self.add_note(f"could not open {inbox}: {e}", "err")
            else:
                entries = store.documents()
                if not entries:
                    self.add_note(f"no documents yet — drop files in "
                                  f"{store.ensure_dirs()} and run /docs sync, "
                                  "or /ingest <path>.")
                else:
                    self.add_note(
                        f"📄 {len(entries)} document(s), {store.count()} chunks\n"
                        + "\n".join(
                            f"• {d.get('name')} — {d.get('pages', 0)}p · "
                            f"{d.get('chunks', 0)} chunks · {d.get('method') or 'text'}"
                            for d in entries)
                        + f"\ninbox: {store.ensure_dirs()}")
        elif cmd in ("/recall", "/summary"):
            self._set_busy(True)
            self._run_memory(cmd, " ".join(args))
        elif cmd == "/help":
            self.add_note(_SLASH_HELP)
        else:
            self.add_note(f"unknown command: {cmd} — /help", "warn")

    def _switch_model(self, name: str) -> None:
        try:
            installed = self.llm.installed_models()
        except Exception as e:
            self.add_note(f"error: {e}", "err"); return
        resolved = self.llm.resolve_model(name, installed)
        if not resolved:
            self.add_note(f"'{name}' not installed. Have: {', '.join(installed)}", "warn"); return
        if self.cfg.chat_model != resolved:
            self.llm.unload(self.cfg.chat_model)
        self.cfg.chat_model = resolved
        self._refresh_status()
        self.add_note(f"chat model → {resolved}")

    @work(thread=True, exclusive=True)
    def _run_docs(self, which: str, raw: str) -> None:
        """Ingest / sync in a worker — OCR and embedding both block for a while."""
        store = getattr(self.agent, "docs", None)

        def progress(done, total, note):
            self._t_status(f"{note or 'page'} {done}/{total}")

        try:
            results = ([store.ingest(raw, progress=progress)] if which == "ingest"
                       else store.sync(progress=progress))
        except Exception as e:
            results = [{"name": raw or "inbox", "error": str(e)}]
        if not results:
            self.call_from_thread(self.add_note, "nothing new in the inbox.")
        for r in results:
            if r.get("error"):
                self.call_from_thread(self.add_note,
                                      f"📄 {r.get('name', '?')}: {r['error']}", "err")
            elif r.get("skipped"):
                self.call_from_thread(self.add_note,
                                      f"📄 {r.get('name')} is already ingested "
                                      f"({r.get('chunks', 0)} chunks).")
            else:
                self.call_from_thread(
                    self.add_note,
                    f"📄 {r.get('name')} — {r.get('pages', 0)} page(s) → "
                    f"{r.get('chunks', 0)} chunks [{r.get('method', 'text')}]")
                for note in r.get("notes") or []:
                    self.call_from_thread(self.add_note, note, "warn")
        self.call_from_thread(self._set_busy, False)

    def _t_status(self, text: str) -> None:
        try:
            self.call_from_thread(self._refresh_status, text)
        except Exception:
            pass

    @work(thread=True, exclusive=True)
    def _run_memory(self, which: str, query: str) -> None:
        mem = getattr(self.agent, "memory", None)
        if mem is None:
            self.call_from_thread(self.add_note, "memory disabled.", "warn")
        else:
            recs = mem.search(query, k=10) if (which == "/recall" and query) else mem.recent(30)
            summary = mem.summarize(recs, focus=query or None) if recs else "nothing in memory yet."
            self.call_from_thread(self.add_note, summary)
        self.call_from_thread(self._set_busy, False)

    # -- voice ---------------------------------------------------------
    def _say(self, text: str) -> None:
        text = text.strip() or self._last_answer
        if not text:
            self.add_note("nothing to say yet — pass text or chat first.", "warn")
            return
        if not self.voice.speak(clean_for_speech(text)):
            self.add_note(self.voice.error or "TTS unavailable.", "warn")

    def _toggle_voice(self) -> None:
        self.cfg.tts_enabled = not self.cfg.tts_enabled
        if self.cfg.tts_enabled and not self.voice.tts_available:
            self.cfg.tts_enabled = False
            self.add_note(self.voice.error or "TTS unavailable.", "warn")
            return
        state = "on" if self.cfg.tts_enabled else "off"
        self.add_note(f"🔊 speaking replies: {state} (voice: {self.cfg.tts_voice})")

    def _listen(self) -> None:
        if not self.voice.mic_available:
            self.add_note(self.voice.error or "mic unavailable — pip install sounddevice.", "warn")
            return
        if not self.voice.stt_available:
            self.add_note("STT unavailable — pip install faster-whisper.", "warn")
            return
        secs = getattr(self.cfg, "stt_seconds", 8)
        self._set_busy(True)
        self.add_note(f"🎤 listening for {secs}s… speak now.")
        self._run_listen(secs)

    @work(thread=True, exclusive=True)
    def _run_listen(self, seconds: int) -> None:
        text = self.voice.listen(seconds=seconds)
        if not text:
            self.call_from_thread(self._set_busy, False)
            self.call_from_thread(
                self.add_note, f"heard nothing ({self.voice.error or 'silence?'}).", "warn")
            return
        self.call_from_thread(self._after_transcript, text)

    def _after_transcript(self, text: str) -> None:
        """Runs on the UI thread once the listen worker has finished."""
        self.add_note(f"🗣  {text}")
        self.add_user(text)
        self._refresh_status("thinking…")
        # defer so the (exclusive) listen worker fully exits before the turn worker starts
        self.set_timer(0.05, lambda: self._run_turn(text))

    def action_clear_log(self) -> None:
        for child in list(self._log().children):
            child.remove()
        self._welcome()

    def _copy(self, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        ok = False
        try:
            self.copy_to_clipboard(text)  # OSC-52 (works in iTerm/Terminal)
            ok = True
        except Exception:
            pass
        try:
            import subprocess
            subprocess.run(["pbcopy"], input=text.encode(), timeout=5)  # macOS
            ok = True
        except Exception:
            pass
        return ok

    def action_copy_answer(self) -> None:
        if self._copy(self._last_answer):
            self.add_note("📋 copied the reply to your clipboard")
        else:
            self.add_note("nothing to copy yet", "warn")

    def action_copy_command(self) -> None:
        if self._copy(self._last_command):
            self.add_note(f"📋 copied: {self._last_command}")
        else:
            self.add_note("no command to copy yet", "warn")


_SLASH_HELP = (
    "commands:  /model /lite /sleep · /ingest <path> /docs [sync|open] · "
    "/recall /summary · /learn /lessons · /context /tools · /say /voice /listen · "
    "/yolo /safe /run · /reset /clear /exit"
)


# ---------------------------------------------------------------------------
# adapter: the interface the Agent calls (marshals to the UI thread)
# ---------------------------------------------------------------------------

class TextualUI:
    """Implements the same surface as ui.UI, but drives Textual widgets. Every
    method is called from the agent's worker thread, so it marshals onto the
    UI thread with ``call_from_thread``."""

    def __init__(self, app: "TermApp"):
        self.app = app

    def _t(self, fn, *args):
        try:
            return self.app.call_from_thread(fn, *args)
        except Exception:
            return None

    # streaming
    def begin_assistant(self):
        self._t(self.app.start_assistant)

    def on_content(self, delta: str):
        self._t(self.app.stream_assistant, delta)

    def on_thinking(self, delta: str):
        pass

    def end_assistant(self, had_tool_calls: bool = False):
        self._t(self.app.end_assistant)

    def abort(self):
        self._t(self.app.end_assistant)

    # notes / status
    def note(self, text: str):
        self._t(self.app.add_note, text, "note")

    def info(self, text: str):
        self._t(self.app.add_note, text, "note")

    def warn(self, text: str):
        self._t(self.app.add_note, text, "warn")

    def error(self, text: str):
        self._t(self.app.add_note, f"error: {text}", "err")

    def spin(self, message: str):
        self._t(self.app._refresh_status, message)

    def stop_spin(self):
        self._t(self.app._refresh_status)

    # task list (pinned, live)
    def tasks_update(self, tasks):
        self._t(self.app.update_tasks, [dict(t) for t in tasks])

    # live token counter in the status bar
    def tokens_update(self, ctx_tokens, out_tokens):
        self._t(self.app._refresh_status)

    def show_plan(self, steps):
        pass  # superseded by the pinned task list

    def step_start(self, i, total, step):
        pass

    def step_done(self, i, total, step):
        pass

    # ask the user for input (blocks the worker until they answer)
    def ask(self, question: str) -> str:
        return self._t(self.app.ask_user_screen, question) or ""

    # tool events
    def tool_event(self, event: str, data: dict):
        a = self.app
        if event == "command_proposed":
            if data.get("auto"):
                self._t(a._refresh_status, f"running: {data['command'][:48]}")
        elif event == "command_result":
            self._t(a.add_tool, data["command"], data["output"], data.get("exit", 0))
        elif event == "command_skipped":
            self._t(a.add_note, f"skipped: {data['command']}", "warn")
        elif event == "knowledge_search":
            self._t(a.add_note, f"🔎 knowledge: “{data['query']}” → {data['hits']} hit(s)")
        elif event == "memory_search":
            self._t(a.add_note, f"🧠 memory: “{data['query']}” → {data['hits']} match(es)")
        elif event == "docs_search":
            where = f" in {data['document']}" if data.get("document") else ""
            self._t(a.add_note,
                    f"📄 documents: “{data['query']}”{where} → {data['hits']} passage(s)")
        elif event == "docs_ingest_start":
            self._t(a.add_note, f"📄 ingesting {data['path']}…")
        elif event == "docs_progress":
            self._t(a._refresh_status,
                    f"{data.get('note') or 'reading'} "
                    f"({data.get('done', 0)}/{data.get('total', 0)})")
        elif event == "docs_ingest_done":
            if data.get("error"):
                self._t(a.add_note, f"📄 {data.get('name', '?')}: {data['error']}", "err")
            elif not data.get("skipped"):
                self._t(a.add_note,
                        f"📄 ingested {data.get('name')} ({data.get('pages', 0)} page(s) "
                        f"→ {data.get('chunks', 0)} chunks · {data.get('method', 'text')})")
        elif event == "write_done":
            self._t(a.add_note, f"✎ wrote {data['path']} ({data['bytes']} bytes)")
        elif event == "write_skipped":
            self._t(a.add_note, f"skipped write: {data['path']}", "warn")
        elif event == "vision":
            self._t(a._refresh_status, "loading vision model…")
        elif event == "web_search":
            self._t(a.add_note, f"🌐 searching the web: “{data['query']}”")
        elif event == "fetch_url":
            self._t(a.add_note, f"🌐 fetching {data['url']}")
        elif event == "remember":
            if data.get("added"):
                self._t(a.add_note, f"📌 learned: {data['fact']}")
        elif event == "ask":
            self._t(a.add_note, f"❓ {data['question']}", "step")

    # confirms (async on the UI thread; call_from_thread awaits the result)
    def confirm_command(self, command: str, level: str, reason: str) -> bool:
        return bool(self._t(self.app.confirm, f"Run this command? ({level})",
                            command, reason, level == safety.DANGER))

    def confirm_write(self, path: str, old: str, new: str) -> bool:
        import difflib
        diff = "\n".join(list(difflib.unified_diff(
            old.splitlines(), new.splitlines(), lineterm=""))[:60])
        body = diff or f"(new file, {len(new)} bytes)"
        return bool(self._t(self.app.confirm, f"Write file?", body, path, False))

    def banner(self):
        pass


def run_app(cfg, llm, rag) -> None:
    """Build the agent on the Textual UI and run the full-screen app."""
    from .agent import Agent
    app = TermApp(cfg, llm, rag)
    ui = TextualUI(app)
    app.agent = Agent(cfg, llm, rag, ui)
    try:
        app.run()
    finally:
        if str(cfg.keep_alive) in ("0", "0s"):
            llm.unload(cfg.chat_model)
            llm.unload(cfg.embed_model)
