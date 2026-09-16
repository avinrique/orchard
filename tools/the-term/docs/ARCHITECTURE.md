# the_term — Architecture

A local, RAG-aware terminal agent on top of Ollama. ~3.7k lines of Python across
15 modules. Everything runs on-device; the only "network" is localhost → Ollama.

---

## 1. Big picture

```
                 ┌──────────────────────────── you (terminal) ───────────────────────────┐
                 │                                                                          │
             cli.py ──► repl.py (interactive)  ──┐                                          │
             cli.py ──► ask / run (one-shot)   ──┤                                          │
                                                 ▼                                          │
                                            agent.py  ── the turn engine ──────────────────┤
                                                 │                                          │
      ┌──────────────┬───────────────┬───────────┼───────────────┬───────────────┐         │
      ▼              ▼               ▼           ▼               ▼               ▼         │
  planner.py     rag.py         memory.py    learning.py     tools.py         llm.py       │
 (task list)  (cookbook/setup) (past turns)  (rules)     (run/read/edit/…)  (Ollama I/O)   │
      │              │               │           │               │               │         │
      │         context.py           │           │           safety.py           │         │
      │      (cards + chunks)        │           │        (risk classifier)      │         │
      └──────────────┴───────────────┴───────────┴───────────────┴───────────────┘         │
                                                 │                                          │
                                                 ▼                                          │
                                              ui.py  ── rich rendering / confirms ──────────┘
                                                 │
                                                 ▼
                                    Ollama (qwen2.5 7B + nomic-embed + llava)
```

State lives in `~/.the_term/` (config, index, memory, sessions, lessons, journal).
The command **cookbook** ships inside the package at `src/the_term/knowledge/`.

---

## 2. Modules

| Module | Lines | Responsibility |
|---|--:|---|
| `cli.py` | 449 | argument parsing + every subcommand (`chat`, `ask`, `run`, `recall`, `summary`, `teach`, `lessons`, `index`, `doctor`, `models`, `config`); server/model prep; unload-on-exit |
| `agent.py` | 496 | the **turn engine**: assemble prompt, tool loop, planning, context-window mgmt, memory recording, learning capture, workspace refresh |
| `tools.py` | 543 | tool schemas + `ToolRunner`: `run_command`, `read_file`, `list_dir`, `search_knowledge`, `dev_snapshot`, `write_file`, `apply_edit`, `describe_image`, `search_memory`, `remember` |
| `safety.py` | 298 | command risk classifier (readonly / mutating / danger) + sensitive-path guard for writes |
| `context.py` | 301 | machine "setup card", **workspace card** (git/project/files), cookbook + source chunking for RAG |
| `repl.py` | 294 | interactive loop (prompt_toolkit) + all slash commands |
| `llm.py` | 249 | Ollama wrapper: server lifecycle + Metal env, streaming chat w/ tools, embeddings, vision, keep_alive/unload |
| `config.py` | 188 | dataclass config, load/save, type-coercion of hand-edits |
| `ui.py` | 226 | rich rendering: streaming markdown, tool panels, diff confirms, plan checklist |
| `learning.py` | 166 | `LessonStore` — distilled rules; teaching-intent detection + extraction |
| `rag.py` | 164 | local vector store (numpy), cosine search, versioned/atomic index |
| `memory.py` | 161 | append-only cross-session memory store + summarise |
| `session.py` | 83 | save/resume conversations + command journal |
| `planner.py` | 69 | decompose a multi-step request into a task list (JSON-schema output) |

---

## 3. A turn, end to end

`agent.run_turn(user_text)`:

```
1. checkpoint = len(history)                 # atomic turn (roll back on error/interrupt)
2. refresh_workspace()                        # git branch/dirty, project type, files
3. turn_commands = []                         # collect what we do (for memory)
4. context = recall(mem) + retrieve(kb)       # only on recall / setup / how-to intent
5. append {user}
6. plan?  looks_multistep → planner.plan() ──► _execute_plan (step-by-step, compacted)
   else  ─────────────────────────────────► _tool_loop
       loop up to max_tool_iters:
         messages = assemble(system + summary + trimmed_history + context + LESSONS)
         llm.stream_chat(messages, tools)      # keep_alive warm during the turn
         if tool_calls: run each via ToolRunner (safety-gated) → append results; continue
         else: final answer → break
7. maybe_summarize()                          # fold old turns if over budget
8. record_memory(user, answer, commands)      # embed + append (embed still warm)
9. maybe_learn(user)                          # distil a rule if user taught one
10. if keep_alive="0": unload chat + embed    # free RAM after the turn
```

