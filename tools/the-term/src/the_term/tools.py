"""Tool definitions and execution.

Tools are described with JSON schema (the shape Ollama forwards to the model)
and executed by ``ToolRunner``. Every tool returns a plain string that is fed
back to the model as a ``role: tool`` message.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import safety

# ---------------------------------------------------------------------------
# Schemas advertised to the model
# ---------------------------------------------------------------------------

def _fn(name, desc, props=None, required=None):
    """Compact tool-schema builder — descriptions are kept SHORT because every
    tool token is re-processed on each prompt (the dominant latency cost)."""
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {},
                       "required": required or []}}}


TOOL_SCHEMAS: list[dict] = [
    _fn("run_command",
        "Run a zsh command, return output (git/docker/files, dev and orchard CLIs). Read-only auto-runs; state-changing asks first.",
        {"command": {"type": "string"}, "explanation": {"type": "string"}}, ["command"]),
    _fn("read_file", "Read a text file.",
        {"path": {"type": "string"}, "max_lines": {"type": "integer"}}, ["path"]),
    _fn("list_dir", "List a directory's entries.",
        {"path": {"type": "string"}}),
    _fn("search_knowledge",
        "Search the user's indexed setup + command cookbook (tools, versions, CLIs, projects, correct command syntax).",
        {"query": {"type": "string"}}, ["query"]),
]

FILE_EDIT_SCHEMAS: list[dict] = [
    _fn("write_file", "Create/overwrite a file (shows a diff, confirms first).",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn("apply_edit", "Replace an exact unique substring in a file (shows a diff, confirms).",
        {"path": {"type": "string"}, "old_string": {"type": "string"},
         "new_string": {"type": "string"}}, ["path", "old_string", "new_string"]),
]

VISION_SCHEMAS: list[dict] = [
    _fn("describe_image",
        "Actually LOOK at an image file and report what is visibly in it. Use this "
        "whenever asked to see/look at/read/what's-in an image or screenshot — never "
        "just report the filename. If you don't know the path, run `ls` to find it first.",
        {"path": {"type": "string"}, "question": {"type": "string"}}, ["path"]),
]

DOC_SCHEMAS: list[dict] = [
    _fn("search_documents",
        "Search the user's ingested documents (PDFs, notes, scans) and return the "
        "matching passages with `file p.12` citations. Use this for ANY question "
        "about a document, report, invoice, paper, contract or 'the PDF'.",
        {"query": {"type": "string"},
         "document": {"type": "string",
                      "description": "optional: restrict to one file name"}},
        ["query"]),
    _fn("ingest_document",
        "Add a PDF/text/Word file to the searchable library, OCR-ing scanned pages. "
        "Call this first when the user points at a file that is not ingested yet, "
        "then search_documents to answer.",
        {"path": {"type": "string"},
         "pages": {"type": "string", "description": "optional range, e.g. '1-20'"},
         "ocr": {"type": "string", "enum": ["auto", "force", "off"]}},
        ["path"]),
    _fn("list_documents",
        "List the documents already ingested (name, pages, how they were read).",
        {}),
]

MEMORY_SCHEMAS: list[dict] = [
    _fn("search_memory",
        "Recall past turns/actions across sessions ('what did I do about X', 'have I run Z').",
        {"query": {"type": "string"}}, ["query"]),
]

LEARN_SCHEMAS: list[dict] = [
    _fn("remember", "Save a durable user preference/correction to apply in future turns.",
        {"fact": {"type": "string"},
         "kind": {"type": "string", "enum": ["preference", "fact", "correction"]}}, ["fact"]),
]

ASK_SCHEMAS: list[dict] = [
    _fn("ask_user", "Ask the user one question and wait for their typed answer (for a decision/value/clarification).",
        {"question": {"type": "string"}}, ["question"]),
]

WEB_SCHEMAS: list[dict] = [
    _fn("web_search",
        "Search the internet (DuckDuckGo) for current/external info not on this machine. Returns top results with titles, snippets, and URLs.",
        {"query": {"type": "string"}, "max_results": {"type": "integer"}}, ["query"]),
    _fn("fetch_url", "Fetch a web page and return its readable text.",
        {"url": {"type": "string"}}, ["url"]),
]

TASK_SCHEMAS: list[dict] = [
    _fn("track_tasks",
        "Show/update a visible checklist for a multi-step job. Call it FIRST to lay out the steps, then again after each step with done=true for finished ones. Pass the FULL list every time.",
        {"tasks": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "done": {"type": "boolean"}}}}}, ["tasks"]),
]


def _has(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def tool_schemas_for(cfg) -> list[dict]:
    """Tool set advertised to the model, honouring capability toggles."""
    schemas = list(TOOL_SCHEMAS) + ASK_SCHEMAS + TASK_SCHEMAS
    if getattr(cfg, "allow_file_edits", False):
        schemas += FILE_EDIT_SCHEMAS
    if getattr(cfg, "allow_vision", False):
        schemas += VISION_SCHEMAS
    if getattr(cfg, "docs_enabled", False):
        schemas += DOC_SCHEMAS
    if getattr(cfg, "memory_enabled", False):
        schemas += MEMORY_SCHEMAS
    if getattr(cfg, "lessons_enabled", False):
        schemas += LEARN_SCHEMAS
    if getattr(cfg, "allow_web", False):
        schemas += WEB_SCHEMAS
    return schemas


TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS + ASK_SCHEMAS + TASK_SCHEMAS
              + WEB_SCHEMAS + FILE_EDIT_SCHEMAS + VISION_SCHEMAS + MEMORY_SCHEMAS
              + DOC_SCHEMAS + LEARN_SCHEMAS}


# ---------------------------------------------------------------------------
# Execution context
# ---------------------------------------------------------------------------

@dataclass
class ToolContext:
    cfg: object
    rag: object
    memory: object = None   # persistent past-activity store (search_memory)
    docs: object = None     # ingested PDF/doc library (search_documents)
    lessons: object = None  # learned preferences/rules (remember)
    cwd: str = field(default_factory=os.getcwd)
    llm: object = None  # for describe_image (vision model)
    # ask(question) -> str : get input from the user mid-task ; None => can't ask
    ask: Callable[[str], str] | None = None
    # set_tasks(list[{text,status}]) : update the live checklist ; None => no tracker
    set_tasks: Callable[[list], None] | None = None
    # confirm(command, level, reason) -> bool ; None => cannot confirm (deny)
    confirm: Callable[[str, str, str], bool] | None = None
    # confirm_write(path, old_content, new_content) -> bool ; None => deny
    confirm_write: Callable[[str, str, str], bool] | None = None
    # report(event, data) for UI (e.g. show a tool call / result)
    report: Callable[[str, dict], None] | None = None

    def _emit(self, event: str, data: dict) -> None:
        if self.report:
            self.report(event, data)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = max(1, limit // 2)
    return (text[:half] + f"\n… [truncated {len(text) - limit} chars in the middle] …\n"
            + text[-half:])


class ToolRunner:
    def __init__(self, ctx: ToolContext):
        self.ctx = ctx

    # -- dispatch -------------------------------------------------------
    def run(self, name: str, args: dict) -> str:
        try:
            if name == "run_command":
                return self._run_command(args)
            if name == "read_file":
                return self._read_file(args)
            if name == "list_dir":
                return self._list_dir(args)
            if name == "search_knowledge":
                return self._search_knowledge(args)
            if name == "dev_snapshot":
                return self._dev_snapshot(args)
            if name == "write_file":
                return self._write_file(args)
            if name == "apply_edit":
                return self._apply_edit(args)
            if name == "describe_image":
                return self._describe_image(args)
            if name == "search_documents":
                return self._search_documents(args)
            if name == "ingest_document":
                return self._ingest_document(args)
            if name == "list_documents":
                return self._list_documents(args)
            if name == "search_memory":
                return self._search_memory(args)
            if name == "remember":
                return self._remember(args)
            if name == "ask_user":
                return self._ask_user(args)
            if name == "track_tasks":
                return self._track_tasks(args)
            if name == "web_search":
                return self._web_search(args)
            if name == "fetch_url":
                return self._fetch_url(args)
            return f"ERROR: unknown tool '{name}'."
        except Exception as e:  # never let a tool crash the loop
            return f"ERROR while running {name}: {e}"

    # -- individual tools ----------------------------------------------
    def _run_command(self, args: dict) -> str:
        command = (args.get("command") or "").strip()
        explanation = (args.get("explanation") or "").strip()
        if not command:
            return "ERROR: no command provided."

        level, reason = safety.classify_command(command)
        auto = safety.should_autorun(level, self.ctx.cfg.auto_run)

        self.ctx._emit("command_proposed",
                       {"command": command, "explanation": explanation,
                        "level": level, "reason": reason, "auto": auto})

        if not auto:
            approved = False
            if self.ctx.confirm is not None:
                approved = self.ctx.confirm(command, level, reason)
            if not approved:
                self.ctx._emit("command_skipped", {"command": command, "level": level})
                return (
                    f"SKIPPED: the user did not approve running `{command}` "
                    f"(risk: {level} — {reason}). Do not retry it; explain what it "
                    "would do or suggest an alternative."
                )

        return self._exec(command)

    def _exec(self, command: str) -> str:
        """Run a command and format its output. Bypasses the safety gate — only
        call after gating (run_command) or for fixed read-only commands."""
        try:
            proc = subprocess.run(
                command,
                shell=True,
                executable="/bin/zsh",
                cwd=self.ctx.cwd,
                capture_output=True,
                text=True,
                errors="replace",  # tolerate non-UTF-8 / binary output
                timeout=self.ctx.cfg.command_timeout,
            )
        except subprocess.TimeoutExpired:
            self.ctx._emit("command_result", {"command": command, "exit": -1,
                                              "output": "(timed out)"})
            return f"ERROR: `{command}` timed out after {self.ctx.cfg.command_timeout}s."
        except OSError as e:
            self.ctx._emit("command_result", {"command": command, "exit": -1,
                                              "output": str(e)})
            return f"ERROR: could not run `{command}`: {e}"

        out = (proc.stdout or "")
        err = (proc.stderr or "")
        combined = out
        if err.strip():
            combined += ("\n[stderr]\n" + err if combined else err)
        combined = combined.strip() or "(no output)"
        combined = _truncate(combined, self.ctx.cfg.max_output_chars)

        self.ctx._emit("command_result",
                       {"command": command, "exit": proc.returncode, "output": combined})
        if getattr(self.ctx.cfg, "journal_enabled", False):
            from . import session
            session.append_journal(command, proc.returncode, self.ctx.cwd)
        status = "ok" if proc.returncode == 0 else f"exit {proc.returncode}"
        return f"[{status}] $ {command}\n{combined}"

    def _resolve(self, path: str) -> Path:
        p = Path(os.path.expanduser(path))
        if not p.is_absolute():
            p = Path(self.ctx.cwd) / p
        return p

    def _read_file(self, args: dict) -> str:
        p = self._resolve(args.get("path", ""))
        max_lines = int(args.get("max_lines") or 400)
        if not p.exists():
            return f"ERROR: no such file: {p}"
        if p.is_dir():
            return f"ERROR: {p} is a directory (use list_dir)."
        try:
            lines = p.read_text(errors="ignore").splitlines()
        except OSError as e:
            return f"ERROR reading {p}: {e}"
        clipped = lines[:max_lines]
        body = "\n".join(clipped)
        if len(lines) > max_lines:
            body += f"\n… [{len(lines) - max_lines} more lines]"
        return _truncate(f"{p} ({len(lines)} lines)\n{body}", self.ctx.cfg.max_output_chars)

    def _list_dir(self, args: dict) -> str:
        p = self._resolve(args.get("path") or self.ctx.cwd)
        if not p.exists():
            return f"ERROR: no such directory: {p}"
        if not p.is_dir():
            return f"ERROR: {p} is not a directory."
        entries = []
        for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            tag = "/" if c.is_dir() else ""
            entries.append(c.name + tag)
        listing = "\n".join(entries) or "(empty)"
        return _truncate(f"{p}:\n{listing}", self.ctx.cfg.max_output_chars)

    def _search_knowledge(self, args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "ERROR: empty query."
        results = self.ctx.rag.search(query, k=self.ctx.cfg.rag_top_k)
        self.ctx._emit("knowledge_search", {"query": query, "hits": len(results)})
        if not results:
            return ("No relevant entries in the knowledge base. It may not cover "
                    "this — consider run_command (e.g. `dev info`) to check live state.")
        ctx = self.ctx.rag.format_context(results, self.ctx.cfg.rag_max_chars)
        return ctx

    def _dev_snapshot(self, args: dict) -> str:
        # `dev info` is a fixed read-only command, so run it directly (no gate).
        self.ctx._emit("command_proposed", {"command": "dev info", "explanation":
                                            "live env snapshot", "level": "readonly",
                                            "reason": "fixed read-only", "auto": True})
        return self._exec("dev info")

    # -- file editing (gated) ------------------------------------------
    def _confirm_write(self, path: Path, old: str, new: str) -> bool:
        """Gate a file write. Sensitive paths (dotfiles, system dirs, keys) ALWAYS
        require confirmation — even under auto_run='all' — mirroring the
        DANGER-never-autorun rule for shell commands."""
        from . import safety
        sensitive = safety.is_sensitive_write_path(path)
        if not sensitive and safety.should_autorun(safety.MUTATING, self.ctx.cfg.auto_run):
            return True
        if self.ctx.confirm_write is None:
            return False  # non-interactive: cannot confirm
        return self.ctx.confirm_write(str(path), old, new)

    def _persist(self, path: Path, old: str, new: str, verb: str) -> str:
        if not self._confirm_write(path, old, new):
            self.ctx._emit("write_skipped", {"path": str(path)})
            return (f"SKIPPED: user did not approve writing {path}. Do not retry; "
                    "explain the change or suggest an alternative.")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new, encoding="utf-8")
        except OSError as e:
            return f"ERROR writing {path}: {e}"
        self.ctx._emit("write_done", {"path": str(path), "bytes": len(new)})
        if getattr(self.ctx.cfg, "journal_enabled", False):
            from . import session
            session.append_journal(f"{verb} {path}", 0, self.ctx.cwd)
        return f"[ok] {verb} {path} ({len(new)} bytes)"

    def _write_file(self, args: dict) -> str:
        path = self._resolve(args.get("path", ""))
        content = args.get("content")
        if content is None:
            return "ERROR: no content provided."
        if path.is_dir():
            return f"ERROR: {path} is a directory."
        old = ""
        if path.exists():
            try:
                old = path.read_text(errors="ignore")
            except OSError:
                old = ""
        return self._persist(path, old, str(content), "wrote")

    def _apply_edit(self, args: dict) -> str:
        path = self._resolve(args.get("path", ""))
        old_string = args.get("old_string")
        new_string = args.get("new_string")
        if old_string is None or new_string is None:
            return "ERROR: old_string and new_string are required."
        if not path.exists():
            return f"ERROR: no such file: {path} (use write_file to create it)."
        try:
            # strict decode: the whole file is rewritten, so a lossy read would
            # silently corrupt non-UTF-8 bytes elsewhere in the file
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return ("ERROR: file is not valid UTF-8 text; refusing to edit it "
                    "(editing would corrupt its other bytes).")
        except OSError as e:
            return f"ERROR reading {path}: {e}"
        count = content.count(old_string)
        if count == 0:
            return ("ERROR: old_string not found in the file. Read the file first "
                    "and copy the exact text (including whitespace).")
        if count > 1:
            return (f"ERROR: old_string matches {count} times — make it unique by "
                    "including more surrounding context.")
        new_content = content.replace(old_string, new_string)
        return self._persist(path, content, new_content, "edited")

    # -- vision --------------------------------------------------------
    def _describe_image(self, args: dict) -> str:
        path = self._resolve(args.get("path", ""))
        question = (args.get("question") or "Describe this image in detail.").strip()
        if not path.exists():
            return f"ERROR: no such image: {path}"
        if self.ctx.llm is None:
            return "ERROR: vision is not available."
        self.ctx._emit("vision", {"path": str(path), "question": question})
        img = self._downscale_for_vision(path)
        try:
            return self.ctx.llm.vision(img, question)
        except Exception as e:
            return f"ERROR describing image: {e}"
        finally:
            if img != str(path):
                try:
                    os.remove(img)
                except OSError:
                    pass

    @staticmethod
    def _downscale_for_vision(path: Path) -> str:
        """Shrink a large image to <=1024px (macOS `sips`, no deps) so the small
        vision model is fast. Returns the temp path, or the original on failure."""
        try:
            if path.stat().st_size < 400_000:
                return str(path)  # already small
            import tempfile
            tmp = tempfile.mktemp(suffix=".png")
            r = subprocess.run(["sips", "-Z", "1024", str(path), "--out", tmp],
                               capture_output=True, timeout=15)
            if r.returncode == 0 and os.path.exists(tmp):
                return tmp
        except (OSError, subprocess.SubprocessError):
            pass
        return str(path)

    # -- documents (PDF library + OCR) ---------------------------------
    def _inbox_hint(self) -> str:
        try:
            return str(self.ctx.docs.inbox)
        except Exception:
            return "~/.the_term/docs/inbox"

    def _search_documents(self, args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "ERROR: empty query."
        if self.ctx.docs is None:
            return "The document library is disabled (docs_enabled=false)."
        source = (args.get("document") or "").strip() or None
        hits = self.ctx.docs.search(query, source=source)
        self.ctx._emit("docs_search", {"query": query, "hits": len(hits),
                                       "document": source})
        if not hits:
            if self.ctx.docs.count() == 0:
                return (f"The document library is empty. Tell the user to drop files "
                        f"in {self._inbox_hint()} and run `term docs --sync`, or call "
                        "ingest_document with a path.")
            have = ", ".join(self.ctx.docs.names()[:12]) or "(none)"
            return (f"No passage in the library matches that. Ingested documents: "
                    f"{have}. Either the answer isn't in them, or ingest the right "
                    "file first with ingest_document.")
        ctx = self.ctx.docs.format_context(hits, self.ctx.cfg.docs_max_chars)
        return ("Passages from the user's documents (cite the [file p.N] labels "
                "in your answer):\n" + ctx)

    def _ingest_document(self, args: dict) -> str:
        path = (args.get("path") or "").strip()
        if not path:
            return "ERROR: no path provided."
        if self.ctx.docs is None:
            return "The document library is disabled (docs_enabled=false)."
        ocr = (args.get("ocr") or "").strip() or None
        pages = (args.get("pages") or "").strip() or None
        self.ctx._emit("docs_ingest_start", {"path": path, "ocr": ocr, "pages": pages})
        result = self.ctx.docs.ingest(
            self._resolve(path), ocr=ocr, pages=pages,
            progress=lambda done, total, note: self.ctx._emit(
                "docs_progress", {"path": path, "done": done, "total": total,
                                  "note": note}))
        self.ctx._emit("docs_ingest_done", result)
        if result.get("error"):
            return f"ERROR ingesting {result.get('name', path)}: {result['error']}"
        if result.get("skipped"):
            return (f"{result['name']} is already in the library "
                    f"({result.get('chunks', 0)} chunks, {result.get('pages', 0)} pages). "
                    "Use search_documents to query it.")
        note = "; ".join(result.get("notes") or [])
        return (f"Ingested {result['name']}: {result.get('pages', 0)} page(s) → "
                f"{result.get('chunks', 0)} searchable chunk(s) "
                f"[{result.get('method', 'text')}]."
                + (f" Note: {note}." if note else "")
                + " Now call search_documents to answer the question.")

    def _list_documents(self, args: dict) -> str:
        if self.ctx.docs is None:
            return "The document library is disabled (docs_enabled=false)."
        entries = self.ctx.docs.documents()
        if not entries:
            return (f"No documents ingested yet. Files dropped in {self._inbox_hint()} "
                    "are picked up by `term docs --sync`.")
        lines = [f"- {d.get('name')} — {d.get('pages', 0)} page(s), "
                 f"{d.get('chunks', 0)} chunk(s), read via {d.get('method') or 'text'}"
                 for d in entries]
        return f"{len(entries)} document(s) in the library:\n" + "\n".join(lines)

    # -- memory --------------------------------------------------------
    def _search_memory(self, args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "ERROR: empty query."
        if self.ctx.memory is None:
            return "Memory is disabled."
        hits = self.ctx.memory.search(query)
        self.ctx._emit("memory_search", {"query": query, "hits": len(hits)})
        if not hits:
            return "No matching past activity found in memory."
        return self.ctx.memory.format_context(hits, self.ctx.cfg.memory_max_chars)

    # -- learning ------------------------------------------------------
    def _remember(self, args: dict) -> str:
        fact = (args.get("fact") or "").strip()
        if not fact:
            return "ERROR: nothing to remember."
        if self.ctx.lessons is None:
            return "Learning is disabled."
        kind = args.get("kind") or "preference"
        added = self.ctx.lessons.add(fact, kind=kind, source="agent")
        self.ctx._emit("remember", {"fact": fact, "added": added})
        return f"Learned and will apply going forward: {fact}" if added else \
               f"Already knew that: {fact}"

    # -- ask the user for input ---------------------------------------
    def _ask_user(self, args: dict) -> str:
        question = (args.get("question") or "").strip()
        if not question:
            return "ERROR: no question provided."
        if self.ctx.ask is None:
            return ("Cannot ask the user right now (non-interactive). Make a "
                    "reasonable assumption and state it, or ask again in the app.")
        self.ctx._emit("ask", {"question": question})
        answer = (self.ctx.ask(question) or "").strip()
        if not answer:
            return "The user did not provide an answer."
        return f"The user answered: {answer}"

    # -- internet ------------------------------------------------------
    def _web_search(self, args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "ERROR: empty query."
        n = max(1, min(int(args.get("max_results") or 5), 10))
        self.ctx._emit("web_search", {"query": query})
        try:
            from ddgs import DDGS
            results = list(DDGS().text(query, max_results=n))
        except Exception as e:
            return f"ERROR: web search failed ({e}). Check the internet connection."
        if not results:
            return "No web results found."
        out = []
        for r in results[:n]:
            out.append(f"- {r.get('title', '')}\n  {(r.get('body') or '')[:220]}\n"
                       f"  {r.get('href', '')}")
        return "\n".join(out)

    def _fetch_url(self, args: dict) -> str:
        url = (args.get("url") or "").strip()
        if not url:
            return "ERROR: empty url."
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.ctx._emit("fetch_url", {"url": url})
        try:
            import httpx
            resp = httpx.get(url, timeout=15, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0 (the_term)"})
            html = resp.text
        except Exception as e:
            return f"ERROR fetching {url}: {e}"
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            text = " ".join(soup.get_text(separator=" ").split())
        except Exception:
            import re
            text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
        return _truncate(text or "(no readable text)", self.ctx.cfg.max_output_chars)

    # -- task checklist ------------------------------------------------
    def _track_tasks(self, args: dict) -> str:
        items = args.get("tasks") or []
        if not isinstance(items, list) or not items:
            return "ERROR: pass a non-empty tasks list."
        if self.ctx.set_tasks is None:
            return "Task tracking is not available here."
        tasks, marked_running = [], False
        for it in items:
            if not isinstance(it, dict):
                continue
            done = bool(it.get("done"))
            if done:
                status = "done"
            elif not marked_running:      # first unfinished = currently running
                status, marked_running = "running", True
            else:
                status = "pending"
            tasks.append({"text": str(it.get("text", "")).strip(), "status": status})
        self.ctx.set_tasks(tasks)
        done_n = sum(1 for t in tasks if t["status"] == "done")
        return f"Checklist updated: {done_n}/{len(tasks)} done."

