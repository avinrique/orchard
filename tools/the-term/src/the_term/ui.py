"""Terminal rendering with `rich`: streaming answers, tool panels, prompts."""

from __future__ import annotations

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

from . import safety

_LEVEL_STYLE = {
    safety.READONLY: ("green", "read-only"),
    safety.MUTATING: ("yellow", "changes state"),
    safety.DANGER: ("bold red", "DANGEROUS"),
}


class UI:
    def __init__(self, cfg, console: Console | None = None):
        self.cfg = cfg
        self.console = console or Console()
        self._live: Live | None = None
        self._status = None            # rich Status spinner (thinking / running)
        self._buf = ""
        self._last_render = 0
        self._thinking_open = False
        self._task_prev: dict = {}

    # -- live activity spinner -----------------------------------------
    def _stop_status(self) -> None:
        if self._status is not None:
            try:
                self._status.stop()
            except Exception:
                pass
            self._status = None

    def spin(self, message: str) -> None:
        """Show an animated spinner with a message (during non-streaming waits)."""
        if self._live is not None:
            return  # already streaming; don't overlay a second live region
        self._stop_status()
        try:
            self._status = self.console.status(f"[dim]{message}[/]", spinner="dots")
            self._status.start()
        except Exception:
            self._status = None

    def stop_spin(self) -> None:
        self._stop_status()

    # -- banners / notes ------------------------------------------------
    def banner(self) -> None:
        self.console.print(
            Panel.fit(
                Text.from_markup(
                    "[bold cyan]the_term[/]  ·  local terminal agent\n"
                    f"[dim]model[/] [white]{self.cfg.chat_model}[/]   "
                    f"[dim]rag[/] [white]{self.cfg.embed_model}[/]   "
                    f"[dim]auto-run[/] [white]{self.cfg.auto_run}[/]\n"
                    "[dim]/help for commands · Ctrl-C stops a reply · Ctrl-D quits[/]"
                ),
                border_style="cyan",
            )
        )

    def note(self, text: str) -> None:
        self._stop_status()
        self.console.print(f"[dim]{text}[/]")

    # -- ask the user (mid-task input) ---------------------------------
    def ask(self, question: str) -> str:
        self._stop_status()
        self.console.print(f"[bold cyan]? {question}[/]")
        try:
            return self.console.input("[bold]› [/]").strip()
        except (EOFError, KeyboardInterrupt):
            self.console.print()
            return ""

    # -- live task list (done / pending) -------------------------------
    def tasks_update(self, tasks: list[dict]) -> None:
        self._stop_status()
        if tasks and not self._task_prev:
            self.console.print("[cyan]tasks:[/]")
            for t in tasks:
                self.console.print(f"  [dim]○ {t['text']}[/]")
        else:
            icon = {"running": ("cyan", "▶"), "done": ("green", "✓"),
                    "failed": ("red", "✗")}
            for t in tasks:
                if self._task_prev.get(t["text"]) != t["status"] and t["status"] in icon:
                    col, ic = icon[t["status"]]
                    self.console.print(f"[{col}]{ic} {t['text']}[/]")
        self._task_prev = {t["text"]: t["status"] for t in tasks} if tasks else {}

    # -- plan checklist -------------------------------------------------
    def show_plan(self, steps: list[str]) -> None:
        self._stop_status()
        body = "\n".join(f"  [dim]{i + 1}.[/] {s}" for i, s in enumerate(steps))
        self.console.print(
            Panel(Text.from_markup(body), title="[cyan]plan[/]", title_align="left",
                  border_style="cyan", padding=(0, 1))
        )

    def step_start(self, i: int, total: int, step: str) -> None:
        self._stop_status()
        self.console.print(f"[cyan]▶ step {i + 1}/{total}:[/] {step}")

    def step_done(self, i: int, total: int, step: str) -> None:
        self._stop_status()
        self.console.print(f"[green]✓ step {i + 1}/{total} done[/]")

    def info(self, text: str) -> None:
        self._stop_status()
        self.console.print(f"[cyan]{text}[/]")

    def warn(self, text: str) -> None:
        self._stop_status()
        self.console.print(f"[yellow]{text}[/]")

    def error(self, text: str) -> None:
        self._stop_status()
        self.console.print(f"[bold red]error:[/] {text}")

    # -- streaming assistant output ------------------------------------
    def begin_assistant(self) -> None:
        self._buf = ""
        self._last_render = 0
        self._end_thinking()
        self.spin("thinking…")

    def on_content(self, delta: str) -> None:
        self._stop_status()   # first token arrived — drop the spinner
        self._end_thinking()
        self._buf += delta
        if not self.cfg.render_markdown:
            self.console.print(delta, end="", soft_wrap=True)
            return
        if self._live is None:
            self._live = Live(console=self.console, auto_refresh=False,
                              vertical_overflow="visible")
            self._live.start()
        # throttle full markdown re-render to newline / ~24-char steps
        if delta.endswith("\n") or (len(self._buf) - self._last_render) >= 24:
            self._live.update(Markdown(self._buf))
            self._live.refresh()
            self._last_render = len(self._buf)

    def on_thinking(self, delta: str) -> None:
        if not self._thinking_open:
            self.console.print("[dim italic]thinking…[/]", end=" ")
            self._thinking_open = True
        self.console.print(f"[dim italic]{delta}[/]", end="")

    def _end_thinking(self) -> None:
        if self._thinking_open:
            self.console.print()
            self._thinking_open = False

    def abort(self) -> None:
        """Tear down any live region after an interrupt/error mid-stream."""
        self._stop_status()
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
            self._live = None
            self.console.print()
        self._end_thinking()
        self._buf = ""

    def end_assistant(self, had_tool_calls: bool = False) -> None:
        self._stop_status()
        if self._live is not None:
            self._live.update(Markdown(self._buf))
            self._live.refresh()
            self._live.stop()
            self._live = None
            self.console.print()
        elif self.cfg.render_markdown and self._buf.strip():
            # markdown mode but never went live (short output) -> render once
            self.console.print(Markdown(self._buf))
        elif not self.cfg.render_markdown and self._buf:
            self.console.print()
        self._buf = ""

    # -- tool events ----------------------------------------------------
    def tool_event(self, event: str, data: dict) -> None:
        self._stop_status()   # clear any spinner before printing tool output
        if event == "command_proposed":
            if data.get("auto"):
                self.console.print(f"[dim]$ {data['command']}[/]")
                self.spin("running…")
        elif event == "command_result":
            self._render_output(data)
        elif event == "command_skipped":
            self.console.print(f"[yellow]skipped:[/] {data['command']}")
        elif event == "knowledge_search":
            self.console.print(
                f"[dim]🔎 knowledge: “{data['query']}” → {data['hits']} hit(s)[/]"
            )
        elif event == "write_done":
            self.console.print(f"[green]✎ wrote[/] {data['path']} "
                               f"[dim]({data['bytes']} bytes)[/]")
        elif event == "write_skipped":
            self.console.print(f"[yellow]skipped write:[/] {data['path']}")
        elif event == "vision":
            self.console.print(f"[dim]👁  looking at {data['path']}…[/]")
            self.spin("loading vision model…")
        elif event == "docs_search":
            where = f" in {data['document']}" if data.get("document") else ""
            self.console.print(
                f"[dim]📄 documents: “{data['query']}”{where} → "
                f"{data['hits']} passage(s)[/]"
            )
        elif event == "docs_ingest_start":
            self.console.print(f"[dim]📄 ingesting {data['path']}…[/]")
            self.spin("reading document…")
        elif event == "docs_progress":
            note = data.get("note")
            total = data.get("total") or 0
            self.spin(f"{note or 'page'} ({data.get('done', 0)}/{total})")
        elif event == "docs_ingest_done":
            if data.get("error"):
                self.console.print(f"[red]📄 {data.get('name', '?')}:[/] {data['error']}")
            elif not data.get("skipped"):
                self.console.print(
                    f"[green]📄 ingested[/] {data.get('name')} "
                    f"[dim]({data.get('pages', 0)} page(s) → "
                    f"{data.get('chunks', 0)} chunks · {data.get('method', 'text')})[/]")
        elif event == "memory_search":
            self.console.print(
                f"[dim]🧠 memory: “{data['query']}” → {data['hits']} match(es)[/]"
            )
        elif event == "web_search":
            self.console.print(f"[dim]🌐 searching the web: “{data['query']}”[/]")
        elif event == "fetch_url":
            self.console.print(f"[dim]🌐 fetching {data['url']}[/]")
        elif event == "remember":
            if data.get("added"):
                self.console.print(f"[green]📌 learned:[/] {data['fact']}")

    def _render_output(self, data: dict) -> None:
        out = data.get("output", "")
        lines = out.splitlines()
        clipped = "\n".join(lines[:18])
        if len(lines) > 18:
            clipped += f"\n[dim]… {len(lines) - 18} more lines[/]"
        exit_code = data.get("exit", 0)
        style = "green" if exit_code == 0 else "red"
        title = f"[{style}]exit {exit_code}[/]"
        self.console.print(
            Panel(Text(clipped), title=title, title_align="left",
                  border_style="grey37", padding=(0, 1))
        )

    # -- confirmation ---------------------------------------------------
    def confirm_command(self, command: str, level: str, reason: str) -> bool:
        self._stop_status()
        style, label = _LEVEL_STYLE.get(level, ("yellow", level))
        self.console.print(
            Panel(
                Text(command, style="bold white"),
                title=f"[{style}]run this? ({label})[/]",
                subtitle=f"[dim]{reason}[/]",
                title_align="left",
                border_style=style.split()[-1],
            )
        )
        try:
            ans = self.console.input(
                "[bold]run?[/] [dim]y = yes · N = no · a = yes & auto-run all this session:[/] "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            self.console.print()
            return False
        if ans == "a":
            self.cfg.auto_run = "all"
            self.info("auto-run set to ALL for this session.")
            return True
        return ans in ("y", "yes")

    def confirm_write(self, path: str, old: str, new: str) -> bool:
        self._stop_status()
        import difflib
        diff = list(difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile=f"{path} (current)", tofile=f"{path} (new)", lineterm=""))
        if diff:
            body = Text()
            for ln in diff[:120]:
                if ln.startswith("+") and not ln.startswith("+++"):
                    body.append(ln + "\n", style="green")
                elif ln.startswith("-") and not ln.startswith("---"):
                    body.append(ln + "\n", style="red")
                elif ln.startswith("@@"):
                    body.append(ln + "\n", style="cyan")
                else:
                    body.append(ln + "\n", style="dim")
            if len(diff) > 120:
                body.append(f"… {len(diff) - 120} more diff lines\n", style="dim")
        else:
            body = Text(f"(new file, {len(new)} bytes)")
        verb = "create" if not old else "overwrite"
        self.console.print(
            Panel(body, title=f"[yellow]{verb} file?[/] {path}", title_align="left",
                  border_style="yellow", padding=(0, 1))
        )
        try:
            ans = self.console.input("[bold]write?[/] [dim]y = yes · N = no:[/] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            self.console.print()
            return False
        return ans in ("y", "yes")
