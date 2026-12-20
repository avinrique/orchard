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

# `git`, any global options (`git -C repo push` is still a push), then a space.
_GIT = r"\bgit\b(?:\s+-[cC]\s+\S+|\s+-\S+)*\s+"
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
    _GIT + r"reset\s+--hard", _GIT + r"clean\s+-\w*f",
    r"\bdocker\b\s+system\s+prune", r"\bdocker\b\s+(rm|rmi)\b[^|]*-\w*f",
    r">\s*/(etc|usr|bin|sbin|System|Library)\b",
    r"\bfind\b[^|]*-delete\b", r"\bfind\b[^|]*-exec\s+rm\b",
    r"\btruncate\b", r"\bshred\b",
    r"\bnpm\b\s+publish", r"\bvercel\b[^|]*\bdeploy\b", r"\bvercel\b[^|]*--prod",
    _GIT + r"push\b",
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
# zsh glob qualifiers `*(e:'cmd':)` / `*(+func)` run code for every match.
_GLOB_EXEC = re.compile(
    r"""[^\s$<>=(\\]\((?=[^()]*[e+])(?:[^()\s'"\\]|'[^']*'|"[^"]*"|\\.)*\)(?=[\s;|&<>)]|$)""")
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
# Value-less git options that are safe in front of the subcommand.
_GIT_SAFE_GLOBALS = {"--no-pager", "--paginate", "-p", "-P", "--no-optional-locks"}
# Read-only tools that still have an option which WRITES a file or RUNS a
# program: (short option letters, long option names).
_UNSAFE_OPTS = {
    "sort": ("o", ("--output",)),
    "tree": ("o", ("--output",)),
    "yq": ("i", ("--inplace", "--in-place")),
    "fd": ("xX", ("--exec", "--exec-batch")),
    "rg": ("", ("--pre",)),
    "man": ("P", ("--pager",)),
}
# `VAR=value cmd` prefixes that cannot change what a read-only command does.
_SAFE_ENV = re.compile(
    r"(?:LC_\w+|LANG|LANGUAGE|TZ|NO_COLOR|CLICOLOR|CLICOLOR_FORCE|FORCE_COLOR|"
    r"COLUMNS|LINES|TERM)=[\w.@:/+-]*\s+(?=\S)"
    r"|(?:GIT_PAGER|PAGER|MANPAGER)=cat\s+(?=\S)")
# Options of uniq/xxd that take a value (so the value is not a file operand).
_VALUE_FLAGS = {
    "uniq": {"-f", "-s", "-w"},
    "xxd": {"-c", "-cols", "-g", "-groupsize", "-l", "-len", "-n", "-name",
            "-o", "-offset", "-s", "-seek"},
}
# As an xargs target a command also receives arguments we cannot see (they come
# from stdin: `echo -delete | xargs find .`), so a tool with ANY write/exec
# option or mode is never read-only there.
_XARGS_UNSAFE = set(_UNSAFE_OPTS) | {"env", "find", "git", "go", "sed", "uniq",
                                     "uv", "xargs", "xxd"}


def _first_tokens(segment: str) -> list[str]:
    seg = segment.strip()
    # strip leading env assignments like FOO=bar cmd
    while re.match(r"^\w+=\S*\s+\S", seg):
        seg = seg.split(None, 1)[1] if " " in seg else ""
    try:
        toks = shlex.split(seg, comments=True, posix=True)
    except ValueError:
        toks = seg.split()
    return toks


def _has_unsafe_opt(cmd: str, toks: list[str]) -> bool:
    shorts, longs = _UNSAFE_OPTS[cmd]
    for t in toks[1:]:
        if t.startswith("--"):
            base = t.split("=", 1)[0]
            # exact, or an abbreviation of it (getopt_long accepts `--out=x`)
            if len(base) > 2 and any(name.startswith(base) for name in longs):
                return True
        elif t.startswith("-") and any(c in t for c in shorts):
            return True
    return False


# xargs flags that consume the following token as their value.
_XARGS_VALUE_FLAGS = {"-n", "-P", "-I", "-L", "-d", "-a", "-s", "-E", "-J", "-R",
                      "-S", "--max-args", "--max-procs", "--replace", "--max-lines",
                      "--delimiter"}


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
        if t in _XARGS_UNSAFE:
            return False
        return _segment_is_readonly(shlex.join(toks[i:]))
    return True  # bare `xargs` with no command echoes stdin -> read-only


def _sed_script_writes(script: str) -> bool:
    """True if a sed script may write a file (the `w file` command or the
    `s///w file` flag) — or is too unusual for us to rule that out."""
    if "w" not in script:
        return False
    i, n = 0, len(script)

    def skip(i: int, delim: str) -> int:
        """Index just past the next unescaped ``delim``; -1 when unsure."""
        while i < n:
            c = script[i]
            if c == "[":
                return -1  # a bracket expression may contain the delimiter
            if c == "\\":
                i += 2
            elif c == delim:
                return i + 1
            else:
                i += 1
        return -1

    while i < n:
        c = script[i]
        if c in " \t\n;{}!,$+~=pdDgGhHlnNPqx" or c.isdigit():
            i += 1  # separators, addresses, argument-less commands
        elif c in "/\\":  # /regex/ or \cregexc address
            if c == "\\":
                i += 1
            if i >= n:
                return True
            i = skip(i + 1, script[i])
            if i < 0:
                return True
        elif c in "sy" and i + 1 < n:
            delim = script[i + 1]
            i = skip(i + 2, delim)
            if i >= 0:
                i = skip(i, delim)
            if i < 0:
                return True
            while i < n and script[i] not in ";}\n":  # flags
                if script[i] == "w":
                    return True
                i += 1
        else:
            return True  # `w`, or a command whose argument we do not parse
    return False


