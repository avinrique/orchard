# orchard 🍎

**A developer's toolkit for macOS.** Find out why your Mac is slow and where
your disk went, manage local dev services from one command, and use local AI
from the terminal. Everything runs on your machine; nothing is sent anywhere.

```
orchard
   ● dev        dev environment — services, ports, projects, system (+ MCP server)
   ● memscope   why the Mac is slow — RAM pressure, what to close
   ● diskscope  where the disk went — node_modules, caches, cleanup
   ● mdv        GitHub-style Markdown viewer (window, browser or terminal)
   ● ss         sort screenshots with a local vision model
   ● tts        offline text-to-speech (Kokoro)
   ● stt        offline speech-to-text (faster-whisper)
   ● speak      type lines, hear them (macOS say)
   ● cctok      Claude Code token usage — per project, session, statusline
   ● term       local terminal agent on Ollama
```

## Install

```bash
git clone https://github.com/avinrique/orchard.git ~/orchard
cd ~/orchard
./install.sh            # core: orchard, dev, memscope, diskscope, mdv, ss, speak, cctok
./install.sh all        # + tts/stt (large ML deps), the-term, dev's MCP server
./install.sh mdv voice  # pick tools
```

Tools are symlinked into `~/.local/bin` (set `BIN_DIR` to change it). Python
tools with dependencies each get a private `.venv` inside the repo, so nothing
is installed globally. Existing commands with the same name are left alone
unless you pass `FORCE=1`. The installer never starts services or adds login
items. `./install.sh --uninstall` removes the links.

