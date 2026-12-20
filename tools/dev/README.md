# dev-env

Dev environment manager for macOS. Manage services, projects, ports, cloud infrastructure, and system monitoring through a unified CLI + TUI + MCP interface.

Usable by humans (terminal), scripts (CLI), and AI agents (MCP).

## Install

```bash
git clone https://github.com/avinrique/orchard.git
cd orchard
./install.sh        # links `dev` + the other orchard tools
tools/dev/setup.sh  # optional: config wizard for dev
```

The setup wizard will:
- Ask for your project/tools/cloud directories
- Auto-detect installed services (Docker, Ollama, containers)
- Write config to `~/.dev-env/config.json`
- Symlink `dev` to your PATH
- Show MCP server config for Claude

## Quick Start

```bash
dev                       # Interactive TUI menu
dev status                # Service status
dev port                  # Smart port map
dev dirty                 # Repos with uncommitted work
dev help                  # All commands
```

## Configuration

Config lives at `~/.dev-env/config.json`. See `config.example.json` for the full format.

### Directories

```json
{
  "projects_dir": "~/projects",
  "tools_dir": "~/tools",
  "cloud_dir": "~/cloud",
  "devtools_path": "~/orchard/tools/dev/devtools.json"
}
```

### Services

Services are fully configurable. Add any Docker container, Homebrew service, or desktop app:

```json
{
  "services": [
    { "name": "docker", "type": "desktop", "app": "Docker", "check": "pgrep -x com.docker.backend" },
    { "name": "ollama", "type": "process", "port": "11434", "start_cmd": "ollama serve" },
    { "name": "mongodb", "type": "docker", "container": "mongodb", "port": "27017", "depends": "docker", "shell": "mongosh" },
    { "name": "redis", "type": "docker", "container": "redis", "port": "6379", "depends": "docker", "shell": "redis-cli" },
    { "name": "postgres", "type": "docker", "container": "pg", "port": "5432", "depends": "docker", "shell": "psql" }
  ]
}
```

**Service types:**

| Type | Start | Stop | Example |
|------|-------|------|---------|
| `desktop` | `open /Applications/X.app` | `osascript quit` | Docker Desktop |
| `brew` | `brew services start` | `brew services stop` | Any Homebrew-managed daemon |
| `docker` | `docker start <container>` | `docker stop <container>` | MongoDB, Redis, Postgres |
| `process` | Custom `start_cmd` | Custom `stop_cmd` or `pkill` | Ollama (`ollama serve`), any process |

**Service fields:**

| Field | Description |
|-------|-------------|
| `name` | Service identifier (used in CLI: `dev start <name>`) |
| `type` | How to manage it: `desktop`, `brew`, `docker`, `process` |
| `port` | Port number (shown in port map) |
| `container` | Docker container name |
| `app` | macOS app name (for desktop type) |
| `depends` | Start dependency first (e.g. `docker`) |
| `check` | Custom command to check if running (exit 0 = running) |
| `shell` | Shell command for container exec (e.g. `mongosh`, `psql`) |
| `log` | Path to log file |
| `start_cmd` / `stop_cmd` | Custom start/stop commands (for process type) |

## CLI Commands

### Services

```bash
dev start <service>       # start (any configured service, or 'all')
dev stop <service>
dev restart <service>
dev toggle <service>      # start if stopped, stop if running
dev status                # all services
dev logs <service> [-f]   # view logs (-f to follow)
```

### Port Management

```bash
dev port                  # smart port map (project -> port)
dev port check <port>     # availability + conflict info
dev port free [base]      # next free port
dev port register <n> <p> # manual mapping
dev port unregister <n>
```

### Projects

```bash
dev open <name>           # cd into project (fuzzy match)
dev run <name>            # run entry point
dev dirty                 # repos with uncommitted work
dev size                  # rank by disk usage
dev size <name>           # detailed breakdown
dev update-all            # git pull all repos
dev clone <url> [cat]     # clone into projects dir
dev init <tmpl> <name>    # scaffold (next/fastapi/express/flutter/python)
```

### System

```bash
dev system                # CPU, RAM, disk
dev system live           # live monitor (2s refresh)
dev top                   # process monitor
dev disk                  # disk usage breakdown
dev tokens [today|7d]     # Claude Code tokens per folder (needs cctok)
dev tokens list           # flat per-project table (also: sessions, now, limits)
dev ip                    # network info
dev docker stats          # container stats
```