def _sed_is_readonly(toks: list[str]) -> bool:
    """Printing/transforming is read-only. In-place editing (-i / BSD -I, also
    inside a cluster such as -Ei), a script file we cannot see (-f), any other
    unknown option, and a script that writes a file are not."""
    scripts: list[str] = []
    operands: list[str] = []
    i = 1
    while i < len(toks):
        t = toks[i]
        if t.startswith("-") and len(t) > 1:
            for j, c in enumerate(t[1:], start=2):
                if c == "e":  # -e script (possibly glued: -e's/a/b/')
                    if not t[j:]:
                        i += 1
                    scripts.append(t[j:] or (toks[i] if i < len(toks) else ""))
                    break
                if c not in "nEru":
                    return False
        else:
            operands.append(t)
        i += 1
    # without -e the first operand is the script
    return not any(_sed_script_writes(sc) for sc in (scripts or operands[:1]))


def _git_is_readonly(toks: list[str]) -> bool:
    positional = [t for t in toks[1:] if not t.startswith("-")]
    flags = [t for t in toks[1:] if t.startswith("-")]
    if not positional:
        return all(f in _VERSION_FLAGS for f in flags)
    sub = positional[0]
    # The subcommand must come first: a leading option can swallow the next word
    # as its value (`git --namespace status reset --hard` really runs `reset`).
    if any(t not in _GIT_SAFE_GLOBALS for t in toks[1:toks.index(sub, 1)]):
        return False
    # Options that make a "read" subcommand write a file or run a program.
    for f in flags:
        base = f.split("=", 1)[0]
        if base == "--output":  # diff/log/show --output=<file>
            return False
        if sub == "grep" and (base.startswith("--op")  # --open-files-in-pager
                              or (not f.startswith("--") and "O" in f)):  # -O<cmd>
            return False
        if sub == "ls-remote" and base.startswith(("--u", "--exe")):
            return False  # --upload-pack / --exec run a program
    if sub in _GIT_GUARDED:
        if sub == "remote" and len(positional) >= 2 and positional[1] in ("show", "get-url"):
            return True
        if sub == "reflog" and len(positional) >= 2 and positional[1] == "show":
            return True
        # otherwise read-only only as a bare listing: no target name, no mut flag
        # (a positional after the subcommand means create/delete/move/etc.)
        return len(positional) == 1 and not any(
            f.split("=", 1)[0] in _GIT_MUT_FLAGS or f.startswith("-u") for f in flags)
    return sub in _SUBCOMMAND_READONLY["git"]


def _segment_is_readonly(segment: str) -> bool:
    toks = _first_tokens(segment)
    if not toks:
        return True  # empty segment (e.g. trailing ;)
    cmd = toks[0]
    # writing redirection makes any command mutating
    if _WRITE_REDIRECT.search(segment):
        return False
    # `VAR=value cmd`: a variable can change what a "read-only" command runs
    # (PATH=…, GIT_EXTERNAL_DIFF=…), so only a few harmless ones are accepted.
    rest = segment.lstrip()
    while (m := _SAFE_ENV.match(rest)):
        rest = rest[m.end():]
    if re.match(r"\w+=", rest):
        return False
    if cmd == "env":
        # bare `env` prints the environment; `env [VAR=x] cmd …` RUNS cmd
        return len(toks) == 1
    if cmd == "command":
        # `command -v/-V name` looks a command up; any other form RUNS it
        return len(toks) > 1 and toks[1] in ("-v", "-V")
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
        # The subcommand must be the FIRST argument: a leading option can swallow
        # the next word as its value (`npm --prefix ls install x` runs `install`).
        sub = toks[1]
        if sub not in _SUBCOMMAND_READONLY[cmd]:
            return False
        if (cmd, sub) == ("go", "env"):  # `go env -w/-u` rewrites the go env file
            return not any(t.startswith("-") and t.lstrip("-").split("=", 1)[0]
                           in ("w", "u") for t in toks[2:])
        if (cmd, sub) == ("uv", "version"):  # `uv version <v>` / --bump edits pyproject
            return not any(not t.startswith("-") or t.startswith("--bump")
                           for t in toks[2:])
        return True
    if cmd in _VERSION_ONLY_BINS:
        rest = toks[1:]
        return len(rest) > 0 and all(t in _VERSION_FLAGS for t in rest)
    if cmd == "sed":
        # (awk/perl are full interpreters and are deliberately NOT read-only.)
        return _sed_is_readonly(toks)
    if cmd in ("curl", "wget", "http", "https", "nc", "ncat", "telnet"):
        return False  # network side effects unknown -> confirm
    if cmd in _UNSAFE_OPTS and _has_unsafe_opt(cmd, toks):
        return False
    if cmd in ("uniq", "xxd"):
        # `uniq in out` / `xxd in out`: a second file operand is the OUTPUT file
        files, i = 0, 1
        while i < len(toks):
            if toks[i] in _VALUE_FLAGS[cmd]:
                i += 2
                continue
            if toks[i] == "-" or not toks[i].startswith("-"):
                files += 1
            i += 1
        return files <= 1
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
    if _GLOB_EXEC.search(cmd):
        return MUTATING, "contains a glob qualifier that can run code"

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