**Requirements:** macOS (Apple Silicon or Intel), Python 3.10+, zsh (default
on macOS). Optional: Node.js (MCP server, overlay), [Ollama](https://ollama.com)
(`ss`, `term`), [uv](https://docs.astral.sh/uv/) (`term`), Docker.

## The tools

### memscope: why is my Mac slow?

```bash
memscope            # pressure, where RAM went, biggest apps, what to close
memscope relief     # every tip with the exact command
memscope free       # dry run; --apply stops idle VMs/models/DBs, kills orphans
memscope growth     # leaks: processes that keep growing between runs
```

Knows about Docker's VM (and whether any containers are actually running),
Ollama models loaded in RAM, forgotten dev servers, orphaned node/python
processes, duplicate language servers, Chrome (≈ tabs, heaviest tab), Electron
apps and piles of coding-agent sessions and their MCP servers. No AI, just rules.
→ [tools/memscope](tools/memscope/README.md)

### diskscope: where did my disk go?

```bash
diskscope                                        # scan + dashboard
diskscope junk                                   # reclaimable, grouped by kind
diskscope clean --only node_modules --older 90   # dry run: dead projects
diskscope clean --only node_modules --older 90 --apply
diskscope report                                 # HTML dashboard with treemap
```

It sorts space into *safe* (caches), *rebuild* (node_modules, venvs, build
output) and *review* (Docker images, models, backups), and it never deletes
review items. Age is measured from the last activity in each project. It skips
anything that belongs to installed software, such as editor extensions or
global npm packages. There's also a native `DiskScope.app` (`tools/diskscope/build.sh`).
→ [tools/diskscope](tools/diskscope/README.md)

### dev: your dev machine from one command

```bash
dev                     # arrow-key TUI
dev start|stop docker   # services: docker, ollama, mongodb, n8n (configurable)
dev port check 3000     # who owns a port; dev port free → next free one
dev dirty               # every repo with uncommitted work
dev size                # projects ranked by disk usage
dev context             # compact JSON snapshot for AI agents
```

Also includes an **MCP server** that gives Claude and other agents 35 tools
(services, ports, projects, logs, system), a frosted-glass Electron overlay and
a Hammerspoon HUD. → [tools/dev](tools/dev/README.md)

### mdv: read Markdown like GitHub renders it

```bash
mdv README.md        # native window, live reload
mdv README.md -t     # full-screen terminal reader (with images)
mdv notes.md -o notes.html
```
→ [tools/mdv](tools/mdv/README.md)

### ss: screenshots that file themselves

Watches your Desktop, asks a local vision model (Ollama + LLaVA) what each
screenshot shows, then renames it and moves it into `~/Screenshots/<category>/`.
Configure it with `SS_WATCH_DIR`, `SS_OUTPUT_DIR`, `SS_MODEL` and `OLLAMA_HOST`.
→ [tools/ss-agent](tools/ss-agent/README.md)

### tts / stt / speak: offline voice

```bash
tts "build finished"              # Kokoro, fully offline
tts "hello" -v am_michael -o hi.wav
stt meeting.m4a                   # faster-whisper
stt --mic                         # record until Ctrl+C, then transcribe
speak                             # type lines, macOS says them
```

`tts` needs the two Kokoro model files in `$KOKORO_DIR` (default
`~/models/kokoro`); the installer prints the download commands.

### cctok: where your Claude Code tokens went

```bash
cctok                 # tokens per project, all time   (--since today / 7d / 5h)
cctok tree            # every folder, subfolders rolled into their parents
cctok sessions        # recent sessions: length, subagents' share, live / limit / ended
cctok limits          # each session/weekly limit you hit + what you burned before it
cctok setup           # add the statusline + session-end log to Claude Code
```

It reads the transcripts Claude Code already keeps in `~/.claude/projects`; no
API key, nothing sent anywhere. If Claude Code is installed, the installer runs
`cctok setup`, which puts a live line under the prompt:

```
◆ session 3.3M (agents 113k) · out 48.9k │ ctx 23% │ myproject 14.7B │ today 113M │ 5h 61% 7d 12%
```

An existing statusLine is kept unless you install with `FORCE=1`; `dev tokens`
and dev's Projects menu show the same numbers.
→ [tools/cctok](tools/cctok/README.md)

### term: a local terminal agent

A terminal agent that runs on Ollama and uses RAG over your machine. It
classifies every command by risk before running it, remembers lessons, and can
plan multi-step jobs. It knows the other orchard tools.
→ [tools/the-term](tools/the-term/README.md)

## One entry point

Every tool also works through `orchard`:

```bash
orchard mem relief
orchard disk junk
orchard doctor     # which dependencies are present
orchard update     # git pull + re-run the installer
```

## Safety notes

- **Deleting and killing are opt-in.** `diskscope clean` and `memscope free`
  are dry runs until you add `--apply`, and then they still confirm (unless you
  also pass `--yes`). `dev clean` is a preview until you add `-f`, which then
  runs without a further prompt, and in dev's Ports menu pressing Enter on a
  port kills that process.
- **dev's cloud helpers** read `~/.ssh/config` and PEM keys from your cloud
  directory to build `ssh` commands. They're local only, but think about which
  agents you give the MCP server to.
- **cctok edits `~/.claude/settings.json`** (statusLine + a SessionEnd hook)
  and keeps a backup next to it as `settings.json.bak-cctok`.
  `cctok setup --remove` or `./install.sh --uninstall` takes both out.
- **State lives outside the repo:** `~/.dev-env/`, `~/.cache/diskscope/`,
  `~/.cache/memscope/`, `~/.the_term/`, `~/.claude/token-usage/`. `devtools.json` (your machine's tool
  inventory) is generated locally by `dev tools --refresh` and gitignored.

## Layout

```
bin/            orchard dispatcher + launchers for venv-based tools
install.sh      links tools into ~/.local/bin, builds venvs
tools/
  dev/          dev.sh (zsh), setup.sh, mcp-server/, overlay/, hammerspoon/
  memscope/     memscope.py        — stdlib only
  diskscope/    diskscope.py, html_report.py, app.py (native app)
  mdv/          mdv.py, mdv_tui.py
  ss-agent/     main.py
  voice/        tts, stt, speak
  cctok/        cctok             — stdlib only
  the-term/     uv project
```

## Contributing

Issues and PRs are welcome. Each tool is self-contained in `tools/<name>`, so
changes stay isolated. Please keep `memscope` and `diskscope` free of
third-party dependencies.

## License

[MIT](LICENSE). Bundled third-party files are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