### Environment

```bash
dev env                   # Python/Node versions
dev env python <ver>      # switch Python (pyenv)
dev search <query>        # search installed tools
dev tools [--refresh]     # show / regenerate the tool inventory (devtools.json)
dev models                # Ollama models
dev info                  # full env snapshot
```

### Maintenance

```bash
dev doctor                # health check tools
dev backup                # snapshot packages
dev clean                 # preview cleanup
dev clean -f              # actually clean (docker prune, stale node_modules, caches)
dev serve [port]          # instant HTTP server
dev deploy [prod]         # Vercel deploy
```

## Interactive TUI

`dev` without arguments opens a full menu with arrow-key navigation (15 sections). `q` to go back, `Ctrl+C` to exit.

## MCP Server

The MCP server exposes 35 tools to AI agents. Setup for Claude:

```json
{
  "mcpServers": {
    "dev-env": {
      "command": "node",
      "args": ["/path/to/orchard/tools/dev/mcp-server/index.js"]
    }
  }
}
```

See `mcp-server/API.md` for full tool documentation.

## Glass HUD overlay

Frameless transparent Electron overlay with real `backdrop-filter` blur, pinned top-right, always on top. Shows services / ports / dirty repos / system at a glance and lets you toggle services with a click. Shells out to `dev context` for live data.

```bash
cd overlay
npm install
npm start
```

**Global shortcuts:**
- `Cmd+Ctrl+J` — toggle show / hide (Cmd+Ctrl+D is reserved by macOS for Look Up)
- `Cmd+Ctrl+G` — ghost mode (click-through, so the overlay floats above your work but ignores the mouse)

**While focused:**
- `/` — focus the console (type any `dev` subcommand, Enter to run)
- `Esc` — hide (or blur the console if you're typing)
- `r` — force refresh
- `1`–`9` — toggle the Nth service
- click a service row — start / stop that service
- click a PID — copy to clipboard

**Console panel:** the CONSOLE panel at the bottom runs any `dev` subcommand — `status`, `port check 3000`, `dirty`, `doctor`, `clean`, `open foo`, `help`, etc. — and prints the output inline. `↑/↓` walks history, `Ctrl+L` or `clear` wipes the output. Shell metacharacters are rejected (this is the `dev` CLI, not a free-form shell). Long-running commands like `system live` or `logs -f` won't stream — they'll buffer and time out at 60s; use the terminal for those.

Drag the title bar to move. Window position resets on each launch. The overlay runs the `dev.sh` it ships next to; to point it at a different one, start it with `DEV_BIN=/path/to/dev npm start`.

### Alternative: Hammerspoon HUD

`hammerspoon/dev-hud.lua` is a zero-Electron fallback — a translucent canvas overlay (no real frosted blur) that's faster to install if you already use Hammerspoon. No symlink needed: append the two lines from `hammerspoon/init.example.lua` to your `~/.hammerspoon/init.lua` (its `package.path` points at `~/orchard/tools/dev/hammerspoon` — edit that path if your clone lives elsewhere), then "Reload Config". Default hotkey: `Cmd+Ctrl+J` (`Cmd+Ctrl+D` is reserved by macOS for Look Up).

## Files

| File | Purpose |
|------|---------|
| `dev.sh` | Core CLI (~4700 lines zsh), symlinked to `~/.local/bin/dev` |
| `mcp-server/index.js` | MCP server (35 tools for AI agents) |
| `mcp-server/API.md` | Full API documentation |
| `devtools.json` | System tool inventory |
| `setup.sh` | Interactive installer |
| `config.example.json` | Config template |
| `overlay/` | Electron glass HUD overlay (`npm start`) |
| `hammerspoon/dev-hud.lua` | Alt: Hammerspoon HUD (no Electron dep, no real blur) |
| `hammerspoon/init.example.lua` | Wiring snippet for `~/.hammerspoon/init.lua` |
| `~/.dev-env/config.json` | Your config (created by setup) |
| `~/.dev_ports.json` | Port registry |
| `~/.dev-env/recent` | Recently accessed projects |
| `~/.dev-env/backups/` | Environment snapshots |
