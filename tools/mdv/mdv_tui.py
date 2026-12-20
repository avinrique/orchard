"""mdv_tui — full-screen terminal reader for mdv (Textual).

Pager-style markdown reader: scrollable GitHub-flavored rendering with
syntax-highlighted code, tables, task lists, a toggleable table of
contents, live reload, and in-place navigation across linked .md files.
This module is imported lazily from mdv.py so the GUI/export paths never
pay for the textual import.
"""

import io
import re
import shutil
import subprocess
import sys
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import unquote

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Footer, Label, Markdown, MarkdownViewer
from textual.widgets.markdown import MarkdownFence, MarkdownTableOfContents

try:
    from textual_image.widget import Image as TerminalImage
except Exception:  # exotic terminal the probe can't handle
    TerminalImage = None

MD_SUFFIXES = {".md", ".markdown", ".mdown", ".mkd"}

# Textual's Markdown widget has no checkbox rendering; swap GFM task-list
# markers for unicode boxes before parsing.
_TASK_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[([ xX])\](\s)", re.M)

# Standalone image paragraphs become custom "mdv-image" fences so they can
# be rendered as real images (inline images keep the 🖼 alt-link style).
_MD_IMG_RE = re.compile(
    r"^[ \t]*!\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)[ \t]*$", re.M)
_HTML_IMG_RE = re.compile(
    r"^[ \t]*(?:<p[^>]*>\s*)?<img[^>]*?\bsrc=[\"']([^\"']+)[\"'][^>]*>"
    r"(?:\s*</p>)?[ \t]*$", re.M | re.I)


def _image_fence(alt: str, src: str, base: Path) -> str:
    if not src.startswith(("http://", "https://")):
        src = str((base / unquote(src)).resolve())
    return f"```mdv-image\n{src}\n{alt}\n```"


def _preprocess(text: str, base: Path | None = None) -> str:
    text = _TASK_RE.sub(
        lambda m: m[1] + ("☑" if m[2] in "xX" else "☐") + m[3], text)
    if base is not None and TerminalImage is not None:
        text = _MD_IMG_RE.sub(
            lambda m: _image_fence(m[1], m[2], base), text)
        text = _HTML_IMG_RE.sub(
            lambda m: _image_fence("", m[1], base), text)
    return text


def _read(path: Path) -> str:
    return _preprocess(path.read_text(errors="replace"), base=path.parent)


class _RemoteImage(Vertical):
    """Placeholder that fetches a remote image off-thread, then shows it."""

    DEFAULT_CSS = "_RemoteImage { height: auto; width: 1fr; }"

    def __init__(self, url: str, alt: str):
        super().__init__()
        self._url = url
        self._alt = alt

    def on_mount(self) -> None:
        self.run_worker(self._fetch, thread=True)

    def _fetch(self) -> None:
        from PIL import Image as PILImage
        try:
            req = urllib.request.Request(
                self._url, headers={"User-Agent": "mdv"})
            data = urllib.request.urlopen(req, timeout=10).read()
            img = PILImage.open(io.BytesIO(data))
            img.load()
        except Exception:
            self.app.call_from_thread(
                self.mount, _image_fallback(self._alt, self._url))
            return
        self.app.call_from_thread(self.mount, _image_widget(img))


def _image_fallback(alt: str, src: str) -> Label:
    label = Label(f"🖼  {alt or src}")
    label.styles.color = "gray"
    return label


def _image_widget(image) -> "TerminalImage":
    widget = TerminalImage(image)
    # Inside auto-height containers (every markdown block) the widget
    # otherwise collapses to 0 rows; auto/auto = fit width, keep aspect.
    widget.styles.width = "auto"
    widget.styles.height = "auto"
    return widget


class MdvFence(MarkdownFence):
    """Code fence that renders mdv-image fences as actual images."""

    DEFAULT_CSS = """
    MdvFence.image {
        overflow: hidden hidden;
        height: auto;
        background: transparent;
        &:light { background: transparent; }
    }
    """

    def compose(self) -> ComposeResult:
        if self.lexer != "mdv-image":
            yield from super().compose()
            return
        self.add_class("image")
        src, _, alt = self.code.partition("\n")
        alt = alt.strip()
        if TerminalImage is None:
            yield _image_fallback(alt, src)
        elif src.startswith(("http://", "https://")):
            yield _RemoteImage(src, alt)
        else:
            try:
                from PIL import Image as PILImage
                img = PILImage.open(src)  # raises on missing/SVG/broken
                img.load()
                yield _image_widget(img)
            except Exception:
                yield _image_fallback(alt, src)


class MdvMarkdown(Markdown):
    def get_block_class(self, block_name: str):
        if block_name in ("fence", "code_block"):
            return MdvFence
        return super().get_block_class(block_name)


