# the_term — User Manual

A local terminal agent: chat, run commands from natural language, and it learns +
remembers. Runs fully on your machine via Ollama.

---

## 1. Install & first run

```bash
cd orchard/tools/the-term
uv sync                 # install deps into .venv
uv run term             # start chatting
```

Optional — install it as a global command:

```bash
uv tool install .       # then just `term` from anywhere
```

You do **not** need to start Ollama first — `term` launches `ollama serve` on
demand (and leaves it running; `pkill ollama` to stop it). On first run it builds
a knowledge index from your dev setup + the bundled command cookbook.

**Requirements** (already present on this machine): Ollama with `qwen2.5`,
`qwen2.5:3b`, `nomic-embed-text`, and (for vision) `llava:7b`.

---

## 2. Commands (`term …`)

| Command | What it does |
|---|---|
| `term` / `term chat` | start the interactive agent |
| `term ask "…"` | one-shot question (non-interactive; only auto-runs safe commands) |
| `term ask --yolo "…"` | one-shot, allow state-changing commands |
| `term run "<goal>"` | autonomously **plan + execute** a goal (`--yolo` to allow writes) |
| `term recall "<query>"` | search your **past activity** and summarise it |
| `term summary [-n N]` | summarise your recent activity (default last 30) |
| `term teach "<rule>"` | teach a durable **preference/rule** (no arg = list them) |
| `term lessons [--forget TEXT]` | list learned rules (or forget matching ones) |
| `term index` | (re)build the knowledge index (setup + cookbook) |
| `term doctor` | efficiency/health: model, loaded RAM, flash-attn/KV, battery |
| `term models` | list installed Ollama models |
| `term config [--path]` | print config (or its file path) |

---

## 3. Slash commands (inside `term`)

```
/help                 show help
/reset                clear the conversation
/clear                clear the screen
/context              what it knows now (workspace + machine)
/tools                list available tools
/reindex              rebuild the knowledge index

/model <name>         switch chat model (e.g. /model qwen2.5:3b)
/lite                 switch to the small/fast model (less RAM & power)
/sleep                unload the model from memory now (save battery)
/cwd [path]           show / change the working directory

/save [name]          save this conversation
/resume [name]        restore a saved conversation
/sessions             list saved conversations
/recall <query>       search past activity (memory) and summarise
/summary              summarise recent activity
/learn <text>         teach a durable rule (applied every turn)
/lessons              list learned rules
/forget <text>        forget rules containing <text>

/yolo                 auto-run ALL commands this session (except catastrophic)
/safe                 confirm state-changing commands (default)
/run                  confirm every command
/exit  /quit          leave  (Ctrl-D quits · Ctrl-C stops a reply)
```

---

## 4. How it decides to run a command

Every command is risk-classified:

| Level | Examples | Behaviour |
|---|---|---|
| **read-only** | `ls`, `git status`, `docker ps`, `lsof -i :3000`, `find … \| xargs wc -l` | runs automatically |
| **mutating** | `git commit`, `npm install`, `curl`, writing redirects, `$(…)` | asks first |
| **danger** | `rm`, `dd`, `sudo`, `git push`, `curl \| sh`, fork bombs | always asks, even in `/yolo` |

File writes (`write_file` / `apply_edit`) show a **diff** and confirm; writes to
sensitive paths (`~/.ssh`, `~/.zshrc`, `/etc`, `*.pem`, config) always confirm.

At a confirmation prompt: `y` = yes · `N` = no · `a` = yes and auto-run everything
this session (`/yolo`).

Set the default with `auto_run` in config: `readonly` (default) · `all` · `none`.

---

## 5. Everyday workflows

**Ask it to do something:**
```
› how much disk is docker using, and which project is biggest?
› free whatever is on port 3000
› show me the last 5 commits and what changed in the newest
```

**Multi-step (it plans, then executes step-by-step with ✓):**
```
› check git status, then run the tests, then tell me what failed
```

**Autonomous:**
```
term run "find the largest log files under ~/projects and show their sizes"
```

**Edit a file:**
```
› in src/app.py, rename the function foo to bar        (shows a diff, asks to confirm)
```

**Look at an image:**
```
› what's in the screenshot at ~/Desktop/error.png?
```

---

## 6. Memory — "what did I do?"

