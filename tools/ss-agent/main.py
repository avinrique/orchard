import os
import sys
import time
import base64
import shutil
import signal
import subprocess
from collections import Counter
from pathlib import Path

import httpx
import typer
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich import box

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

WATCH_DIR = Path(os.environ.get("SS_WATCH_DIR", Path.home() / "Desktop")).expanduser()
OUTPUT_DIR = Path(os.environ.get("SS_OUTPUT_DIR", Path.home() / "Screenshots")).expanduser()
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
if not OLLAMA_HOST.startswith("http"):
    OLLAMA_HOST = "http://" + OLLAMA_HOST
MODEL = os.environ.get("SS_MODEL", "llava:7b")
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
SCREENSHOT_PREFIXES = ("Screen Shot ", "Screenshot ", "Screen Recording ")

app = typer.Typer()
console = Console()
err_console = Console(stderr=True)

ANALYZE_PROMPT = """Analyze this screenshot. Reply with EXACTLY 2 lines:

CATEGORY
FILENAME

CATEGORY must be one word from: code/design/message/reference/error/social/documentation/shopping/meme/recipe/travel/notes/other
FILENAME is a short descriptive slug (hyphens only, max 60 chars, no extension). Be specific about what's in the image.

Examples:
code
slack-api-error-response

design
figma-homepage-wireframe

message
whatsapp-chat-order-confirmation"""


def img_to_b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode()


def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTENSIONS and not path.name.startswith(".")


def is_screenshot_name(path: Path) -> bool:
    return any(path.name.startswith(p) for p in SCREENSHOT_PREFIXES)


def wait_for_stable(path: Path, timeout: int = 30) -> bool:
    for _ in range(timeout):
        try:
            size = path.stat().st_size
            time.sleep(1)
            if path.stat().st_size == size and size > 0:
                return True
        except FileNotFoundError:
            return False
    return False


MAX_SLUG = 60
MAX_NAME = 200  # filesystem allows 255 bytes per path component; leave headroom
_HEADER_TOKENS = ("category", "filename")


def clean_slug(s: str, max_len: int = MAX_SLUG) -> str:
    s = s.strip().lower()
    s = "".join(c if c.isalnum() or c in "-_" else "-" for c in s)
    s = "-".join(filter(None, s.split("-")))
    s = s.strip("-")

    if len(s) > max_len:
        s = s[:max_len]
        # prefer cutting at a word boundary, but not if it guts the name
        head = s.rsplit("-", 1)[0] if "-" in s else s
        if len(head) >= max_len // 3:
            s = head
        s = s.strip("-")

    return s or "untitled"


def _content_lines(raw: str) -> list[str]:
    """Return the real lines, skipping 'CATEGORY'/'FILENAME' labels.

    LLaVA often echoes the prompt's template headers on their own line, or as a
    'FILENAME: foo' prefix. Both forms are stripped here so they never end up
    inside the slug.
    """
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        bare = line.rstrip(":").strip().lower()
        if bare in _HEADER_TOKENS:
            continue
        for token in _HEADER_TOKENS:
            if bare.startswith(token + ":"):
                line = line.split(":", 1)[1].strip()
                break
        if line:
            lines.append(line)
    return lines


def _parse_llava_output(text: str) -> tuple[str, str]:
    lines = _content_lines(text)

    category, filename = None, None

    if len(lines) >= 2:
        category = clean_slug(lines[0])
        filename = clean_slug(lines[1])

    if not category or category not in _VALID_CATEGORIES:
        category = "other"

    if not filename or filename == "untitled":
        filename = clean_slug(lines[0]) if lines else "untitled"

    return category, filename


def analyze(image_b64: str) -> tuple[str, str] | None:
    try:
        resp = httpx.post(
            f"{OLLAMA_HOST}/api/generate",
            json={
                "model": MODEL,
                "prompt": ANALYZE_PROMPT,
                "images": [image_b64],
                "stream": False,
                "options": {"temperature": 0.1},
            },
            timeout=120,
        )
        resp.raise_for_status()
        text = resp.json().get("response", "").strip()
        return _parse_llava_output(text)
    except httpx.ConnectError:
        err_console.print("[red]✗ Cannot connect to Ollama. Run: ollama serve[/]")
        return None
    except Exception as e:
        err_console.print(f"[red]✗ Analysis error:[/] {e}")
        return None


_VALID_CATEGORIES = {
    "code", "design", "message", "reference", "error",
    "social", "documentation", "shopping", "meme", "recipe",
    "travel", "notes", "other",
}


def _unique_dest(dest_dir: Path, slug: str, suffix: str) -> tuple[Path, str]:
    """Pick a free filename in dest_dir, keeping each component a legal length."""
    budget = MAX_NAME - len(suffix)
    for counter in range(1000):
        stem = slug if counter == 0 else f"{slug}_{counter}"
        if len(stem) > budget:
            stem = stem[:budget].strip("-_") or "untitled"
        name = f"{stem}{suffix}"
        dest = dest_dir / name
        if not dest.exists():
            return dest, name

    # pathological: fall back to a timestamped name
    name = f"{slug[:40]}_{int(time.time())}{suffix}"
    return dest_dir / name, name


