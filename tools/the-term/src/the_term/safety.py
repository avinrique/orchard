"""Classify a shell command's risk so the agent knows when to ask first.

Levels (increasing risk):
  * readonly  — inspection only; safe to auto-run
  * mutating  — changes state / installs / sends things; confirm by default
  * danger    — potentially destructive; always confirm, even in "yolo" mode

The classifier is deliberately conservative: anything it cannot prove is
read-only is treated as at least ``mutating`` so it gets a confirmation prompt.
"""

from __future__ import annotations

import os
import re
import shlex

READONLY = "readonly"
MUTATING = "mutating"
DANGER = "danger"

# Commands (leading token of a pipeline segment) that only read state.
_READONLY_CMDS = {
    "ls", "ll", "la", "pwd", "cd", "echo", "printf", "cat", "bat", "head", "tail",
    "less", "more", "wc", "nl", "grep", "egrep", "fgrep", "rg", "ag", "find", "fd",
    "tree", "stat", "file", "date", "cal", "whoami", "id", "groups", "uname",
    "hostname", "uptime", "df", "du", "free", "vm_stat", "ps", "pgrep", "env",
    "printenv", "which", "type", "command", "whereis", "dirname", "basename",
    "realpath", "readlink", "sort", "uniq", "cut", "column", "tr",
    "jq", "yq", "xxd", "hexdump", "man", "tldr", "history", "sw_vers", "sysctl",
    "true", "false", "test", "seq", "glow", "diff", "comm", "md5", "shasum",
    "ping",  # bounded network probe, read-only
    # macOS read-only inspection
    "lsof", "system_profiler", "mdfind", "mdls", "ipconfig", "pbpaste",
    "vm_stat", "iostat", "networkQuality",
}

# Interpreters/binaries that are read-only ONLY when just asked for version/help
# (running them with a script/args executes arbitrary code -> confirm).
_VERSION_ONLY_BINS = {
    "node", "python", "python3", "ruby", "php", "deno", "bun", "java", "rustc",
    "tsc", "dart", "flutter", "gcc", "clang", "make",
}
_VERSION_FLAGS = {"--version", "-v", "-V", "version", "--help", "-h", "help"}

# Subcommand-aware tools: first positional arg decides read vs write.
# Deliberately conservative — tools with easy write subcommands (gh, vercel, ...)
# are left OUT so every one of their invocations gets a confirmation.
_SUBCOMMAND_READONLY = {
    "git": {"status", "log", "diff", "show", "branch", "remote",
            "describe", "rev-parse", "ls-files", "ls-remote", "blame", "shortlog",
            "reflog", "whatchanged", "cat-file", "grep", "count-objects"},
    "docker": {"ps", "images", "logs", "inspect", "stats", "version", "info",
               "top", "diff", "history", "search"},
    "kubectl": {"get", "describe", "logs", "top", "explain", "api-resources"},
    "ollama": {"list", "ps", "show"},
    "brew": {"list", "info", "outdated", "search", "deps", "leaves", "config", "doctor"},
    "dev": {"info", "status", "ports", "projects", "logs", "system", "doctor",
            "disk", "size", "ip", "context", "tools", "dirty", "search"},
    # NB: 'audit' omitted on purpose — `npm audit fix` mutates dependencies.
    "npm": {"list", "ls", "view", "info", "outdated", "show", "why", "root",
            "prefix", "ping", "doctor", "search", "fund"},
    "pnpm": {"list", "ls", "view", "info", "outdated", "why", "root"},
    "yarn": {"list", "info", "why", "outdated"},
    "pip": {"list", "show", "freeze", "check", "index", "debug"},
    "pip3": {"list", "show", "freeze", "check", "index", "debug"},
    "uv": {"tree", "version"},
    "go": {"version", "env", "list", "doc", "vet"},
    "cargo": {"tree", "search", "metadata"},
    "aws": {"help"},
    "conda": {"list", "info"},
    # macOS subcommand tools: only their read forms auto-run
    "diskutil": {"list", "info", "activity"},
    "defaults": {"read", "read-type", "domains", "find"},
    "launchctl": {"list", "print", "blame", "dumpstate", "print-disabled"},
}

