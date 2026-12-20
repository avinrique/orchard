#!/usr/bin/env python3
"""mdv — GitHub-style Markdown reader (CLI + GUI) for macOS and Linux.

Renders a Markdown file the way GitHub's preview does (GFM tables, task
lists, strikethrough, autolinks, footnotes, syntax-highlighted code,
mermaid diagrams, auto light/dark) and shows it in a lightweight native
window (pywebview) or the default browser. Live-reloads when the file
changes on disk. Links to other .md files in the same tree are rendered
too, so you can browse a repo's docs like on GitHub.
"""

import argparse
import html
import mimetypes
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.tasklists import tasklists_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
MD_SUFFIXES = {".md", ".markdown", ".mdown", ".mkd"}
_MD_PUNCT = re.compile(r"[!-/:-@\[-`{-~]")  # anything Markdown lets you escape

# ---------------------------------------------------------------- rendering


def _highlight(code: str, lang: str, attrs: str) -> str:
    if lang == "mermaid":
        # Returned as-is (starts with <pre>) so mermaid.js can pick it up.
        return f'<pre class="mermaid">{html.escape(code)}</pre>'
    if not lang:
        return ""
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return ""
    return pygments_highlight(code, lexer, HtmlFormatter(nowrap=True))


def make_parser() -> MarkdownIt:
    md = MarkdownIt(
        "gfm-like",
        {"html": True, "linkify": True, "highlight": _highlight},
    )
    md.use(tasklists_plugin)
    md.use(footnote_plugin)
    md.use(anchors_plugin, max_level=6)
    return md


def _pygments_css(style: str, scope: str) -> str:
    # Keep only per-token rules; the bare-selector rule would fight the
    # pre/code backgrounds that github-markdown-css already sets.
    defs = HtmlFormatter(style=style).get_style_defs(scope)
    return "\n".join(line for line in defs.splitlines() if f"{scope} ." in line)


GITHUB_CSS = (ASSETS_DIR / "github-markdown.css").read_text()
HIGHLIGHT_CSS = (
    _pygments_css("vs", ".markdown-body pre")
    + "\n@media (prefers-color-scheme: dark) {\n"
    + _pygments_css("github-dark", ".markdown-body pre")
    + "\n}"
)

PAGE_CSS = """
body { margin: 0; }
.markdown-body {
  box-sizing: border-box;
  min-height: 100vh;
  max-width: 1012px;
  margin: 0 auto;
  padding: 32px;
}
@media (max-width: 767px) { .markdown-body { padding: 16px; } }
.markdown-body pre.mermaid { background: transparent; text-align: center; }
.mdv-pre { position: relative; }
.mdv-copy {
  position: absolute; top: 8px; right: 8px;
  display: flex; align-items: center; justify-content: center;
  width: 28px; height: 28px; padding: 0;
  border: 1px solid var(--borderColor-default, #d1d9e0);
  border-radius: 6px;
  background: var(--bgColor-default, #fff);
  color: var(--fgColor-muted, #59636e);
  cursor: pointer;
  opacity: 0; transition: opacity .1s ease-in;
}
.mdv-pre:hover .mdv-copy, .mdv-copy:focus-visible { opacity: 1; }
.mdv-copy:hover { color: var(--fgColor-default, #1f2328); }
.mdv-copy.copied, .mdv-copy.copied:hover { color: var(--fgColor-success, #1a7f37); opacity: 1; }
.mdv-copy svg { fill: currentColor; }
"""