Every turn (your question, the answer, and commands run) is embedded into a
persistent store, searchable across sessions.

```
› what command did I use last week to reset the database?
term recall "docker mongo"
term summary -n 50
```

It fires automatically on recall phrasing ("what did I…", "how did we…", "last
time", "earlier"), or call it explicitly. Storage: `~/.the_term/memory/`.

---

## 7. Learning — teach it your preferences

Distilled rules are injected into every prompt, so behaviour changes going forward.

```
term teach "Prefer ripgrep (rg) over grep"
term teach "My main project is ~/projects/my-app"
/learn Always show me git diff before committing
term lessons                       # see what it knows
term lessons --forget ripgrep      # remove a rule
```

It also learns automatically when you say "always / never / from now on …", and the
agent can save a rule itself via its `remember` tool when you correct it.

> **Note:** on the 7B model, *conversational/preference* rules (tone, what to show,
> which tool to prefer) are followed reliably; *command-construction* rules (exact
> flags to add) are best-effort. For hard cases, teach the exact command.

Storage: `~/.the_term/lessons.jsonl` (plain text — you can edit it by hand).

---

## 8. Efficiency & battery

By default the model stays loaded for 5 minutes after a call (`keep_alive: "5m"`;
Ollama unloads it once idle), and Ollama is started with Flash-Attention + q8_0
KV-cache.

- `term doctor` — see current model, what's loaded, and battery state.
- `/lite` — drop to the 3B model (≈2.4 GB vs 4.9 GB) for speed/power.
- `/sleep` — unload models right now.
- Lowest idle RAM? Set `keep_alive` to `"0"` in config (unloads after every turn;
  reloads ~2-4s on the next one).

---

## 9. Configuration

`~/.the_term/config.json` (created on first run; hand-editable — bad values fall
back to defaults). Notable keys:

| Key | Default | Meaning |
|---|---|---|
| `chat_model` / `lite_model` | `qwen2.5:latest` / `qwen2.5:3b` | main / `/lite` model |
| `embed_model` / `vision_model` | `nomic-embed-text:latest` / `moondream:latest` | RAG / vision |
| `num_ctx` | `8192` | context window (KV RAM scales with it) |
| `num_predict` | `1024` | max tokens per reply (battery lever) |
| `temperature` | `0.2` | low = reliable tool calls |
| `keep_alive` | `"5m"` | `"0"` unload each turn · `"5m"` stay warm |
| `flash_attention` / `kv_cache_type` | `true` / `q8_0` | Metal tuning (applied when the app starts Ollama) |
| `auto_run` | `readonly` | `readonly` · `all` · `none` |
| `planning` | `off` | `off` (the tool loop chains steps) · `auto` (pre-plan multi-step requests) |
| `allow_file_edits` / `allow_vision` | `true` / `true` | expose those tools |
| `memory_enabled` / `lessons_enabled` | `true` / `true` | memory / learning |
| `sources` | devtools.json, CLAUDE.md, ~/projects | what gets indexed |

---

## 10. Where things live

```
~/.the_term/
  config.json            settings
  index/                 knowledge index (setup + cookbook)  ·  version-stamped
  memory/                records.jsonl + vecs.npy  (past turns, append-only)
  lessons.jsonl          learned rules (hand-editable)
  sessions/              saved conversations
  journal.md             append-only log of every command run
  repl_history           your input history

src/the_term/knowledge/  the bundled command cookbook (edit to add recipes)
```

---

## 11. Troubleshooting

- **"Ollama is not running"** — set `auto_serve: true` (default) or run `ollama serve`.
- **A model is "not installed"** — `ollama pull qwen2.5` (or `nomic-embed-text`, `llava`).
- **Answers ignore your setup** — `term index` to rebuild; `/context` to see what it knows.
- **Reindex after upgrading** — happens automatically (the index is version-stamped).
- **Too slow on battery** — you chose unload-each-turn; set `keep_alive: "2m"` for snappier.
- **It ran a command as text instead of doing it** — small-model hiccup; ask again.
- **Efficiency env not applied** — they only apply to an Ollama server `term` starts;
  a pre-existing `ollama serve` keeps its own settings. `term doctor` shows status.

See `ARCHITECTURE.md` for how it all fits together.