# Regexes for genuinely destructive / high-blast-radius operations.
_DANGER_PATTERNS = [
    r"\brm\b", r"\brmdir\b", r"\bunlink\b",  # any file deletion -> always confirm
    r"\bdd\b\s",                          # dd
    r"\bmkfs\b", r"\bfdisk\b", r"\bnewfs\b",
    r"diskutil\s+(erase|reformat|partition)",
    r":\(\)\s*\{",                        # fork bomb :(){ :|:& };:
    r">\s*/dev/sd", r">\s*/dev/disk", r"of=/dev/",
    # any recursive perm/owner change (-R anywhere, also inside -Rf / -fR)
    r"\bch(mod|own)\b[^|;&]*\s-\w*(?-i:R)",
    r"\bsudo\b", r"\bsu\b\s",
    r"\bshutdown\b", r"\breboot\b", r"\bhalt\b", r"\bpoweroff\b",
    r"\bkillall\b", r"\bpkill\b", r"\bkill\b\s+-9\s+1\b",
    r"(curl|wget)\b[^|]*\|\s*(sudo\s+)?(\S*/)?(sh|bash|zsh)\b",   # curl | sh
    r"\bgit\b[^|]*\b(push)\b[^|]*(--force|-f)\b",
    r"\bgit\b\s+reset\s+--hard", r"\bgit\b\s+clean\s+-\w*f",
    r"\bdocker\b\s+system\s+prune", r"\bdocker\b\s+(rm|rmi)\b[^|]*-\w*f",
    r">\s*/(etc|usr|bin|sbin|System|Library)\b",
    r"\bfind\b[^|]*-delete\b", r"\bfind\b[^|]*-exec\s+rm\b",
    r"\btruncate\b", r"\bshred\b",
    r"\bnpm\b\s+publish", r"\bvercel\b[^|]*\bdeploy\b", r"\bvercel\b[^|]*--prod",
    r"\bgit\b\s+push\b",
]

# External side effects worth an explicit confirm even though not destructive.
_ALWAYS_CONFIRM_PATTERNS = [
    r"\bssh\b\s", r"\bscp\b", r"\brsync\b",
]

# Case-insensitive: macOS's default filesystem is, so `RM -rf x` runs /bin/rm.
_DANGER_RE = [re.compile(p, re.IGNORECASE) for p in _DANGER_PATTERNS]
_CONFIRM_RE = [re.compile(p) for p in _ALWAYS_CONFIRM_PATTERNS]

# Operators that separate pipeline/command segments. Includes a lone background
# `&` (but not `&&`, `|&`, or fd-dup redirections like `2>&1` / `&>file`), so a
# command hidden after `&` is still classified. `>|` is a (clobbering) redirect,
# not a pipe, so it must not split.
_SEG_SPLIT = re.compile(r"&&|\|\||\|&|(?<!>)\||;|\n|(?<![<>&])&(?![>&])")
# Redirection to a real file (not /dev/null, not fd-dup like 2>&1) => writes.
# No leading-whitespace anchor, so `echo x>~/.zshrc` (no space) is also caught.
_WRITE_REDIRECT = re.compile(r"\d*>>?\s*(?!/dev/null)(?!&\d)\S")
# Command / process substitution — the inner command executes, so a segment that
# contains it can never be assumed read-only from its leading token alone.
# (`$((` arithmetic expansion is excluded — it does not run commands.)
# `=(…)` is zsh's temp-file process substitution.
_SUBST = re.compile(r"\$\((?!\()|`|<\(|>\(|=\(")
# find(1) actions that execute commands or write files.
_FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete",
                 "-fprint", "-fprint0", "-fprintf", "-fls"}
# git subcommands that both list (read) and act (write) depending on args.
# (stash/notes/worktree are intentionally NOT read-only — a bare `git stash`
# mutates — so they fall through to a confirmation.)
_GIT_GUARDED = {"branch", "tag", "remote", "reflog"}
# Mutating flags that need NO positional target (delete/rename/create all take a
# name, so the len(positional)==1 rule already catches those). These are the
# extra ones that mutate the *current* ref with no argument.
_GIT_MUT_FLAGS = {"-d", "-D", "--delete", "--move", "--force", "--prune",
                  "--edit-description", "--set-upstream-to", "--unset-upstream"}


def _first_tokens(segment: str) -> list[str]:
    seg = segment.strip()
    # strip leading env assignments like FOO=bar cmd
    while re.match(r"^\w+=\S*\s+\S", seg):
        seg = seg.split(None, 1)[1] if " " in seg else ""
    try:
        import shlex
        toks = shlex.split(seg, comments=True, posix=True)
    except ValueError:
        toks = seg.split()
    return toks


def _cmd_token_is_readonly(cmd: str, toks: list[str]) -> bool:
    """Whether a bare command token (given its full token list) is read-only."""
    if cmd in _SUBCOMMAND_READONLY:
        positional = [t for t in toks[1:] if not t.startswith("-")]
        if not positional:
            return all(t in _VERSION_FLAGS for t in toks[1:] if t.startswith("-"))
        return positional[0] in _SUBCOMMAND_READONLY[cmd]
    if cmd in _VERSION_ONLY_BINS:
        rest = toks[1:]
        return len(rest) > 0 and all(t in _VERSION_FLAGS for t in rest)
    return cmd in _READONLY_CMDS


# xargs flags that consume the following token as their value.
_XARGS_VALUE_FLAGS = {"-n", "-P", "-I", "-L", "-d", "-a", "-s", "-E", "--max-args",
                      "--max-procs", "--replace", "--max-lines", "--delimiter"}


def _xargs_is_readonly(toks: list[str]) -> bool:
    """`xargs <cmd> …` is read-only iff the command it invokes is read-only."""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t.startswith("-"):
            # skip a value that belongs to this flag, when applicable
            base = t.split("=", 1)[0]
            if base in _XARGS_VALUE_FLAGS and "=" not in t:
                i += 2
            else:
                i += 1
            continue
        # first non-flag token is the command xargs will run
        return _cmd_token_is_readonly(t, toks[i:])
    return True  # bare `xargs` with no command echoes stdin -> read-only