APP_JS = """
(() => {
  const ICON_COPY = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 0v1.5A1.75 1.75 0 0 1 9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z"></path><path d="M5 1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z"></path></svg>';
  const ICON_CHECK = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.751.751 0 0 1 .018-1.042.751.751 0 0 1 1.042-.018L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z"></path></svg>';
  const ICON_LINK = '<svg class="octicon octicon-link" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="m7.775 3.275 1.25-1.25a3.5 3.5 0 1 1 4.95 4.95l-2.5 2.5a3.5 3.5 0 0 1-4.95 0 .751.751 0 0 1 .018-1.042.751.751 0 0 1 1.042-.018 1.998 1.998 0 0 0 2.83 0l2.5-2.5a2.002 2.002 0 0 0-2.83-2.83l-1.25 1.25a.751.751 0 0 1-1.042-.018.751.751 0 0 1-.018-1.042Zm-4.69 9.64a1.998 1.998 0 0 0 2.83 0l1.25-1.25a.751.751 0 0 1 1.042.018.751.751 0 0 1 .018 1.042l-1.25 1.25a3.5 3.5 0 1 1-4.95-4.95l2.5-2.5a3.5 3.5 0 0 1 4.95 0 .751.751 0 0 1-.018 1.042.751.751 0 0 1-1.042.018 1.998 1.998 0 0 0-2.83 0l-2.5 2.5a1.998 1.998 0 0 0 0 2.83Z"></path></svg>';

  // GitHub-style hover anchors on headings (markup that github-markdown-css
  // already knows how to style).
  document.querySelectorAll('h1[id],h2[id],h3[id],h4[id],h5[id],h6[id]').forEach(h => {
    const a = document.createElement('a');
    a.className = 'anchor';
    a.href = '#' + h.id;
    a.setAttribute('aria-hidden', 'true');
    a.innerHTML = ICON_LINK;
    h.prepend(a);
  });

  // Copy button on every code block.
  document.querySelectorAll('.markdown-body pre').forEach(pre => {
    if (pre.classList.contains('mermaid')) return;
    const wrap = document.createElement('div');
    wrap.className = 'mdv-pre';
    pre.parentNode.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'mdv-copy';
    btn.title = 'Copy';
    btn.innerHTML = ICON_COPY;
    btn.addEventListener('click', async () => {
      const text = (pre.querySelector('code') || pre).innerText.replace(/\\n$/, '');
      try {
        await navigator.clipboard.writeText(text);
      } catch (e) {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.cssText = 'position:fixed;opacity:0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      btn.innerHTML = ICON_CHECK;
      btn.classList.add('copied');
      setTimeout(() => { btn.innerHTML = ICON_COPY; btn.classList.remove('copied'); }, 1500);
    });
    wrap.appendChild(btn);
  });

  // External links: open in the system browser from the native window,
  // in a new tab from a regular browser.
  const native = document.body.dataset.native === '1';
  document.addEventListener('click', e => {
    const a = e.target.closest('a[href]');
    if (!a) return;
    let url;
    try { url = new URL(a.href, location.href); } catch (err) { return; }
    if (!/^https?:$/.test(url.protocol) || url.origin === location.origin) return;
    if (native) {
      e.preventDefault();
      fetch('/__open?url=' + encodeURIComponent(url.href));
    } else {
      a.target = '_blank';
      a.rel = 'noopener';
    }
  });
})();
"""

RELOAD_JS = """
(() => {
  const p = document.body.dataset.path;
  let last = document.body.dataset.mtime;
  const saved = sessionStorage.getItem('mdv-scroll');
  if (saved !== null) {
    window.scrollTo(0, +saved);
    sessionStorage.removeItem('mdv-scroll');
  }
  setInterval(async () => {
    try {
      const r = await fetch('/__mtime?p=' + encodeURIComponent(p));
      const t = await r.text();
      if (last && t !== last) {
        sessionStorage.setItem('mdv-scroll', window.scrollY);
        location.reload();
      }
      last = t;
    } catch (e) { /* server gone; stop bothering it */ }
  }, 500);
})();
"""

MERMAID_JS = """
<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
  mermaid.initialize({
    startOnLoad: true,
    theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "default",
  });
</script>
"""

_parser = make_parser()


