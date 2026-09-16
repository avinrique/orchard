# Python, uv, Node — project & package recipes

Each recipe: **Task → Command → Example → Notes**. Installs are mutating (ask first).

## Run a Python file / one-liner
Command: `python3 <file>` · `python3 -c '<code>'`
Example: `python3 -c "import sys; print(sys.version)"`
Notes: on this machine `python3` = 3.13. Running a script executes arbitrary code, so it asks for confirmation.

## uv: the preferred Python project/runner (this project uses uv)
Command: run in a project `uv run <cmd>` · add dep `uv add <pkg>` · sync `uv sync`
Example: `uv run python -m pytest`
Notes: `uv run` uses the project's `.venv` automatically. `uv add` edits pyproject + lockfile (mutating). `uv tree` shows deps (read).

## pip: inspect installed packages
Command: `pip list` · `pip show <pkg>` · `pip freeze`
Example: `pip show numpy`
Notes: prefer `uv` for installs in projects. `pip install` is mutating.

## Node: version, run, package scripts
Command: `node -v` · `node <file>` · `npm run <script>`
Example: `npm run build`
Notes: `npm ls` lists installed (read). `npm install <pkg>` is mutating and runs lifecycle scripts — asks first.

## Run tests
Command: Python `uv run pytest -q` · Node `npm test`
Example: `uv run pytest -q`
Notes: read the failing output before proposing fixes. Add `-k <name>` to run a subset (pytest).

## Create/inspect a virtual env (non-uv)
Command: `python3 -m venv .venv` then `source .venv/bin/activate`
Example: `python3 -m venv .venv`
Notes: with uv you rarely need this — `uv run` and `uv sync` manage `.venv` for you.

## Format / lint (if configured)
Command: `uv run ruff check .` · `uv run ruff format .`
Example: `uv run ruff check src`
Notes: only if the project declares ruff. `ruff format` rewrites files (mutating).