def organize(
    path: Path,
    dry_run: bool = False,
    out: Console | None = None,
    spinner: bool = True,
) -> str | None:
    """Analyze one screenshot and file it.

    Returns the category it was filed under, or None if the move failed.
    """
    out = out or console
    started = time.perf_counter()

    out.print(f"\n[bold cyan]📸[/] [bold]{path.name}[/]")

    try:
        b64 = img_to_b64(path)
    except OSError as e:
        out.print(f"  [red]✗ Cannot read file:[/] {e}")
        return None

    size_kb = len(b64) * 3 // 4 // 1024
    if spinner:
        with out.status(
            f"[dim]analyzing {size_kb} KB with {MODEL}…[/]", spinner="dots"
        ):
            result = analyze(b64)
    else:
        result = analyze(b64)

    if result is None:
        category = "uncategorized"
        slug = path.stem
        out.print("  [yellow]⚠ Analysis failed → uncategorized[/]")
    else:
        category, slug = result

    dest_dir = OUTPUT_DIR / category
    try:
        dest, new_name = _unique_dest(dest_dir, slug, path.suffix)
    except OSError as e:
        out.print(f"  [red]✗ Cannot pick a destination name:[/] {e}")
        return None

    out.print(f"  [green]🏷[/]  [bold]{category}[/]/{new_name}")

    elapsed = time.perf_counter() - started

    if dry_run:
        out.print(f"  [dim]→ would move to: {dest}  ({elapsed:.1f}s)[/]")
        return category

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
    except OSError as e:
        out.print(f"  [red]✗ Move failed:[/] {e}")
        return None

    out.print(f"  [dim]→ {dest}  ({elapsed:.1f}s)[/]")
    _notify(f"Screenshot → {category}", new_name)
    return category


def _osa_literal(s: str) -> str:
    """Quote a Python string as an AppleScript string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _notify(title: str, message: str):
    if sys.platform != "darwin":
        return
    script = (
        f"display notification {_osa_literal(message)} "
        f"with title {_osa_literal(title)}"
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def ollama_models() -> list[str] | None:
    """Names of the models Ollama has, or None if it can't be reached."""
    try:
        r = httpx.get(f"{OLLAMA_HOST}/api/tags", timeout=5)
        return [m["name"] for m in r.json().get("models", [])]
    except Exception:
        return None


def check_ollama() -> bool:
    return any(MODEL in m for m in ollama_models() or [])


def _require_watch_dir():
    try:
        next(WATCH_DIR.iterdir(), None)
    except OSError as e:
        err_console.print(f"[red]✗ Cannot read {WATCH_DIR}:[/] {e.strerror or e}")
        raise typer.Exit(1)


def _tally_line(counts: "Counter[str]", failed: int) -> str:
    done = sum(counts.values())
    parts = ", ".join(f"{c} {n}" for c, n in counts.most_common())
    line = f"  [dim]session: {done} organized"
    if parts:
        line += f" · {parts}"
    if failed:
        line += f" · [yellow]{failed} failed[/][dim]"
    return line + "[/]"


class ScreenshotHandler(FileSystemEventHandler):
    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self._processing = set()
        self.counts: "Counter[str]" = Counter()
        self.failed = 0

    def on_created(self, event):
        if not event.is_directory:
            self._handle(Path(event.src_path))

    def on_moved(self, event):
        # macOS saves a screenshot as a hidden ".Screenshot ….png" and then
        # renames it into place, so the visible file only ever shows up here
        # (a plain rename of a file that was already visible is left alone)
        if event.is_directory or not Path(event.src_path).name.startswith("."):
            return
        path = Path(event.dest_path)
        if path.parent.resolve() == WATCH_DIR.resolve():
            self._handle(path)

    def _handle(self, path: Path):
        if not is_image(path) or not path.exists():
            return
        if path in self._processing:
            return

        self._processing.add(path)
        try:
            with console.status(
                f"[dim]waiting for {path.name} to finish writing…[/]", spinner="dots"
            ):
                stable = wait_for_stable(path)
            if not stable:
                console.print(f"  [yellow]⚠ Timeout waiting for {path.name}[/]")
                return

            category = organize(path, dry_run=self.dry_run)
            if category is None:
                self.failed += 1
            else:
                self.counts[category] += 1
            console.print(_tally_line(self.counts, self.failed))
        finally:
            self._processing.discard(path)


@app.callback()
def callback():
    """SS Agent — AI screenshot organizer powered by Ollama + LLaVA"""


