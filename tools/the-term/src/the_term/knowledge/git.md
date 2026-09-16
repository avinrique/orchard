# git recipes

Each recipe: **Task → Command → Example → Notes**. Read commands auto-run; commits/pushes ask first.

## See what changed (status + diff)
Command: `git status` then `git diff` (unstaged) / `git diff --staged` (staged)
Example: `git status && git diff --stat`
Notes: `--stat` summarises files/line counts. `git diff <file>` for one file.

## Recent history / log
Command: `git log --oneline -n <N>` · graph: `git log --oneline --graph --all -n 20`
Example: `git log --oneline -n 10`
Notes: `git show <sha>` shows a commit's full diff. `git log -p <file>` = history of one file.

## Stage and commit
Command: `git add <paths>` then `git commit -m "<message>"`
Example: `git add -A && git commit -m "Fix safety classifier"`
Notes: `git add -A` stages everything (incl. deletions). Commit asks for confirmation (mutating). Write clear, imperative messages.

## Create and switch branches
Command: `git switch -c <branch>` (new) · `git switch <branch>` (existing)
Example: `git switch -c feature/cookbook`
Notes: older syntax `git checkout -b`. `git branch` (read) lists branches; `git branch -D <b>` deletes (asks first).

## Push / pull (network — asks first)
Command: `git push` · `git pull`
Example: `git push -u origin feature/cookbook`
Notes: `push` and any `--force` are treated as risky and always confirmed. Never force-push shared branches.

## Undo / discard
Command: unstage `git restore --staged <f>` · discard changes `git restore <f>`
Example: `git restore src/app.py`
Notes: `git restore` (discard) and `git reset --hard` LOSE work — always confirmed. Prefer `git stash` to park changes safely.

## Who changed this line / when
Command: `git blame <file>` · `git log -S '<string>'` (find commit that added/removed a string)
Example: `git log --oneline -S "classify_command"`
Notes: blame is read-only. `-S` "pickaxe" is great for tracking down when code appeared.

## Initialize a repo
Command: `git init` then `git add -A && git commit -m "Initial commit"`
Example: `git init`
Notes: for this project (not yet a git repo), `git init` then a first commit. Add a `.gitignore` first.
