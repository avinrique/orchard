# cctok

How many tokens is Claude Code using, and where? `cctok` adds up the `usage`
block on every reply in the transcripts Claude Code already writes to
`~/.claude/projects/`. You get totals per project, per folder, per session and
per subagent, plus each time you hit a plan limit. It is one Python file with
no dependencies, needs no API key, and sends nothing anywhere.

```
cctok                      tokens per project, all time
cctok --since 7d           same, last 7 days (also 24h, 30m, today)
cctok tree                 every folder under ~, subfolders rolled into parents
cctok sessions [text]      recent sessions; filter by project path or title
cctok session <id>         one session: main vs subagents, per model, limit hits
cctok agents <id>          each subagent of a session: tokens, turns, context growth
cctok now                  sessions active in the last 15 minutes
cctok limits               every session/weekly limit hit + tokens used before it
cctok log                  sessions as they ended (exit / clear / logout)
cctok setup [--force]      add the statusline + SessionEnd hook to Claude Code
cctok setup --remove       take them out again
```

## In Claude Code

`cctok setup` adds two entries to `~/.claude/settings.json`:

- **statusLine**: a live line under the prompt.

  ```
  ◆ session 3.3M (agents 113k) · out 48.9k │ ctx 23% │ myproject 14.7B │ today 113M │ 5h 61% 7d 12%
  ```

  It shows this session's tokens (with the subagents' share), output tokens and
  context-window use. Then comes the all-time total for the folder Claude Code
  was started in, today's total across all projects, and how much of the 5-hour
  and weekly plan limits you've used. The limit numbers come from Claude Code
  and only appear on Pro/Max plans. Percentages turn yellow at 50% and red at 80%.
- **SessionEnd hook**: when a session ends, one line goes to
  `~/.claude/token-usage/sessions.jsonl` with its totals and why it ended
  (`exit`, `clear`, `logout`). Read it with `cctok log`.

If you already have a statusLine, setup keeps it and tells you. Pass `--force`
(or install with `FORCE=1 ./install.sh cctok`) to replace it. The old settings
are saved as `settings.json.bak-cctok`.

## Reading the numbers

- **cache-r** (cache reads) is the conversation re-read from the prompt cache on
  every turn. It is cheap per token but is usually 90%+ of the total, because a
  long session re-reads a big context hundreds of times.
- **input / cache-w** are fresh tokens; **output** is what the model wrote,
  including thinking.
- A reply is logged once per content block. cctok counts each message id once,
  including when a resumed session copies earlier messages into a new file.

## Speed

The first run scans every transcript; several GB takes about 20s, using all
cores. After that, results are cached in `~/.claude/token-usage/cache.json`
and only changed files are re-read. The statusline never touches that cache:
it reads only the bytes appended to the current session since its last run
(about 0.15s). It also reads a small `summary.json`, which is rebuilt in the
background when it's more than 10 minutes old.

`CLAUDE_CONFIG_DIR` is honoured if you keep Claude Code's config somewhere else.
