# Shell basics (zsh / macOS) — how commands are formed

Each recipe: **Task → Command → Example → Notes**. Commands run in zsh on macOS.

## List files, including hidden ones, with details
Command: `ls -lah [dir]`
Example: `ls -lah ~/projects`
Notes: `-l` long, `-a` all (dotfiles), `-h` human sizes. `ls -laht` sorts by newest.

## Find files by name recursively
Command: `find <dir> -type f -name '<glob>'`
Example: `find . -type f -name '*.py'`
Notes: quote the glob so the shell doesn't expand it. `-iname` = case-insensitive. Add `-maxdepth 2` to limit depth.

## Search file contents recursively
Command: `rg '<pattern>' <dir>` (ripgrep, fast) or `grep -rn '<pattern>' <dir>`
Example: `rg -n "TODO" src`
Notes: `rg` respects .gitignore and is much faster. `-n` line numbers, `-i` ignore case, `-l` list files only.

## Count lines / files (exclude deps!)
Command: `find <dir> -name '<glob>' -not -path '*/.venv/*' -not -path '*/node_modules/*' | wc -l`
Example: `find . -name '*.py' -not -path '*/.venv/*' | wc -l`
Notes: for "how many files in the project", EXCLUDE `.venv`, `node_modules`, `.git` — otherwise you count thousands of dependency files. Prefer searching `src` directly. `xargs wc -l` sums line counts; `| wc -l` counts files.

## Show the first / last N lines of a file
Command: `head -n <N> <file>` / `tail -n <N> <file>`
Example: `tail -n 50 server.log`
Notes: `tail -f <file>` follows a growing log live (Ctrl-C to stop).

## Pipe, filter, and sort
Command: `<cmd> | grep <x> | sort | uniq -c | sort -rn`
Example: `cat access.log | grep 404 | wc -l`
Notes: `|` feeds stdout into the next command. `sort -rn` = reverse numeric. `uniq -c` needs sorted input.

## Redirect output to a file (this WRITES — will ask for confirmation)
Command: `<cmd> > file` (overwrite) or `<cmd> >> file` (append)
Example: `echo "export X=1" >> ~/.zshrc`
Notes: `>` truncates the file first; `>>` appends. `2>&1` merges stderr into stdout. `>/dev/null` discards output.

## Environment variables
Command: `echo $VAR` / `export VAR=value` / `env | grep VAR`
Example: `echo $PATH | tr ':' '\n'`
Notes: `export` sets it for child processes. `printenv` also prints them. Persist in `~/.zshrc`.

## Disk usage of a directory
Command: `du -sh <dir>` (total) or `du -sh <dir>/* | sort -h`
Example: `du -sh ~/projects/* | sort -h | tail -10`
Notes: `-s` summary, `-h` human. `df -h` shows free space per mounted volume.

## Which command / where is a binary
Command: `which <cmd>` or `type <cmd>`
Example: `which python3`
Notes: `type` also reveals aliases and functions. `command -v <cmd>` is script-safe.

## Make a command keep running / not block
Command: `<cmd> &` (background) — but prefer running foreground and reading output.
Notes: for the agent, prefer short non-interactive commands. Avoid interactive pagers (`less`, `top`, `vim`); use `cat`, `ps`, `head` instead.