class MdvViewer(MarkdownViewer):
    # Compose our Markdown subclass (image-capable fences); mirrors
    # MarkdownViewer.compose from textual 8.x.
    def compose(self) -> ComposeResult:
        markdown = MdvMarkdown(open_links=False)
        markdown.can_focus = True
        yield markdown
        yield MarkdownTableOfContents(markdown)

    # Bypass MarkdownViewer's built-in go(href) handling: it treats every
    # href as a file path, which breaks external URLs and skips our
    # preprocessing/history.
    async def _on_markdown_link_clicked(
            self, message: Markdown.LinkClicked) -> None:
        message.stop()
        message.prevent_default()  # else MarkdownViewer's own handler runs too
        await self.app.handle_link(message.href)


class MdvTuiApp(App):
    CSS = """
    MarkdownViewer { scrollbar-gutter: stable; }
    Markdown { max-width: 120; }
    """
    BINDINGS = [
        Binding("q,escape", "quit", "Quit"),
        Binding("t", "toggle_toc", "Contents"),
        Binding("r", "reload", "Reload"),
        Binding("backspace", "back", "Back"),
        Binding("j", "scroll_down", show=False),
        Binding("k", "scroll_up", show=False),
        Binding("space", "page_down", show=False),
        Binding("b", "page_up", show=False),
        Binding("g", "scroll_home", show=False),
        Binding("G", "scroll_end", show=False),
    ]

    def __init__(self, path: Path):
        super().__init__()
        self._path = path.resolve()
        self._mtime = 0
        self._history: list[tuple[Path, float]] = []

    def compose(self) -> ComposeResult:
        yield MdvViewer(open_links=False, show_table_of_contents=False)
        yield Footer()

    @property
    def viewer(self) -> MdvViewer:
        return self.query_one(MdvViewer)

    async def on_mount(self) -> None:
        await self._load(self._path)
        self.viewer.focus()
        self.set_interval(0.5, self._poll_mtime)

    async def _load(self, path: Path, scroll_y: float = 0.0) -> None:
        try:
            text = _read(path)
        except OSError as exc:
            self.notify(f"can't read {path.name}: {exc}", severity="error")
            return
        self._path = path
        self._mtime = path.stat().st_mtime_ns
        await self.viewer.document.update(text)
        self.title = path.name
        self.sub_title = str(path.parent)
        self.call_after_refresh(
            lambda: self.viewer.scroll_to(y=scroll_y, animate=False))

    async def _poll_mtime(self) -> None:
        try:
            mtime = self._path.stat().st_mtime_ns
        except FileNotFoundError:
            return  # editors briefly replace files on save
        if mtime != self._mtime:
            await self.action_reload()

    async def action_reload(self) -> None:
        await self._load(self._path, scroll_y=self.viewer.scroll_y)

    async def action_back(self) -> None:
        if self._history:
            path, scroll_y = self._history.pop()
            await self._load(path, scroll_y=scroll_y)

    async def handle_link(self, href: str) -> None:
        if href.startswith("#"):
            self.viewer.document.goto_anchor(href.lstrip("#"))
            return
        if href.startswith(("http://", "https://", "mailto:")):
            webbrowser.open(href)
            return
        target, _, fragment = href.partition("#")
        path = (self._path.parent / target).resolve()
        if path.suffix.lower() in MD_SUFFIXES and path.is_file():
            self._history.append((self._path, self.viewer.scroll_y))
            await self._load(path)
            if fragment:
                self.call_after_refresh(
                    lambda: self.viewer.document.goto_anchor(fragment))
        else:
            self.notify(f"can't open {href}", severity="warning")

    def action_toggle_toc(self) -> None:
        self.viewer.show_table_of_contents = (
            not self.viewer.show_table_of_contents)

    def action_scroll_down(self) -> None:
        self.viewer.scroll_down(animate=False)

    def action_scroll_up(self) -> None:
        self.viewer.scroll_up(animate=False)

    def action_page_down(self) -> None:
        self.viewer.scroll_page_down()

    def action_page_up(self) -> None:
        self.viewer.scroll_page_up()

    def action_scroll_home(self) -> None:
        self.viewer.scroll_home(animate=False)

    def action_scroll_end(self) -> None:
        self.viewer.scroll_end(animate=False)

    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)  # OSC 52 (iTerm2/kitty/Ghostty…)
        # macOS Terminal.app ignores OSC 52; pipe through the system
        # clipboard tool as well.
        for cmd in (["pbcopy"], ["wl-copy"],
                    ["xclip", "-selection", "clipboard"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=text.encode(), check=False)
                break


def run_tui(md_file: Path) -> int:
    if not sys.stdout.isatty():
        # Piped output (mdv -t file.md | head): plain rendering, no app.
        from rich.console import Console
        from rich.markdown import Markdown as RichMarkdown
        text = _preprocess(md_file.read_text(errors="replace"))  # no images
        Console().print(RichMarkdown(text, hyperlinks=True))
        return 0
    MdvTuiApp(md_file).run()
    return 0
