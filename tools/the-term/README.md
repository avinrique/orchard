# the_term

A local, RAG-aware **terminal agent** powered by Ollama. It chats, and it *acts* —
turning natural language into shell commands (safely), editing files, seeing images,
**remembering** what you did across sessions, and **learning** your preferences.

Everything runs on your machine. No cloud, no API keys.

```
› how much disk is docker using, and which of my projects is the biggest?
$ docker system df
$ du -sh ~/projects/* | sort -h | tail -5
…answers with the real numbers…

› what command did I use earlier to check a port?
🧠 memory: 1 match
You used `lsof -i :11434` earlier to see what was on that port.
```

📖 **[User Manual](docs/MANUAL.md)** · 🏗 **[Architecture](docs/ARCHITECTURE.md)**

---

## What it does

- **Chat** — ordinary Q&A, fully local.
- **Act** — calls a `run_command` tool to do things: git, docker, tests, your
  `dev` / `memscope` / `diskscope` CLIs, file inspection, builds — from plain English.
- **Plans multi-step work** — "do X, then Y, then Z" becomes a visible checklist,
  executed one step at a time (✓ as it goes).
- **Knows how to form commands** — a bundled **command cookbook** (shell, macOS,
  git, docker, python/node, your custom CLIs) is indexed, so it retrieves correct
  syntax instead of guessing. "how do I free a port on mac" → the real `lsof` recipe.
- **Edits files & sees images** — `write_file`/`apply_edit` (diff + confirm) and
  `describe_image` via local `llava`/`moondream`.
- **Talks & listens (optional, offline)** — `/voice` speaks replies aloud via
  **Kokoro** TTS, `/say` reads any text, `/listen` records the mic and
  transcribes it with **faster-whisper** to send as your message. Enable with the
  `voice` extra (see Install); all on-device, no cloud.
- **Remembers across sessions** — every turn (what you asked, what it did, commands
  run) goes into a persistent **memory RAG**. Ask *"what did I do about X?"* and it
  recalls; `term recall` / `term summary` search and summarise.
- **Learns your preferences** — teach it rules (`term teach "prefer ripgrep"`) that
  it applies on every future turn; it also captures rules when you say "always/never…".
- **Context-aware** — every prompt carries the current **workspace** (git branch/dirty,
  project type, files), the **machine** card, date, and cwd.
- **Safe by default** — read-only commands auto-run; state-changing ones ask; destructive
  ones always ask, even in yolo. File writes to sensitive paths always confirm.
- **Efficient on battery** — model unloads when idle (`keep_alive`), Flash-Attention +
  q8_0 KV-cache, bounded generation. `term doctor` shows the posture.

---

## Models

| Role | Model | Why |
|---|---|---|
| chat / agent | `qwen2.5:latest` (7B) | native Ollama tool-calling |
| lite (`/lite`) | `qwen2.5:3b` | ~half the RAM/power on demand |
| embeddings | `nomic-embed-text` | RAG (cookbook, memory) |
| vision | `moondream:latest` | `describe_image` (small enough to sit beside the chat model) |
| fallback | `qwen2.5:latest` | tool-calling capable (dolphin3 is **not**) |

---

## Install

```bash
cd orchard/tools/the-term
uv sync              # install deps
uv run term          # start  (or: uv tool install .  → then `term`)
```

Ollama doesn't need to be running first — `term` starts it on demand and builds
the knowledge index on first run.

**Optional voice (offline TTS/STT):** install the extra and drop the Kokoro model
files in `~/models/kokoro/`:

```bash
uv tool install --reinstall --editable . \
  --with kokoro-onnx --with soundfile --with faster-whisper --with sounddevice
brew install espeak-ng   # phonemiser for Kokoro
# models: kokoro-v1.0.onnx + voices-v1.0.bin -> ~/models/kokoro/
#   (github.com/thewh1teagle/kokoro-onnx releases)
```

Without them, `/say` `/voice` `/listen` simply report unavailable — the agent is
unaffected.

## Quickstart

```bash
term                    # interactive agent — full-screen app (click tool panels to expand)
term chat --classic     # the plain scrolling REPL instead of the app
term ask "…"            # one-shot question
term run "<goal>"       # autonomously plan + execute
term recall "<query>"   # search your past activity
term teach "<rule>"     # teach a durable preference
term doctor             # efficiency/health at a glance
```

Full command + slash-command reference, config, and workflows are in the
**[User Manual](docs/MANUAL.md)**.

---

## Safety in one table

| Level | Examples | Behaviour |
|---|---|---|
| read-only | `ls`, `git status`, `docker ps`, `lsof`, `find … \| xargs wc -l` | auto-runs |
| mutating | `git commit`, `npm install`, `curl`, writing redirects, `$(…)` | asks first |
| danger | `rm`, `dd`, `sudo`, `git push`, `curl \| sh`, fork bombs | always asks, even in `/yolo` |

The classifier parses pipelines, redirects, `xargs` targets, command substitution
and subcommand allowlists — not just the first word. Anything it can't prove
read-only is treated as at least *mutating*.

---

## How it works (short version)

```
you → repl/cli → agent (the turn engine) → Ollama (qwen2.5, tool-calling)
                    │
                    ├─ tools: run_command · read/write/edit · describe_image
                    │         search_knowledge · search_memory · remember
                    ├─ four stores: setup card · cookbook RAG · memory · lessons
                    ├─ planner: multi-step → checklist → step-by-step execution
                    ├─ safety: read-only auto-runs, else confirm
                    └─ context: workspace (git/project/files) + machine, every turn
```

- Retrieval is **intent-gated** (setup / how-to / recall) because `nomic-embed`
  compresses cosine scores — an absolute threshold alone is noisy.
- The model stays **warm during a turn** and **unloads after** it (battery).

Deeper dive: **[Architecture](docs/ARCHITECTURE.md)**.

---

## Layout

```
src/the_term/            15 modules (~3.7k lines)
src/the_term/knowledge/  the bundled command cookbook (add your own recipes)
docs/                    MANUAL.md · ARCHITECTURE.md
~/.the_term/             config · index · memory · lessons · sessions · journal
```

## Limitations

It's a **7B local model**: it occasionally merges two plan steps, confabulates in a
final summary, or applies exact command-flag rules unreliably. Conversational rules,
tool selection, and read-only actions are solid. `/lite` (3B) trades quality for
speed; a future `ollama pull qwen3:4b` is a good step up if needed.
