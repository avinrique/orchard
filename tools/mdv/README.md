# mdv — GitHub-style Markdown reader

Read any `.md` file the way it looks in GitHub's preview — in a lightweight
native window (macOS / Linux) or your browser. No Electron.

## Usage

```bash
mdv README.md              # opens a native window
mdv README.md -t           # read in the terminal (full-screen TUI)
mdv README.md -b           # opens in the default browser instead
mdv notes.md -o notes.html # export standalone HTML, no window
mdv README.md -p 7777      # pin the local server port
```

- **Live reload** — edit the file, the view refreshes (scroll position kept).
- **Browse like GitHub** — links to other `.md` files in the same tree render
  too; directories show their `README.md` or a file listing.
- **Auto light/dark** — follows your system appearance.

## Terminal reader (`-t`)

Full-screen pager built on Textual. Over SSH (no display) plain `mdv file.md`
falls back to this automatically; piped output (`mdv -t x.md | less`) degrades
to plain rendered text.

| Keys | Action |
| --- | --- |
| `j`/`k`, arrows, `space`/`b`, PgUp/PgDn | scroll |
| `g` / `G` | top / bottom |
| `t` | toggle table of contents |
| `r` | reload now (it also live-reloads on change) |
| `backspace` | back (after following a link to another `.md`) |
| mouse-select + `Ctrl+C` | copy (OSC 52 + `pbcopy`/`xclip`/`wl-copy`) |
| `q` / `Esc` | quit |

Click links: anchors jump in-page, relative `.md` files open in place,
`https://` links open your browser. Set `TEXTUAL_THEME=textual-light` for a
light theme.

**Images render in the terminal too**: standalone `![alt](src)` / `<img>`
paragraphs show as real images — pixel-perfect in terminals with a graphics
protocol (Ghostty, kitty, iTerm2, WezTerm), colored half-block art elsewhere
(Terminal.app). Remote `https://` images are fetched in the background;
SVGs (e.g. badges) and broken paths degrade to a `🖼 alt` label.

Terminal limitations: footnotes show literally, mermaid renders as a plain
code block.

## What renders

Everything GitHub-flavored Markdown does:

| Feature | Status |
| --- | :---: |
| Tables | ✅ |
| Syntax highlighting | ✅ |
| Task lists | ✅ |
| Footnotes | ✅ |
| ~~Strikethrough~~ & autolinks like https://github.com | ✅ |
| Mermaid diagrams | ✅ (needs network, loads from CDN) |

- [x] code blocks, e.g.

```python
def greet(name: str) -> str:
    """Say hello, GitHub-style."""
    return f"Hello, {name}!"
```

```js
const sum = (xs) => xs.reduce((a, b) => a + b, 0);
console.log(sum([1, 2, 3]));
```

- [ ] an unchecked task, for flavor[^1]

> Blockquotes, `inline code`, and headings with GitHub's anchor ids all work.

```mermaid
graph LR
  A[mdv file.md] --> B{native window?}
  B -- yes --> C[pywebview]
  B -- no --> D[browser]
```

## Install / layout

- Source: `orchard/tools/mdv/` — `install.sh` creates a private venv (`tools/mdv/.venv`) from `requirements.txt`
- CLI: `~/.local/bin/mdv` → `orchard/bin/mdv` → runs `mdv.py` with that venv
- Linux note: the native window needs WebKitGTK
  (`sudo apt install gir1.2-webkit2-4.1 python3-gi`); without it `mdv`
  automatically falls back to the browser.

[^1]: Footnotes render at the bottom, like on GitHub.