def _git_is_readonly(toks: list[str]) -> bool:
    positional = [t for t in toks[1:] if not t.startswith("-")]
    flags = [t for t in toks[1:] if t.startswith("-")]
    if not positional:
        return all(f in _VERSION_FLAGS for f in flags)
    sub = positional[0]
    if sub in _GIT_GUARDED:
        if sub == "remote" and len(positional) >= 2 and positional[1] in ("show", "get-url"):
            return True
        if sub == "reflog" and len(positional) >= 2 and positional[1] == "show":
            return True
        # otherwise read-only only as a bare listing: no target name, no mut flag
        # (a positional after the subcommand means create/delete/move/etc.)
        return len(positional) == 1 and not any(f in _GIT_MUT_FLAGS for f in flags)
    return sub in _SUBCOMMAND_READONLY["git"]


def _segment_is_readonly(segment: str) -> bool:
    toks = _first_tokens(segment)
    if not toks:
        return True  # empty segment (e.g. trailing ;)
    cmd = toks[0]
    # writing redirection makes any command mutating
    if _WRITE_REDIRECT.search(segment):
        return False
    if cmd == "xargs":
        return _xargs_is_readonly(toks)
    if cmd == "git":
        return _git_is_readonly(toks)
    if cmd == "find":
        # find is read-only only without command-executing / file-writing actions
        return not any(t in _FIND_ACTIONS for t in toks)
    if cmd == "pmset":
        # only the `-g` (get) form reads; `pmset sleepnow`/`-a …` change state
        return "-g" in toks
    if cmd == "scutil":
        # `--get`/`--dns`/`--proxy` read; `--set` mutates
        return not any(t == "--set" for t in toks)
    if cmd in _SUBCOMMAND_READONLY:
        positional = [t for t in toks[1:] if not t.startswith("-")]
        if not positional:
            # only flags (or nothing): read-only if they're just help/version
            flags = [t for t in toks[1:] if t.startswith("-")]
            return all(f in _VERSION_FLAGS for f in flags)
        return positional[0] in _SUBCOMMAND_READONLY[cmd]
    if cmd in _VERSION_ONLY_BINS:
        rest = toks[1:]
        return len(rest) > 0 and all(t in _VERSION_FLAGS for t in rest)
    if cmd == "sed":
        # transform/print is read-only; in-place (-i) writes. (awk/perl are full
        # interpreters and are deliberately NOT treated as read-only.)
        return "-i" not in toks and not any(t.startswith("-i") for t in toks)
    if cmd in ("curl", "wget", "http", "https", "nc", "ncat", "telnet"):
        return False  # network side effects unknown -> confirm
    return cmd in _READONLY_CMDS


def classify_command(command: str) -> tuple[str, str]:
    """Return (level, reason)."""
    cmd = command.strip()
    if not cmd:
        return READONLY, "empty command"

    for rx in _DANGER_RE:
        if rx.search(cmd):
            return DANGER, f"matches destructive pattern: {rx.pattern}"

    for rx in _CONFIRM_RE:
        if rx.search(cmd):
            return MUTATING, "has external side effects (network / messaging)"

    # A command/process substitution runs its own inner command, which the
    # leading-token analysis below cannot see — never auto-run it.
    if _SUBST.search(cmd):
        return MUTATING, "contains command/process substitution"

    segments = [s for s in _SEG_SPLIT.split(cmd) if s.strip()]
    if segments and all(_segment_is_readonly(s) for s in segments):
        return READONLY, "read-only inspection"

    return MUTATING, "changes state or is not a known read-only command"


# Paths where an unattended file write is dangerous — always confirm, even in
# auto_run='all' (mirrors the DANGER-never-autorun rule for shell commands).
_SENSITIVE_WRITE = [
    re.compile(r"^/(etc|usr|bin|sbin|System|Library|private|var|opt|Applications)\b"),
    re.compile(r"/\.(ssh|gnupg|aws|kube|config/gcloud)/"),
    re.compile(r"/\.(zshrc|zshenv|zprofile|bashrc|bash_profile|profile|gitconfig|"
               r"netrc|npmrc|pypirc|zsh_history|bash_history)$"),
    re.compile(r"/\.the_term/"),           # our own config/state
    re.compile(r"/(LaunchAgents|LaunchDaemons)/"),
    re.compile(r"\.(pem|key)$"),           # private keys
]


def is_sensitive_write_path(path: str) -> bool:
    """True if writing to this path should always require confirmation."""
    try:
        p = os.path.abspath(os.path.expanduser(str(path)))
    except (OSError, ValueError):
        return True  # can't reason about it -> be safe
    return any(rx.search(p) for rx in _SENSITIVE_WRITE)


def should_autorun(level: str, policy: str) -> bool:
    """Given a risk level and the auto_run policy, decide auto-execution."""
    if level == DANGER:
        return False  # never auto-run destructive commands
    if policy == "all":
        return True
    if policy == "none":
        return False
    # default "readonly"
    return level == READONLY
