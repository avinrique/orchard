"""Dev-environment awareness.

Two jobs:
  * build_setup_card()  -> a compact always-in-prompt summary of this machine
  * gather_documents()  -> richer chunks fed into the RAG index
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

# CLIs from the orchard toolkit the agent should know about when present.
ORCHARD_CLIS = ("dev", "diskscope", "memscope", "mdv", "ss", "tts", "stt")

HOME = Path.home()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _safe_iterdir(path: Path) -> list[Path]:
    """List a directory, tolerating permission / IO errors (returns [])."""
    try:
        return list(path.iterdir())
    except OSError:
        return []


def _flatten(prefix: str, obj, out: list[str]) -> None:
    """Flatten nested dict/list into 'a.b.c = value' lines."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(f"{prefix}.{k}" if prefix else k, v, out)
    elif isinstance(obj, list):
        out.append(f"{prefix} = {', '.join(str(x) for x in obj)}")
    else:
        out.append(f"{prefix} = {obj}")


# ---------------------------------------------------------------------------
# setup card (always in the system prompt)
# ---------------------------------------------------------------------------

def build_setup_card(config, installed_models: list[str] | None = None) -> str:
    lines: list[str] = []
    devtools = _read_json(HOME / "dev-setup" / "devtools.json")

    if devtools:
        sysinfo = devtools.get("system", {})
        machine = sysinfo.get("machine", platform.machine())
        os_name = sysinfo.get("os", platform.platform())
        lines.append(f"- Machine: {machine} · {os_name} · shell {sysinfo.get('shell', 'zsh')}")
        tools = devtools.get("tools", {})
        langs = tools.get("languages", {})
        if langs:
            top = [f"{k} {v}" for k, v in list(langs.items())[:6] if "not installed" not in str(v)]
            lines.append("- Languages: " + ", ".join(top))
        aiml = tools.get("ai_ml", {})
        models = installed_models or aiml.get("ollama_models", [])
        if models:
            lines.append("- Ollama models available locally: " + ", ".join(models))
    else:
        lines.append(f"- Machine: {platform.node()} · {platform.platform()}")
        if installed_models:
            lines.append("- Ollama models: " + ", ".join(installed_models))

    # Custom CLIs the user relies on (documented in ~/CLAUDE.md).
    clis = []
    for name in ORCHARD_CLIS:
        if shutil.which(name):
            clis.append(name)
    if clis:
        lines.append(
            "- Custom CLIs on PATH: "
            + ", ".join(clis)
            + "  (`dev info` = live JSON of services/ports/models; "
            "`memscope` = RAM; `diskscope` = disk)"
        )

    # Projects
    projects_dir = HOME / "projects"
    if projects_dir.is_dir():
        names = sorted(
            p.name for p in _safe_iterdir(projects_dir)
            if p.is_dir() and not p.name.startswith(".")
        )
        # top-level project folders only
        if names:
            lines.append("- Project folders under ~/projects: " + ", ".join(names[:25]))

    return "\n".join(lines)


def build_machine_line(config, installed_models: list[str] | None = None) -> str:
    """A ONE-LINE machine summary for the system prompt (full detail lives in RAG).
    Kept tiny because prompt tokens dominate latency on a small local model."""
    bits = ["macOS · Apple Silicon"]
    models = installed_models or []
    if models:
        bits.append("ollama: " + ", ".join(m.split(":")[0] for m in models[:5]))
    clis = [n for n in ORCHARD_CLIS if shutil.which(n)]
    if clis:
        bits.append("CLIs: " + ", ".join(clis))
    return " · ".join(bits)


# ---------------------------------------------------------------------------
# workspace card (current directory awareness, refreshed each turn)
# ---------------------------------------------------------------------------

_MANIFESTS = {
    "pyproject.toml": "Python (uv/pip)", "requirements.txt": "Python",
    "package.json": "Node", "deno.json": "Deno", "Cargo.toml": "Rust",
    "go.mod": "Go", "Gemfile": "Ruby", "pom.xml": "Java", "build.gradle": "Java",
    "composer.json": "PHP", "pubspec.yaml": "Dart/Flutter", "Dockerfile": "Docker",
}