def render_page(text: str, title: str, url_path: str = "/", mtime: str = "",
                live: bool = True, native: bool = False) -> str:
    body = _parser.render(text)
    mermaid = MERMAID_JS if 'class="mermaid"' in body else ""
    reload_js = f"<script>{RELOAD_JS}</script>" if live else ""
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{html.escape(title)}</title>
<style>{GITHUB_CSS}</style>
<style>{HIGHLIGHT_CSS}</style>
<style>{PAGE_CSS}</style>
</head>
<body class="markdown-body" data-path="{html.escape(url_path, quote=True)}" data-mtime="{mtime}" data-native="{'1' if native else '0'}">
{body}
{mermaid}<script>{APP_JS}</script>
{reload_js}
</body>
</html>"""


# ------------------------------------------------------------------- server


def make_handler(base_dir: Path, root_file: Path, native: bool = False):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _resolve(self, url_path: str) -> Path | None:
            if url_path in ("", "/"):
                return root_file
            try:
                target = (base_dir / url_path.lstrip("/")).resolve()
            except ValueError:  # NUL byte in the path
                return None
            if not target.is_relative_to(base_dir):
                return None  # path traversal attempt
            return target

        def _is_root(self, target: Path) -> bool:
            # the file named on the command line is read as Markdown even
            # without a .md suffix (README, notes.txt), unless its type says
            # it is something else (an image, an HTML page)
            if (mimetypes.guess_type(str(target))[0] or "text/plain") != "text/plain":
                return False
            # by identity, not spelling: the filesystem may ignore case
            try:
                return target == root_file or target.samefile(root_file)
            except OSError:
                return False

        def _send(self, status: int, content: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            parsed = urlsplit(self.path)
            url_path = unquote(parsed.path)

            if url_path == "/__open":
                query = parse_qs(parsed.query)
                url = query.get("url", [""])[0]
                if url.startswith(("http://", "https://")):
                    webbrowser.open(url)
                return self._send(200, b"ok", "text/plain")

            if url_path == "/__mtime":
                query = parse_qs(parsed.query)
                target = self._resolve(query.get("p", ["/"])[0])
                stamp = ""
                if target and target.is_file():
                    stamp = str(target.stat().st_mtime_ns)
                return self._send(200, stamp.encode(), "text/plain")

            target = self._resolve(url_path)
            if target is None or not target.exists():
                return self._send(404, b"not found", "text/plain")

            if target.is_dir():
                if not url_path.endswith("/"):
                    # without the slash, relative links inside the page
                    # would resolve against the parent directory
                    self.send_response(301)
                    self.send_header(
                        "Location", "/" + quote(url_path.lstrip("/")) + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                readme = next(
                    (target / n for n in ("README.md", "readme.md", "index.md")
                     if (target / n).is_file()), None)
                if readme:
                    target = readme
                else:
                    return self._send(200, self._listing(target, url_path),
                                      "text/html; charset=utf-8")

            if target.suffix.lower() in MD_SUFFIXES or self._is_root(target):
                rel = "/" + str(target.relative_to(base_dir))
                page = render_page(
                    target.read_text(errors="replace"),
                    target.name,
                    url_path=rel if url_path != "/" else "/",
                    mtime=str(target.stat().st_mtime_ns),
                    native=native,
                )
                return self._send(200, page.encode(), "text/html; charset=utf-8")

            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            return self._send(200, target.read_bytes(), ctype)

        def _listing(self, directory: Path, url_path: str) -> bytes:
            rows = []
            if directory != base_dir:
                rows.append("- [..](..)")
            for entry in sorted(directory.iterdir(), key=lambda e: (e.is_file(), e.name.lower())):
                if entry.name.startswith("."):
                    continue
                slash = "/" if entry.is_dir() else ""
                label = _MD_PUNCT.sub(r"\\\g<0>", entry.name + slash)
                rows.append(f"- [{label}]({quote(entry.name)}{slash})")
            # name the directory that is listed, never the request path:
            # the path is attacker-chosen text and the parser has html on
            rel = directory.relative_to(base_dir).as_posix()
            shown = re.sub(r"\s+", " ", "/" if rel == "." else f"/{rel}/")
            text = (f"<h3><code>{html.escape(shown)}</code></h3>\n\n"
                    + "\n".join(rows))
            return render_page(text, shown, live=False).encode()

    return Handler


# ---------------------------------------------------------------------- cli


def gui_available() -> bool:
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be a number, 0-65535")
    return port


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="mdv",
        description="Read a Markdown file with GitHub-style rendering, in a "
                    "native window or the browser. Live-reloads on change.",
    )
    ap.add_argument("file", help="markdown file to read")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("-b", "--browser", action="store_true",
                      help="open in the default browser instead of a native window")
    mode.add_argument("-t", "--tui", action="store_true",
                      help="read in the terminal (full-screen TUI)")
    ap.add_argument("-p", "--port", type=_port, default=0,
                    help="port for the local server (default: random free port)")
    ap.add_argument("-o", "--export", metavar="OUT.html",
                    help="write a standalone HTML file and exit (no window)")
    ap.add_argument("--width", type=int, default=1080, help="window width")
    ap.add_argument("--height", type=int, default=860, help="window height")
    args = ap.parse_args()

    md_file = Path(args.file).expanduser().resolve()
    if not md_file.is_file():
        print(f"mdv: file not found: {args.file}", file=sys.stderr)
        return 1

    if args.export:
        out = Path(args.export).expanduser()
        out.write_text(render_page(md_file.read_text(errors="replace"),
                                   md_file.name, live=False))
        print(f"wrote {out}")
        return 0

    if args.tui or (not args.browser and not gui_available()
                    and sys.stdin.isatty()):
        if not args.tui:
            print("mdv: no display detected; opening terminal reader",
                  file=sys.stderr)
        from mdv_tui import run_tui
        return run_tui(md_file)

    base_dir = md_file.parent
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", args.port),
            make_handler(base_dir, md_file, native=not args.browser))
    except OSError as exc:
        print(f"mdv: can't listen on port {args.port}: "
              f"{exc.strerror or exc}", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    if not args.browser:
        try:
            import webview
            webview.create_window(md_file.name, url,
                                  width=args.width, height=args.height,
                                  text_select=True, zoomable=True)
            webview.start()
            return 0
        except Exception as exc:
            print(f"mdv: native window unavailable ({exc}); "
                  f"falling back to browser", file=sys.stderr)

    webbrowser.open(url)
    print(f"mdv: serving {md_file.name} at {url}  (Ctrl-C to quit)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
