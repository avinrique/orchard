# orchard CLIs: dev, memscope, diskscope, mdv, ss, tts, stt

Each recipe: **Task → Command → Example → Notes**. Installed into `~/.local/bin` by orchard's `install.sh`.

## dev — live snapshot of the environment
Command: `dev info`
Example: `dev info`
Notes: returns JSON of running services (Docker, Ollama, MongoDB, n8n), installed pip/npm packages, Python/Ollama versions, containers, and active ports. Use this instead of guessing what's installed or running. Read-only.

## dev — status / ports / projects
Command: `dev status` · `dev ports` · `dev projects`
Example: `dev ports`
Notes: `dev status` = services up/down; `dev ports` = which ports are in use; `dev projects` = repos under ~/projects. All read-only.

## dev — free a port / other actions (mutating)
Command: `dev kill_port <port>` · `dev clean` · `dev deploy`
Example: `dev kill_port 3000`
Notes: these change state and ask for confirmation. Prefer `dev port_check <port>` (read) before freeing.

## memscope — why is the Mac slow / what is using RAM
Command: `memscope` · `memscope relief` · `memscope top` · `memscope apps`
Example: `memscope relief`
Notes: dashboard of memory pressure, swap and the biggest apps (helpers grouped), then rule-based tips: idle Docker VM, loaded Ollama models, orphaned dev servers, language servers, browser tabs. Read-only. `memscope free` is a dry run; `memscope free --apply` closes the safe ones (asks first).

## memscope — find leaks
Command: `memscope growth`
Example: `memscope growth --min 300M`
Notes: compares snapshots from earlier runs; lists processes whose memory keeps growing. Read-only.

## diskscope — where did my disk space go
Command: `diskscope` (scan) · `diskscope junk` · `diskscope top` · `diskscope tree`
Example: `diskscope junk`
Notes: scan takes a minute; later commands reuse the cached scan. Shows reclaimable node_modules, build output, venvs, caches, Docker/Ollama data. Read-only.

## diskscope — delete old node_modules / build output (mutating)
Command: `diskscope clean --only <cats> --older <days> [--min <size>] [--exclude <pattern>] --apply`
Example: `diskscope clean --only node_modules,build --older 90`
Notes: dry run unless `--apply`; always show the dry run to the user first. Categories: `diskscope cats`. Permanent exclusions: ~/.config/diskscope/ignore.

## mdv — view Markdown
Command: `mdv <file.md>` · `mdv -t <file.md>` (terminal) · `mdv -b` (browser) · `mdv -o out.html`
Example: `mdv README.md`
Notes: GitHub-style rendering with live reload.

## ss — sort screenshots with a local vision model
Command: `ss watch` · `ss status`
Example: `ss status`
Notes: needs Ollama with a vision model (default llava:7b). Moves screenshots from the Desktop into ~/Screenshots/<category>/.

## tts / stt — offline voice
Command: `tts "text" [-o out.wav] [-v voice]` · `stt <audio> [--json]` · `stt --mic`
Example: `stt meeting.m4a`
Notes: tts uses Kokoro (models in $KOKORO_DIR, default ~/models/kokoro); stt uses faster-whisper.