@app.command()
def watch(
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Preview only, don't move files"
    ),
):
    """Watch Desktop for new screenshots and organize them automatically"""
    _require_watch_dir()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if not check_ollama():
        err_console.print(
            f"[red]✗ Ollama is not running or model '{MODEL}' not found.\n"
            f"  Run: ollama serve   then   ollama pull {MODEL}[/]"
        )
        raise typer.Exit(1)

    handler = ScreenshotHandler(dry_run=dry_run)
    observer = Observer()
    observer.schedule(handler, str(WATCH_DIR), recursive=False)
    observer.start()

    console.print()
    console.print(
        Panel(
            f"[bold green]👀 Watching[/]  {WATCH_DIR}\n"
            f"[bold green]📁 Output[/]    {OUTPUT_DIR}/[category]/[/]\n"
            f"[bold green]🤖 Model[/]     {MODEL}\n"
            f"[dim]Ctrl+C to stop[/]",
            title="SS Agent",
            box=box.ROUNDED,
        )
    )

    def shutdown(sig, frame):
        console.print("\n[yellow]Shutting down...[/]")
        observer.stop()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    observer.join()

    if handler.counts or handler.failed:
        console.print(_summary_table(handler.counts, handler.failed))
    console.print("[green]✓ Stopped[/]")


@app.command()
def process(
    file: str = typer.Argument(..., help="Path to the screenshot image"),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Preview only, don't move"
    ),
):
    """Analyze and organize a single screenshot"""
    path = Path(file).expanduser().resolve()
    if not path.exists():
        err_console.print(f"[red]✗ File not found: {path}[/]")
        raise typer.Exit(1)
    if not is_image(path):
        err_console.print(f"[red]✗ Not a supported image: {path}[/]")
        raise typer.Exit(1)
    organize(path, dry_run=dry_run)


@app.command()
def status():
    """Check Ollama and show configuration"""
    models = ollama_models()
    ollama_ok = models is not None
    if not ollama_ok:
        ollama_status = "[red]✗ Not running[/]"
    elif any(MODEL in m for m in models):
        ollama_status = "[green]✓ Running[/]"
    else:
        ollama_status = f"[yellow]✓ Running, but {MODEL} isn't pulled — ollama pull {MODEL}[/]"

    table = Table(box=box.ROUNDED, title="SS Agent", title_style="bold cyan")
    table.add_column("Setting", style="cyan")
    table.add_column("Value")
    table.add_row("Watch dir", str(WATCH_DIR))
    table.add_row("Output dir", str(OUTPUT_DIR))
    table.add_row("Ollama", OLLAMA_HOST)
    table.add_row("Model", MODEL)
    table.add_row("Ollama status", ollama_status)

    console.print(table)

    if models:
        console.print(f"\n[bold]Models:[/] {', '.join(models)}")


def _summary_table(counts: "Counter[str]", failed: int) -> Table:
    table = Table(box=box.ROUNDED, title="Summary", title_style="bold cyan")
    table.add_column("Category", style="cyan")
    table.add_column("Files", justify="right")
    for category, n in counts.most_common():
        table.add_row(category, str(n))
    if failed:
        table.add_row("[yellow]failed[/]", f"[yellow]{failed}[/]")
    table.add_section()
    table.add_row("[bold]total[/]", f"[bold]{sum(counts.values()) + failed}[/]")
    return table


def _collect(all_images: bool) -> list[Path]:
    """Snapshot the watch dir, newest first, skipping files that vanish mid-scan."""
    found: list[tuple[float, Path]] = []
    for path in WATCH_DIR.iterdir():
        if not is_image(path):
            continue
        if not all_images and not is_screenshot_name(path):
            continue
        try:
            found.append((path.stat().st_mtime, path))
        except OSError:
            continue
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [path for _, path in found]


@app.command()
def catchup(
    all_images: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Process all images on Desktop, not just screenshot-named files",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Preview only, don't move"
    ),
):
    """Process existing screenshots already on Desktop"""
    if not check_ollama():
        err_console.print(
            f"[red]✗ Ollama is not running or model '{MODEL}' not found.\n"
            f"  Run: ollama serve   then   ollama pull {MODEL}[/]"
        )
        raise typer.Exit(1)

    _require_watch_dir()
    files = _collect(all_images)
    if not files:
        console.print(f"[yellow]No screenshots found in {WATCH_DIR}.[/]")
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    counts: "Counter[str]" = Counter()
    failed = 0

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("[dim]•[/]"),
        TimeElapsedColumn(),
        TextColumn("[dim]elapsed · [/]"),
        TimeRemainingColumn(),
        TextColumn("[dim]left[/]"),
        console=console,
    ) as progress:
        task = progress.add_task("Organizing", total=len(files))
        for path in files:
            category = organize(
                path, dry_run=dry_run, out=progress.console, spinner=False
            )
            if category is None:
                failed += 1
            else:
                counts[category] += 1
            progress.advance(task)

    console.print()
    console.print(_summary_table(counts, failed))
    if dry_run:
        console.print("[dim]dry run — nothing was moved.[/]")


def main():
    signal.signal(signal.SIGINT, lambda s, f: sys.exit(0))
    app()


if __name__ == "__main__":
    main()
