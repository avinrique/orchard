# memscope

Why is my Mac slow? `memscope` answers that from the memory side — how much
pressure macOS is under, which apps actually hold the RAM, and what you can
close to get it back. Plain rules, no AI, no dependencies (Python 3 stdlib).

```
memscope             # dashboard: pressure, RAM breakdown, biggest apps, top tips
memscope relief      # every tip, with the command to run (alias: junk)
memscope free        # dry run of closing the safe ones — add --apply to do it
memscope apps        # memory per app — Chrome + its 40 helpers is one row
memscope top         # biggest processes, classified
memscope watch       # live dashboard
memscope growth      # processes whose memory keeps growing (leaks)
memscope kinds       # what it knows how to classify
memscope --json      # everything, machine-readable
```

## What the dashboard shows

```
  memscope · 16 GB RAM · up 16d · pressure normal

  MEMORY  ███████████████████████░░░░░  13 GB used of 16 GB
     App memory     6.2 GB  ██████░░░░░░░░░░  what running apps hold
     Compressed     4.8 GB  █████░░░░░░░░░░░  23 GB of app data squeezed in
     Wired          2.2 GB  ██░░░░░░░░░░░░░░  macOS kernel, can't be freed
     Cached files   2.0 GB  ██░░░░░░░░░░░░░░  reusable — macOS drops it instantly
     Free           127 MB  ░░░░░░░░░░░░░░░░
  SWAP    ████████████████████████░░░░  5.1 GB of 6.0 GB on the SSD

  ● TIGHT — 23 GB of apps squeezed into 4.8 GB and 5.1 GB on the SSD. That's the lag you feel.
```

The numbers use the same arithmetic as Activity Monitor (`vm_stat`), and
per-process memory is the **footprint** from `top` — compressed and swapped
pages included — not RSS, which badly undercounts once macOS starts
compressing.

## What it recognises

| Kind | Examples | Tip |
|---|---|---|
| `vm` | Docker Desktop, OrbStack, Colima, UTM | stop it — the VM keeps its RAM even with no containers (lists running containers) |
| `ai` | Ollama, LM Studio, llama-server | unload the model (`ollama stop <model>`) or stop the server |
| `db` | Postgres, MongoDB, Redis, MySQL, n8n, Elasticsearch | `brew services stop …` or kill |
| `orphan` | node/python processes whose terminal is gone | kill |
| `devserver` | `next dev`, vite, uvicorn, anything with a listening port | shown with port + age — you decide |
| `lsp` | tsserver, pyright, gopls, rust-analyzer | orphaned ones killed; many live ones = close editor windows |
| `agent` | Claude Code, Codex, opencode, aider sessions (+ their MCP servers) | exit finished sessions |
| `browser` | Chrome & friends (≈ tab and extension count, heaviest tab), Safari | close tabs, Memory Saver |
| `electron` / `app` | Slack, Discord, VS Code… | quit if idle |
| `terminal` | Terminal, iTerm, Warp, Ghostty | scrollback lives in RAM |
| `system` | WindowServer, Spotlight indexing | informational |

It also calls out swap on the SSD, long uptime, and a nearly-full disk
(swap needs room — see `diskscope`).

## Freeing memory

`memscope free` only acts on tiers that are safe: stopping background services
(VMs, local models, databases) and killing orphaned processes. It never touches
the terminal or agent session you're running it from.

```bash
memscope free                  # dry run
memscope free --apply          # asks, then stops/kills, then shows before → after
memscope free --quit           # also quit apps that have been idle
memscope free --only vm,ai     # just these kinds
```

Apps are quit gracefully (`osascript … to quit`, so they can ask to save);
processes get `SIGTERM`, never `SIGKILL`. Apps that are idle by design — VPNs,
password managers, window managers, sync clients — are never quit; add your own
to `~/.config/memscope/keep`, one name per line.

## Leaks

Every dashboard, `relief`, `growth` and `watch` run appends a small snapshot
(processes over 100 MB) to `~/.cache/memscope/history.jsonl`. `memscope growth`
compares the same process (pid + start time) across the last 3 days of
snapshots and reports anything that grew by more than `--min` (default 200 MB)
and is now at least 1.5× the size it was first seen at. Leave `memscope watch`
open for a while to build history quickly.