def _git(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                           text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def git_brief(cwd: str) -> str:
    """Short 'branch*' label for the status bar ('*' = uncommitted changes)."""
    if _git(cwd, "rev-parse", "--is-inside-work-tree") != "true":
        return ""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "?"
    dirty = _git(cwd, "status", "--porcelain")
    return branch + ("*" if dirty.strip() else "")


def build_workspace_card(cwd: str) -> str:
    """A compact snapshot of the CURRENT directory: git state, project type,
    top-level entries. Cheap enough to refresh every turn."""
    p = Path(cwd)
    lines = [f"- Directory: {cwd}"]

    if _git(cwd, "rev-parse", "--is-inside-work-tree") == "true":
        branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        porcelain = _git(cwd, "status", "--porcelain")
        n = len([ln for ln in porcelain.splitlines() if ln.strip()])
        last = _git(cwd, "log", "-1", "--pretty=%h %s")
        state = "clean" if n == 0 else f"{n} uncommitted change(s)"
        line = f"- Git: on '{branch or '?'}', {state}"
        if last:
            line += f"; last commit: {last[:70]}"
        lines.append(line)

    found = []
    for fname, label in _MANIFESTS.items():
        if (p / fname).is_file() and label not in found:
            found.append(label)
    if found:
        lines.append("- Project type: " + ", ".join(found))

    try:
        entries = sorted(
            e.name + ("/" if e.is_dir() else "")
            for e in _safe_iterdir(p) if not e.name.startswith(".")
        )
        if entries:
            shown = entries[:22]
            more = f" … (+{len(entries) - 22})" if len(entries) > 22 else ""
            lines.append("- Contents: " + ", ".join(shown) + more)
    except OSError:
        pass

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# documents for RAG
# ---------------------------------------------------------------------------

def _chunk_text(text: str, source: str, chunk_chars: int, overlap: int) -> list[dict]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= chunk_chars:
        return [{"source": source, "text": text}]
    chunks: list[dict] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + chunk_chars, n)
        # try to break on a paragraph/newline boundary near the end
        if end < n:
            brk = text.rfind("\n", start + int(chunk_chars * 0.5), end)
            if brk != -1:
                end = brk
        chunk = text[start:end].strip()
        if chunk:
            chunks.append({"source": source, "text": chunk})
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _project_overview(projects_dir: Path, max_projects: int = 40) -> str:
    """A single document describing every project + its README title/summary."""
    parts: list[str] = ["# Projects under ~/projects", ""]
    entries = sorted(
        (p for p in _safe_iterdir(projects_dir) if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: p.name,
    )
    for p in entries[:max_projects]:
        summary = ""
        for readme in ("README.md", "README.rst", "readme.md", "package.json", "pyproject.toml"):
            rp = p / readme
            if rp.is_file():
                try:
                    head = rp.read_text(errors="ignore")[:400].replace("\n", " ").strip()
                except OSError:
                    head = ""
                if head:
                    summary = head
                    break
        # detect nested project groups (e.g. side_projects/*)
        nested = [c.name for c in _safe_iterdir(p) if c.is_dir() and not c.name.startswith(".")][:15] \
            if p.name.endswith(("_project", "_projects")) else []
        line = f"- **{p.name}**"
        if nested:
            line += f" (contains: {', '.join(nested)})"
        if summary:
            line += f" — {summary[:200]}"
        parts.append(line)
    return "\n".join(parts)


def _knowledge_dir() -> Path:
    return Path(__file__).parent / "knowledge"


def _chunk_markdown_by_heading(text: str, source: str) -> list[dict]:
    """Split a cookbook chapter into one chunk per `## ` recipe, each prefixed
    with the chapter's `# ` title so a retrieved recipe carries its domain."""
    lines = text.splitlines()
    title = next((ln[2:].strip() for ln in lines if ln.startswith("# ")), "")
    sections: list[list[str]] = []
    cur: list[str] | None = None
    for ln in lines:
        if ln.startswith("## "):
            if cur is not None:
                sections.append(cur)
            cur = [ln]
        elif cur is not None:
            cur.append(ln)
    if cur is not None:
        sections.append(cur)
    chunks: list[dict] = []
    for sec in sections:
        body = "\n".join(sec).strip()
        if not body:
            continue
        chunks.append({"source": source,
                       "text": (f"# {title}\n{body}" if title else body)})
    return chunks


def gather_cookbook_documents() -> list[dict]:
    """Bundled command cookbook — always indexed, chunked one recipe per heading."""
    docs: list[dict] = []
    kdir = _knowledge_dir()
    if not kdir.is_dir():
        return docs
    for md in sorted(kdir.glob("*.md")):
        try:
            text = md.read_text(errors="ignore")
        except OSError:
            continue
        docs.extend(_chunk_markdown_by_heading(text, f"cookbook:{md.name}"))
    return docs


def gather_documents(config) -> list[dict]:
    """Return a list of {source, text} chunks from every configured source
    plus the bundled command cookbook."""
    docs: list[dict] = list(gather_cookbook_documents())
    for src in config.sources:
        path = Path(os.path.expanduser(src))
        if not path.exists():
            continue

        if path.is_dir():
            # Only ~/projects is treated as a directory: summarise it as one doc.
            overview = _project_overview(path)
            docs.extend(_chunk_text(overview, f"{path} (overview)",
                                    config.chunk_chars, config.chunk_overlap))
            continue

        if path.suffix == ".json":
            data = _read_json(path)
            if data is None:
                continue
            lines: list[str] = []
            _flatten("", data, lines)
            text = f"# {path.name} (dev tool inventory)\n" + "\n".join(lines)
            docs.extend(_chunk_text(text, str(path), config.chunk_chars, config.chunk_overlap))
        else:
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            docs.extend(_chunk_text(text, str(path), config.chunk_chars, config.chunk_overlap))

    return docs
