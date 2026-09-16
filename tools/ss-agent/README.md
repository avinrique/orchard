# ss-agent

A local AI screenshot organizer. Watches your Desktop, asks a locally-running
vision model what each screenshot actually contains, then renames and files it
into a category folder.

Nothing leaves your machine — inference runs against [Ollama](https://ollama.com)
on `localhost`.

```
Screenshot 2026-09-15 at 2.31.54 AM.png
  →  ~/Screenshots/design/phone-screen-advertisement.png
```

## How it works

1. A `watchdog` observer watches `~/Desktop` for new image files.
2. Once the file stops growing (screenshots are written incrementally), it is
   base64-encoded and POSTed to `http://localhost:11434/api/generate`.
3. The model replies with exactly two lines — a category and a descriptive slug.
4. The file is moved to `~/Screenshots/<category>/<slug><ext>` and a macOS
   notification fires.

Files are handled strictly one at a time. `watch` is event-driven and processes
each screenshot as it appears; `catchup` snapshots the whole directory up front
and then walks it sequentially.

## Progress output

`catchup` renders a live progress bar with a completed count, elapsed time and
an ETA, and finishes with a per-category summary table:

```
📸 Screenshot 2026-07-08 at 3.59.57 AM.png
  🏷  reference/language-models.png
  → ~/Screenshots/reference/language-models.png  (5.8s)
  Organizing ━━━━━━━━━━━━━━━━━ 3/3 • 0:00:15 elapsed · 0:00:00 left

       Summary
╭───────────┬───────╮
│ Category  │ Files │
├───────────┼───────┤
│ travel    │     2 │
│ reference │     1 │
├───────────┼───────┤
│ total     │     3 │
╰───────────┴───────╯
```

`watch` has no fixed total to count toward, so it shows a live spinner for each
stage (waiting for the file to finish writing, then analyzing) plus a running
session tally, and prints the same summary table on Ctrl+C:

```
📸 Screenshot 2026-09-16 at 1.23.45 PM.png
  🏷  design/figma-homepage-wireframe.png
  → ~/Screenshots/design/figma-homepage-wireframe.png  (6.2s)
  session: 2 organized · reference 1, design 1
```

Categories are a fixed vocabulary:

`code` · `design` · `message` · `reference` · `error` · `social` ·
`documentation` · `shopping` · `meme` · `recipe` · `travel` · `notes` · `other`

Anything the model returns outside that set falls back to `other`. Filename
collisions are resolved with `_1`, `_2`, … suffixes.

## Requirements

- Python 3.10+ (uses `X | Y` type syntax)
- macOS (the notification path shells out to `osascript`; everything else is
  cross-platform)
- Ollama running locally with a vision model pulled

```bash
ollama serve
ollama pull llava:7b
```

## Install

```bash
git clone https://github.com/avinrique/orchard.git
cd orchard && ./install.sh    # creates the venv and links `ss`
```

Configure with environment variables: `SS_WATCH_DIR` (default `~/Desktop`), `SS_OUTPUT_DIR` (default `~/Screenshots`), `SS_MODEL` (default `llava:7b`), `OLLAMA_HOST`.

```bash
# or run it directly
pip install -r requirements.txt
```

## Usage

```bash
python3 main.py status              # show config, verify Ollama + model
python3 main.py catchup --dry-run   # preview the existing Desktop backlog
python3 main.py catchup             # sort the backlog for real
python3 main.py watch               # run as a live daemon (Ctrl+C to stop)
python3 main.py process <file>      # handle one specific image
```

### Flags

| Flag | Applies to | Effect |
| --- | --- | --- |
| `--dry-run`, `-n` | `watch`, `catchup`, `process` | Print the planned move, touch nothing |
| `--all`, `-a` | `catchup` | Include every image on Desktop, not just files named `Screenshot…` / `Screen Shot…` / `Screen Recording…` |

### Configuration

Paths and host are constants at the top of `main.py`. The model is the one knob
exposed via the environment:

```bash
SS_MODEL=moondream python3 main.py watch   # smaller and faster
SS_MODEL=llava:13b  python3 main.py watch  # slower and more accurate
```

| Setting | Default |
| --- | --- |
| Watch directory | `~/Desktop` |
| Output directory | `~/Screenshots` |
| Ollama host | `http://localhost:11434` |
| Model | `llava:7b` (override with `SS_MODEL`) |

## Performance

Roughly 5–15 seconds per screenshot on an M2 MacBook Air with `llava:7b`, so a
backlog of ~70 images takes about ten minutes. `moondream` is noticeably faster
at some cost in filename quality. Always run `catchup --dry-run` first on a
large backlog.

## Notes

- `watch` only reacts to *newly created* files. Screenshots already on the
  Desktop when you start it are never touched — run `catchup` for those.
- Under `--dry-run` nothing moves, so two images that produce the same slug will
  both report the same destination. A real run resolves that with a `_1` suffix.
- If the model call fails (Ollama down, timeout), the file is filed under
  `uncategorized/` with its original name and the run continues.
- Slugs are capped at 60 characters. LLaVA sometimes echoes the prompt's own
  template back instead of describing the image; the parser drops stray
  `CATEGORY`/`FILENAME` header lines and truncates at a word boundary, so a
  runaway response can't produce an unwritable filename.
- Notifications are macOS-only; on other platforms they are skipped silently.