**Prompt assembly** (`_assemble`) — dynamic budget so system + summary + context +
history stay under `num_ctx`:

```
[system]  persona + LESSONS(top) + workspace card + machine card
[system]  running summary of earlier turns      (if any)
 …trimmed history (always starts on a user msg; last turn kept whole)…
[system]  reference context: cookbook / memory   (if retrieved this turn)
[system]  standing rules to apply NOW            (lessons, re-stated for recency)
```

---

## 4. Knowledge & memory: four stores

| Store | Where | Lifecycle | Purpose | Injected |
|---|---|---|---|---|
| **Setup card** | built from devtools.json etc. | per session | broad machine awareness | always (system prompt) |
| **Cookbook + setup RAG** | `~/.the_term/index/` (numpy) | rebuilt (versioned) | how to form commands; setup detail | on setup/how-to intent + `search_knowledge` tool |
| **Memory** | `~/.the_term/memory/` (append-only) | grows forever | *what happened* (past turns + commands) | on recall intent + `search_memory` tool |
| **Lessons** | `~/.the_term/lessons.jsonl` | curated (capped) | *rules to apply* (prefs/corrections) | always (top + tail of prompt) |

All embeddings use `nomic-embed-text` with its `search_document:` / `search_query:`
task prefixes; vectors are L2-normalised so a dot product is cosine similarity.
Because nomic compresses scores into a narrow band, retrieval is **intent-gated**
(setup / how-to / recall) rather than threshold-only.

---

## 5. Safety model (`safety.py`)

Every shell command is classified before running:

- **readonly** → auto-runs (`ls`, `git status`, `docker ps`, `lsof`, `find … | xargs wc`).
- **mutating** → confirm first (`git commit`, `npm install`, `curl`, redirects).
- **danger** → always confirm, even in `/yolo` (`rm`, `dd`, `sudo`, `git push`, `$(…)`, fork bombs, recursive chmod).

The classifier parses pipelines (`| || && ; &`), redirections, `xargs` targets,
command substitution, subcommand allowlists (git/docker/npm/…), and version-only
flags — not just the first word. **File writes** (`write_file`/`apply_edit`) reuse
the same rule: sensitive paths (dotfiles, `~/.ssh`, `/etc`, `*.pem`, our own config)
always confirm even in yolo. Anything the classifier can't prove read-only is
treated as at least *mutating*.

---

## 6. Efficiency (Apple Silicon, battery)

- **Model stays warm during a turn** (`keep_alive="5m"` on calls) so the tool loop
  doesn't reload between iterations, then **unloads after the turn** (`keep_alive="0"`).
- When the app starts its own `ollama serve`, it exports `OLLAMA_FLASH_ATTENTION=1`,
  `OLLAMA_KV_CACHE_TYPE=q8_0` (≈½ KV RAM), `OLLAMA_CONTEXT_LENGTH`.
- Bounded `num_predict`, low `temperature` (0.2, for reliable tool calls).
- `term doctor` shows the live posture (model, loaded RAM, FA/KV, battery).

---

## 7. Key design decisions

- **Small model + structure over a big model guessing.** The cookbook (correct
  command syntax) + explicit planning + few-shot examples are what let `qwen2.5`
  form commands well. Default is 7B for reliability; `/lite` drops to 3B.
- **Intent-gated retrieval.** nomic's compressed cosine scores make absolute
  thresholds noisy, so retrieval fires on query intent (setup/how-to/recall).
- **Atomic turns.** A failed/interrupted turn is rolled back so history never ends
  on a dangling tool-call (which Ollama rejects).
- **Learning = prompt rules, not fine-tuning.** Distilled lessons are injected at
  the top *and* tail of the prompt. Conversational rules stick reliably on a 7B;
  command-construction rules are best-effort.

See `MANUAL.md` for usage and `README.md` for the overview.
