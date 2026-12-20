# diskscope

Disk usage analyzer for a developer Mac. Answers "where did my 156 GB go" and,
more usefully, "which of it can I delete without breaking anything".

```
diskscope            # scan + dashboard  (alias: dsk)
diskscope tree       # drill down through folders, TreeSize style
diskscope files      # biggest individual files
diskscope types      # usage by file extension
diskscope dupes      # find byte-identical files
diskscope junk       # what's reclaimable, grouped by kind
diskscope clean      # dry run — add --apply to delete
diskscope report     # HTML dashboard in the browser
diskscope top -n 30  # biggest folders from the last scan
diskscope cats       # what it knows how to classify
```

## Drilling down

`diskscope tree` walks the folder hierarchy the way TreeSize does — every
folder over 1 MB, each with its share of its parent:

```
$ diskscope tree ~/Library --depth 2
    41 GB  100.0%  ▾ Library                      230,379
    22 GB   53.3%    ▾ Application Support        117,800
    12 GB   52.9%      ▸ Claude                    43,389
   7.8 GB   35.7%      ▸ Google                    49,228
   7.0 GB   17.1%    ▾ Containers                  25,475
   6.5 GB   93.6%      ▸ com.docker.docker            123
```

Reclaimable folders are leaves — you can see a `node_modules`, not open it.
`--depth` and `--width` control how much expands.

## Duplicates

`diskscope dupes` finds byte-identical files in three passes: group by size,
then hash the first and last 64 KB, then hash in full only where that still
collides. Caches, build output and `node_modules` are skipped — duplicates in
there are real but not something you would ever delete one at a time.

```bash
dsk dupes                    # your home folder, files over 1 MB
dsk dupes ~/Downloads --min 10M
dsk dupes --cached           # reuse the last run
```

One honest caveat: on APFS, a file copied in Finder or with `cp` is often a
*clone* that shares its blocks with the original. Both report their full size,
so the "wasted" figure is an upper bound — deleting a clone may free less than
it claims.

Pure Python 3 stdlib. `./install.sh diskscope` from the orchard root links it,
or symlink `diskscope.py` onto your PATH yourself:

```bash
ln -sf "$PWD/diskscope.py" ~/.local/bin/diskscope
ln -sf "$PWD/diskscope.py" ~/.local/bin/dsk
```

## The app

`DiskScope.app` is the same engine in a native macOS window — a WKWebView
running the report UI with a Python bridge, so you tick rows and hit **Delete**
instead of copying `rm -rf` lines. It shares the CLI's scan cache, so whichever
one you ran last is what the other opens with.

Six tabs: **Overview** (capacity, biggest folders, reclaimable by kind),
**Folder tree** (expand in place or drill in), **Map** (treemap — area is disk
usage, click to descend), **Files & types**, **Duplicates** (run the hunt from
the window, tick the copies to drop) and **Cleanup**.

```bash
./build.sh                      # → dist/DiskScope.app
cp -R dist/DiskScope.app /Applications/
```

Building needs a framework Python (pyenv's is not one) plus two packages:

```bash
/opt/homebrew/opt/python@3.13/bin/python3.13 -m venv .build-venv
.build-venv/bin/pip install pywebview pyinstaller
```

The bundle is ~24 MB and ad-hoc signed — enough for Gatekeeper to open it
locally, not enough to distribute. The app is a separate binary from your
terminal, so **it needs its own Full Disk Access grant** to see everything.

## How it measures

Disk **blocks** (`st_blocks × 512`), not `st_size` — the same number `du` and
Finder report, so APFS compression and sparse files don't inflate the total.
`--apparent` switches to file sizes if you want them.

It never crosses a filesystem boundary, never follows symlinks, and skips
`/System`, `/Volumes`, iCloud Drive and `~/Library/CloudStorage` (touching those
would trigger downloads). Unreadable folders are counted and reported — grant
Terminal Full Disk Access for a complete picture.

A full home scan is ~35 s for 15M files, threaded 8 ways. Results cache to
`~/.cache/diskscope/scan.json`, so `top` / `junk` / `clean` / `report` are instant.

## Safety tiers

Every reclaimable folder is tagged, and the tag drives what `clean` will touch:

| Tier | Meaning | Examples |
|---|---|---|
| `safe` | regenerates on its own | app & browser caches, `__pycache__`, DerivedData, package-manager caches, logs, Trash |
| `rebuild` | one command restores it | `node_modules`, virtualenvs, `dist`/`build`/`.next`/`target` |
| `review` | might be real data | Docker disk image, Ollama models, iOS backups, Xcode archives, Mail |

`clean` refuses to delete `review` items no matter what flags you pass — `junk`
marks them `[manual]` and prints the right command instead (`docker system
prune`, `ollama rm`, …).
It also refuses anything outside your home directory, and never touches a
`node_modules` / `build` / `venv` that belongs to installed software — editor
extensions (VS Code, Cursor…), Claude Desktop extensions, global npm installs,
Homebrew packages or `.app` bundles. Those only look like project output;
deleting them breaks the app. A `build` / `dist` / `out` / `target` that holds
files tracked in git is skipped too: someone committed it, so it is source.
(A folder like that outside any git repo can't be told apart — check
`clean`'s dry-run list before adding `--apply`.)

Staleness comes from sibling activity, not the folder's own mtime: a
`node_modules` is "idle 90d" when nothing else in the project has been touched
for 90 days, which is the signal you actually want.

## Typical use

```bash
dsk                                   # look
dsk clean --tier safe                 # dry run: caches only
dsk clean --tier safe --apply         # costs nothing to restore

dsk clean --only node_modules --older 90        # dry run: dead projects
dsk clean --only node_modules --older 90 --apply

dsk report                            # tick boxes, copy the rm -rf lines
```

Filters: `--only <categories>` `--tier safe|rebuild` `--older N`
`--min 500M` `--exclude <pattern>` `--all`.

Keep things out permanently with `~/.config/diskscope/ignore` — one pattern
per line, plain text matches anywhere in the path, `*`/`?` make it a glob.
Useful for tools you run every day but never edit (they look "untouched"):

```
~/tools/my-mcp-server
*/clients/*/node_modules
```
 Nothing deletes without `--apply`, and `--apply` still
asks you to type `yes` unless you add `--yes`.

## The HTML report

`diskscope report` writes a self-contained page to
`~/.cache/diskscope/report.html` and opens it: capacity breakdown, ranked
folders, reclaimable grouped by kind and safety, then a filterable table where
ticking rows generates the exact `rm -rf` commands. Light and dark.

## Scanning something else

```bash
dsk scan ~/projects --min 10M     # just your code
dsk scan / --min 1G               # everything you have permission to read
```

Default roots: `~`, `/Applications`, `/Library/Caches`, `/opt/homebrew`.

## Requirements

macOS, Python 3.9+. No third-party packages.
