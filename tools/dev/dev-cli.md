# dev CLI Reference

**Location:** `~/.local/bin/dev` → `orchard/tools/dev/dev.sh`

## Services

| Service | Runtime | Port | Dependencies |
|---------|---------|------|-------------|
| Docker | Desktop app | — | None |
| Ollama | Process (`ollama serve`) | 11434 | None |
| MongoDB | Docker container | 27017 | Docker |
| n8n | Docker container | 5678 | Docker |

```bash
dev start <service>       # start (docker, ollama, mongodb, n8n, all)
dev stop <service>        # stop
dev restart <service>     # stop + start
dev toggle <service>      # start if stopped, stop if running
dev status                # check all services
dev logs <service> [-f]   # view logs (-f = follow)
```

## Port Management

```bash
dev port                  # smart port map (project → port)
dev port check <port>     # check availability + conflict info
dev port free [base]      # next free port from base (default 3000)
dev port register <n> <p> # map project name to port
dev port unregister <n>   # remove mapping
```

## Projects

```bash
dev open <name>           # cd into project by name
dev run <name>            # run project entry point
dev update-all            # git pull all repos
dev init <tmpl> <name>    # scaffold (next/fastapi/express/flutter/python)
```

## System & Monitoring

```bash
dev system                # CPU, RAM, disk snapshot
dev system live           # live monitor (2s refresh, Ctrl+C to exit)
dev top                   # live process monitor
dev disk                  # disk usage breakdown
dev tokens [today|7d]     # Claude Code tokens per folder (needs cctok)
dev tokens list           # flat per-project table (also: sessions, now, limits)
dev ip                    # network info
dev docker stats          # container stats
```

## Environment & Lookup

```bash
dev env                   # Python/Node/Dart versions
dev env python <ver>      # switch Python (pyenv)
dev search <query>        # search devtools.json
dev models                # Ollama models
dev info                  # full env JSON snapshot
```

## Maintenance

```bash
dev doctor                # health check all tools
dev backup                # snapshot to ~/.dev-env/backups/
dev deploy [prod]         # Vercel deploy
```

## Interactive Menu

```bash
dev                       # open TUI
```

Navigation: `↑↓` navigate, `→`/`Enter` select, `←`/`q` back

### Menu Structure

```
⚡ Dev Manager
├── Services          start/stop/restart/logs/shell
├── Ports             smart port map, kill processes
├── Cloud             AWS/Azure/GCP/Vercel/SSH keys
├── Projects          git workflows, branches, stash, run
│   └── Recent        auto-tracked last 5 projects
├── Tools             ~/tools/ repos
├── Ollama            list/pull/delete models
├── Inventory         browse devtools.json categories
├── Network           IP, WiFi, Tailscale
├── System            live CPU/RAM/disk monitor
├── Disk              storage breakdown
├── Claude Tokens     Claude Code tokens per folder / session
├── n8n               workflows, logs, browser
├── Doctor            health check
├── Info              full env snapshot
└── Help              command reference
```
