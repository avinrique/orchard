#!/usr/bin/env python3
"""
memscope — developer-focused memory (RAM) analyzer for macOS.

Tells you why the Mac feels slow, what is actually holding your RAM, and what
you can close — with plain rules, no AI. Knows about Docker's VM, Ollama,
databases, dev servers left running, orphaned node/python processes, editor
language servers, browsers (≈ tabs), Electron apps and coding-agent sessions.

    memscope              dashboard: pressure, where RAM went, what to close
    memscope top          biggest processes
    memscope apps         memory per app (Chrome + its 40 helpers = one row)
    memscope relief       everything you could close, with the command for each
    memscope free         close it for you (dry run unless --apply)
    memscope watch        live dashboard
    memscope growth       processes whose memory keeps growing (leaks)

No third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field

VERSION = "1.0"
HOME = os.path.expanduser("~")
ME = os.getuid()
STATE_DIR = os.path.join(HOME, ".cache", "memscope")
HISTORY_FILE = os.path.join(STATE_DIR, "history.jsonl")
MB = 1024**2
GB = 1024**3

# ─────────────────────────────────────────────────────────── terminal helpers

def _tty() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")

if _tty():
    C = dict(
        r="\033[0m", b="\033[1m", d="\033[2m",
        red="\033[31m", grn="\033[32m", yel="\033[33m",
        blu="\033[34m", mag="\033[35m", cya="\033[36m", gry="\033[90m",
    )
else:
    C = dict.fromkeys("r b d red grn yel blu mag cya gry".split(), "")


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:,.1f} {unit}" if abs(n) < 10 else f"{n:,.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def tilde(p: str) -> str:
    return p.replace(HOME, "~")


def bar(frac: float, width: int = 24, color: str = "") -> str:
    frac = max(0.0, min(1.0, frac))
    filled = int(round(frac * width))
    return f"{color}{'█' * filled}{C['gry']}{'░' * (width - filled)}{C['r']}"


def ago(seconds: float) -> str:
    s = int(seconds)
    if s >= 86400:
        return f"{s // 86400}d"
    if s >= 3600:
        return f"{s // 3600}h"
    if s >= 60:
        return f"{s // 60}m"
    return f"{s}s"


def clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def run(cmd, timeout=8, check=False):
    """stdout of cmd, "" if it couldn't run (None if `check` and it failed)."""
    try:
        # LC_ALL: ps and sysctl print decimals the user's way ("0,0" %cpu,
        # "2048,00M" swap in a German locale) and ps mangles non-ASCII names
        # without a UTF-8 locale. errors="replace": one process with a
        # non-UTF-8 byte in its argv must not make all of `ps` undecodable.
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8",
                           errors="replace", timeout=timeout,
                           env=dict(os.environ, LC_ALL="en_US.UTF-8"))
        return None if check and r.returncode else r.stdout
    except Exception:
        return None if check else ""


def sysctl(name: str) -> str:
    return run(["sysctl", "-n", name]).strip()

# ───────────────────────────────────────────────────────────── system memory

@dataclass
class SysMem:
    total: int = 0
    app: int = 0          # anonymous memory apps asked for
    wired: int = 0        # kernel, can't be compressed or swapped
    compressed: int = 0   # RAM the compressor occupies
    squeezed: int = 0     # how much app memory is packed into `compressed`
    cached: int = 0       # file cache — macOS drops it instantly when needed
    free: int = 0
    swap_total: int = 0
    swap_used: int = 0
    swapouts: int = 0
    pressure: int = 1     # 1 normal · 2 warning · 4 critical
    free_pct: int = 100   # kernel's "memory free percentage"
    uptime: int = 0
    disk_free: int = 0

    @property
    def used(self) -> int:
        return self.app + self.wired + self.compressed


def _size_m(s: str) -> int:
    m = re.match(r"([\d.]+)([BKMGT]?)", s.strip())
    if not m:
        return 0
    mult = {"": 1, "B": 1, "K": 1024, "M": MB, "G": GB, "T": 1024 * GB}[m.group(2)]
    return int(float(m.group(1)) * mult)


def read_sysmem() -> SysMem:
    s = SysMem()
    out = run(["vm_stat"])
    page = 16384
    m = re.search(r"page size of (\d+) bytes", out)
    if m:
        page = int(m.group(1))
    v = {}
    for line in out.splitlines():
        if ":" in line:
            k, _, val = line.rpartition(":")
            val = val.strip().rstrip(".")
            if val.isdigit():
                v[k.strip().strip('"')] = int(val)
    g = lambda k: v.get(k, 0) * page
    # Same arithmetic Activity Monitor uses for its memory panel.
    s.app = max(0, g("Anonymous pages") - g("Pages purgeable"))
    s.wired = g("Pages wired down")
    s.compressed = g("Pages occupied by compressor")
    s.squeezed = g("Pages stored in compressor")
    s.cached = g("File-backed pages") + g("Pages purgeable")
    s.free = g("Pages free") + g("Pages speculative")
    s.swapouts = v.get("Swapouts", 0)
    try:
        s.total = int(sysctl("hw.memsize"))
    except ValueError:
        s.total = s.used + s.cached + s.free
    sw = sysctl("vm.swapusage")
    for key, attr in (("total", "swap_total"), ("used", "swap_used")):
        m = re.search(key + r" = ([\d.]+[KMGT]?)", sw)
        if m:
            setattr(s, attr, _size_m(m.group(1)))
    try:
        s.pressure = int(sysctl("kern.memorystatus_vm_pressure_level") or 1)
        s.free_pct = int(sysctl("kern.memorystatus_level") or 100)
    except ValueError:
        pass
    m = re.search(r"sec = (\d+)", sysctl("kern.boottime"))
    if m:
        s.uptime = int(time.time()) - int(m.group(1))
    try:
        s.disk_free = shutil.disk_usage("/System/Volumes/Data").free
    except OSError:
        s.disk_free = shutil.disk_usage("/").free
    return s

# ───────────────────────────────────────────────────────────────── processes

@dataclass
class Proc:
    pid: int
    ppid: int
    uid: int
    cpu: float        # %cpu, decaying average
    rss: int
    mem: int          # footprint (what Activity Monitor calls Memory)
    etime: int        # seconds alive
    cputime: float    # total cpu seconds used
    tty: str
    path: str
    args: str
    ports: list = field(default_factory=list)
    kind: str = "other"
    label: str = ""
    detail: str = ""

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def mine(self) -> bool:
        return self.uid == ME

    @property
    def bundle(self) -> str:
        i = self.path.find(".app/")
        return self.path[: i + 4] if i >= 0 else ""

    @property
    def app_name(self) -> str:
        b = self.bundle
        return os.path.basename(b)[:-4] if b else ""


def _secs(s: str) -> float:
    """ps etime/time: [[dd-]hh:]mm:ss[.cc] -> seconds."""
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    try:
        parts = [float(x) for x in s.split(":")]
    except ValueError:
        return 0.0
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, sec = parts[-3:]
    return days * 86400 + h * 3600 + m * 60 + sec


def read_procs(with_ports=True) -> dict[int, Proc]:
    procs: dict[int, Proc] = {}
    out = run(["ps", "-axo", "pid=,ppid=,uid=,%cpu=,rss=,etime=,time=,tty=,comm="])
    for line in out.splitlines():
        f = line.split(None, 8)
        if len(f) < 9:
            continue
        try:
            p = Proc(int(f[0]), int(f[1]), int(f[2]), float(f[3]),
                     int(f[4]) * 1024, int(f[4]) * 1024, int(_secs(f[5])),
                     _secs(f[6]), f[7], f[8].strip(), "")
        except ValueError:
            continue
        procs[p.pid] = p

    for line in run(["ps", "-axww", "-o", "pid=,args="]).splitlines():
        f = line.strip().split(None, 1)
        if len(f) == 2 and f[0].isdigit() and int(f[0]) in procs:
            procs[int(f[0])].args = f[1]

    # `top` reports phys_footprint — compressed & swapped pages included —
    # which is the honest "how much is this costing me" number. RSS undercounts
    # badly once the Mac starts compressing.
    header = False
    for line in run(["top", "-l", "1", "-stats", "pid,mem"], timeout=15).splitlines():
        f = line.split()
        if not header:
            header = f[:2] == ["PID", "MEM"]
            continue
        if len(f) >= 2 and f[0].isdigit() and int(f[0]) in procs:
            procs[int(f[0])].mem = _size_m(f[1].rstrip("+-*"))

    if with_ports:
        pid = None
        for line in run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"],
                        timeout=6).splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid in procs:
                port = line.rsplit(":", 1)[-1]
                if port.isdigit() and int(port) not in procs[pid].ports:
                    procs[pid].ports.append(int(port))
    return procs


def ancestors(pid: int, procs) -> list[int]:
    out, seen = [], set()
    while pid in procs and pid not in seen and pid > 1:
        seen.add(pid)
        out.append(pid)
        pid = procs[pid].ppid
    return out


def descendants(pid: int, procs) -> list[int]:
    kids: dict[int, list[int]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out, stack = [], [pid]
    while stack:
        for k in kids.get(stack.pop(), []):
            out.append(k)
            stack.append(k)
    return out

# ─────────────────────────────────────────────────────── classification rules
#
# tier:  "stop"   a background service — stop it, start it again when needed
#        "kill"   a stray process nothing is using
#        "quit"   an app — fine to quit if you're not using it right now
#        "review" could be something you're in the middle of — look first
#        "leave"  macOS itself, or too small to matter

KINDS = {
    #  key         label                              tier
    "vm":        ("Containers & VMs",                 "stop"),
    "ai":        ("Local AI models",                  "stop"),
    "db":        ("Databases & services",             "stop"),
    "orphan":    ("Orphaned dev processes",           "kill"),
    "devserver": ("Dev servers & watchers",           "review"),
    "lsp":       ("Editor language servers",          "review"),
    "agent":     ("AI coding agents (CLI)",           "review"),
    "browser":   ("Browsers",                         "quit"),
    "electron":  ("Electron apps",                    "quit"),
    "app":       ("Apps",                             "quit"),
    "terminal":  ("Terminals",                        "review"),
    "script":    ("Scripts & runtimes",               "review"),
    "system":    ("macOS",                            "leave"),
    "other":     ("Other",                            "leave"),
}
TIER_COLOR = {"stop": C["grn"], "kill": C["grn"], "quit": C["yel"],
              "review": C["yel"], "leave": C["gry"]}

# Idle by design — quitting these breaks something (VPN, sync, hotkeys).
NEVER_QUIT = {"Cloudflare WARP", "Tailscale", "1Password", "Bitwarden",
              "Hammerspoon", "Raycast", "Alfred", "Dropbox", "Google Drive",
              "OneDrive", "Karabiner-Elements", "Rectangle", "Magnet",
              "BetterTouchTool", "Bartender 5", "Ice", "Amphetamine",
              "Little Snitch", "LuLu", "Mullvad VPN", "ProtonVPN", "NordVPN"}
KEEP_FILE = os.path.join(HOME, ".config", "memscope", "keep")


def keep_list() -> set[str]:
    keep = set(NEVER_QUIT)
    try:
        with open(KEEP_FILE) as f:
            keep |= {l.split("#", 1)[0].strip() for l in f} - {""}
    except OSError:
        pass
    return keep


RUNTIMES = {"node", "bun", "deno", "python", "ruby", "java", "php", "perl",
            "dotnet", "beam.smp", "go", "npm", "npx", "pnpm", "yarn", "uv"}
RUNTIME_BUNDLES = {"Python", "Electron"}   # dev runtimes that ship as .app

BROWSERS = {"Google Chrome", "Google Chrome Beta", "Google Chrome Canary",
            "Chromium", "Brave Browser", "Microsoft Edge", "Arc", "Firefox",
            "Safari", "Opera", "Vivaldi", "Comet", "Dia", "Zen", "Orion"}
TERMINALS = {"Terminal", "iTerm", "iTerm2", "Warp", "Ghostty", "Alacritty",
             "kitty", "WezTerm", "Hyper", "Tabby"}

AGENTS = {"claude": "Claude Code", "codex": "Codex", "opencode": "opencode",
          "gemini": "Gemini CLI", "aider": "aider", "cursor-agent": "Cursor agent",
          "copilot": "Copilot CLI", "junie": "Junie", "amp": "Amp",
          "goose": "Goose", "qwen": "Qwen Code", "crush": "Crush"}

VM_RE = re.compile(r"(Virtualization\.VirtualMachine|com\.docker\.|qemu-system|"
                   r"limactl|colima|vfkit|krunkit|OrbStack|/UTM\.app/|Parallels|"
                   r"VirtualBox)", re.I)
# (?!/): the program or its .app, not a folder that happens to be called
# lms/ or jan/ somewhere above an unrelated binary.
AI_RE = re.compile(r"(^|/)(ollama|llama-server|llama-cli|lms|LM Studio|"
                   r"mlx_lm|whisper-server|koboldcpp|localai|jan)\b(?!/)", re.I)

# process basename -> (display, brew formula or None)
DB_PROCS = {
    "mongod": ("MongoDB", "mongodb-community"), "postgres": ("PostgreSQL", "postgresql"),
    "mysqld": ("MySQL", "mysql"), "mariadbd": ("MariaDB", "mariadb"),
    "redis-server": ("Redis", "redis"), "valkey-server": ("Valkey", "valkey"),
    "memcached": ("memcached", "memcached"), "clickhouse": ("ClickHouse", None),
    "meilisearch": ("Meilisearch", "meilisearch"), "minio": ("MinIO", "minio"),
    "influxd": ("InfluxDB", "influxdb"), "etcd": ("etcd", "etcd"),
    "nats-server": ("NATS", "nats-server"), "typesense-server": ("Typesense", None),
    "surreal": ("SurrealDB", None), "qdrant": ("Qdrant", None),
    "nginx": ("nginx", "nginx"), "httpd": ("Apache", "httpd"),
}
DB_ARGS_RE = re.compile(r"\b(n8n|elasticsearch|opensearch|rabbitmq|kafka|"
                        r"zookeeper|temporal|supabase|keycloak)\b", re.I)

DEV_RE = re.compile(
    r"(next(-server| dev| start)|\bvite\b|webpack|nodemon|ts-node-dev|tsx watch|"
    r"react-scripts|\bexpo\b|metro|react-native|ng serve|\bnuxt|astro dev|"
    r"remix|parcel|esbuild --watch|turbo (dev|run)|vitest|jest --watch|"
    r"storybook|uvicorn|gunicorn|hypercorn|flask|runserver|streamlit|jupyter|"
    r"gradio|celery|rails s|artisan serve|live-server|http-server|http\.server|"
    r"wrangler|vercel dev|firebase emulators|convex dev|GradleDaemon|"
    r"KotlinCompileDaemon|watchman|tsc (-w|--watch)|npm run|pnpm (run|dev)|"
    r"yarn (run|dev)|bun (run|dev)|\bdev\b)", re.I)

LSP_RE = re.compile(
    r"(tsserver|typingsInstaller|pyright|pylance|basedpyright|gopls|"
    r"rust-analyzer|sourcekit-lsp|clangd|jdt\.ls|jdtls|eslintServer|"
    r"tailwind.*[Ss]erver|copilot-language-server|language-?server|"
    r"ruff server|biome lsp|prisma.*language|intelephense|lua-language-server|"
    r"marksman|yaml-language|json-language|css-language|html-language|"
    r"svelte.*server|vue-language|volar)", re.I)

_electron_cache: dict[str, bool] = {}


def is_electron(bundle: str) -> bool:
    if bundle not in _electron_cache:
        _electron_cache[bundle] = os.path.isdir(
            os.path.join(bundle, "Contents/Frameworks/Electron Framework.framework"))
    return _electron_cache[bundle]


def is_system_path(path: str) -> bool:
    return path.startswith(("/System/", "/usr/", "/sbin/", "/bin/",
                            "/Library/Apple/", "/private/", "/Library/Developer/"))


def runtime_of(p: Proc) -> str:
    n = p.name.lower()
    if p.app_name in RUNTIME_BUNDLES:
        return "python" if p.app_name == "Python" else "electron"
    if n.startswith("python"):
        return "python"
    if n.startswith("node"):
        return "node"
    return n if n in RUNTIMES else ""


_project_cache: dict[str, str] = {}
MARKERS = ("package.json", "pyproject.toml", "requirements.txt", ".git",
           "go.mod", "Cargo.toml", "manage.py", "Gemfile")


def project_of(args: str) -> str:
    """Best guess at which project a node/python command belongs to."""
    for tok in args.split()[1:]:
        if tok.startswith("-") or "/" not in tok:
            continue
        path = tok.split("=", 1)[-1]
        if not path.startswith(HOME):
            continue
        for cut in ("/node_modules/", "/.venv/", "/venv/", "/site-packages/"):
            if cut in path:
                path = path.split(cut)[0]
                break
        if path in _project_cache:
            return _project_cache[path]
        d = path if os.path.isdir(path) else os.path.dirname(path)
        found = ""
        for _ in range(6):
            if d in (HOME, "/", ""):
                break
            if any(os.path.exists(os.path.join(d, m)) for m in MARKERS):
                found = os.path.basename(d)
                break
            d = os.path.dirname(d)
        _project_cache[path] = found or os.path.basename(path)
        return _project_cache[path]
    return ""


def short_cmd(p: Proc, n=70) -> str:
    a = tilde(p.args or p.path)
    a = re.sub(r"~/\.local/share/claude/versions/[\d.]+", "claude", a)
    a = re.sub(r"\S*/node_modules/\.bin/", "", a)
    return clip(a, n)


def classify(procs: dict[int, Proc]):
    vm_owner = "Virtual machine"
    names = " ".join(p.path for p in procs.values())
    for owner in ("Docker", "OrbStack", "colima", "UTM", "Parallels", "lima"):
        # bare "utm" is also in TextInputMenuAgent and InputMethodKit
        if ("/utm.app/" if owner == "UTM" else owner.lower()) in names.lower():
            vm_owner = {"Docker": "Docker Desktop", "colima": "Colima",
                        "lima": "Lima"}.get(owner, owner)
            break

    for p in procs.values():
        rt = runtime_of(p)
        app = p.app_name
        base = p.name
        argv0 = os.path.basename(p.args.split()[0]) if p.args else base

        if VM_RE.search(p.path) or app in ("Docker", "OrbStack", "UTM",
                                           "Parallels Desktop", "VirtualBox"):
            p.kind, p.label = "vm", vm_owner
        elif AI_RE.search(p.path) or AI_RE.search(argv0) or app in ("Ollama", "LM Studio"):
            p.kind, p.label = "ai", ("Ollama" if "ollama" in p.path.lower() else app or base)
        elif base in DB_PROCS:
            p.kind, p.label = "db", DB_PROCS[base][0]
        elif rt and DB_ARGS_RE.search(p.args):
            p.kind, p.label = "db", DB_ARGS_RE.search(p.args).group(1)
        elif (argv0 in AGENTS or base in AGENTS
              or "/.local/share/claude/versions/" in p.path):
            key = argv0 if argv0 in AGENTS else base if base in AGENTS else "claude"
            p.kind, p.label = "agent", AGENTS[key]
            p.detail = short_cmd(p, 60)
        elif (rt or not p.bundle) and p.mine and LSP_RE.search(p.args):
            p.kind = "lsp"
            m = LSP_RE.search(p.args)
            p.label = m.group(1).split("/")[-1]
        elif p.bundle and app not in RUNTIME_BUNDLES:
            if app in BROWSERS:
                p.kind, p.label = "browser", app
            elif app in TERMINALS:
                p.kind, p.label = "terminal", app
            elif is_system_path(p.bundle) and not p.bundle.startswith("/System/Applications/"):
                p.kind, p.label = "system", app
            elif is_electron(p.bundle):
                p.kind, p.label = "electron", app
            else:
                p.kind, p.label = "app", app
        elif "WebKit" in p.path and "com.apple.WebKit" in base:
            p.kind, p.label = "browser", "Safari & WebKit views"
        elif rt and p.mine:
            proj = project_of(p.args)
            p.label = f"{rt} · {proj}" if proj else rt
            p.detail = short_cmd(p)
            if DEV_RE.search(p.args) or p.ports:
                p.kind = "devserver"
            elif p.ppid == 1 and p.tty == "??":
                p.kind = "orphan"
            else:
                p.kind = "script"
        elif not p.mine or is_system_path(p.path):
            p.kind, p.label = "system", base
        else:
            p.kind, p.label = "other", base

    # Helpers an app spawned (MCP servers, extension hosts, crash handlers)
    # belong on that app's bill — unless they're something we flag on their own.
    for p in procs.values():
        if p.kind not in ("script", "other"):
            continue
        for a in ancestors(p.ppid, procs):
            q = procs[a]
            if q.kind in ("app", "electron", "browser", "agent"):
                # an agent's MCP servers are part of that session's cost
                p.kind, p.label = q.kind, q.label
                break
            if q.kind == "terminal":
                break

# ────────────────────────────────────────────────────────────────── grouping

@dataclass
class Group:
    kind: str
    label: str
    procs: list = field(default_factory=list)

    @property
    def mem(self) -> int:
        return sum(p.mem for p in self.procs)

    @property
    def cpu(self) -> float:
        return sum(p.cpu for p in self.procs)

    @property
    def main(self) -> Proc:
        pids = {p.pid for p in self.procs}
        roots = [p for p in self.procs if p.ppid not in pids] or self.procs
        return max(roots, key=lambda p: (p.etime, p.mem))

    @property
    def age(self) -> int:
        return max(p.etime for p in self.procs)

    @property
    def idle(self) -> bool:
        """Used <1% of one core on average over its lifetime, and quiet now."""
        life = max(self.age, 1)
        return sum(p.cputime for p in self.procs) / life < 0.01 and self.cpu < 3

    @property
    def ports(self) -> list:
        return sorted({x for p in self.procs for x in p.ports})


def group(procs: dict[int, Proc]) -> list[Group]:
    groups: dict[tuple, Group] = {}
    for p in procs.values():
        key = (p.kind, p.label or p.name)
        # Separate dev servers / agents / orphans per process tree, not per label.
        if p.kind in ("devserver", "orphan", "agent", "script"):
            root = p
            for a in ancestors(p.ppid, procs):
                if procs[a].kind == p.kind and procs[a].label == p.label:
                    root = procs[a]
            key = (p.kind, p.label, root.pid)
        g = groups.get(key)
        if g is None:
            g = groups[key] = Group(p.kind, p.label or p.name)
        g.procs.append(p)
    return sorted(groups.values(), key=lambda g: -g.mem)

# ─────────────────────────────────────────────────────────────── suggestions

@dataclass
class Tip:
    kind: str
    title: str
    mem: int
    why: str
    cmd: str = ""            # what to run by hand
    action: tuple = ()       # what `memscope free` does: ("kill", pids) …
    tier: str = "review"
    protected: bool = False  # would close the terminal/agent you're using


def has_dev() -> bool:
    return shutil.which("dev") is not None


def ollama_loaded() -> list[tuple[str, int]] | None:
    """Models in RAM, or None when `ollama ps` couldn't be asked."""
    out = run(["ollama", "ps"], timeout=4, check=True)
    if out is None:
        return None
    models = []
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) >= 4:
            try:
                size = _size_m(f[2] + f[3][0])
            except (IndexError, KeyError):
                size = 0
            models.append((f[0], size))
    return models


def docker_containers() -> list[tuple[str, int]] | None:
    """Running containers, or None when docker couldn't be asked."""
    if not shutil.which("docker"):
        return None
    out = run(["docker", "stats", "--no-stream", "--format",
               "{{.Name}}\t{{.MemUsage}}"], timeout=8, check=True)
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        name, _, usage = line.partition("\t")
        used = usage.split("/")[0].strip().replace("iB", "").replace("B", "")
        rows.append((name, _size_m(used.upper())))
    return sorted(rows, key=lambda r: -r[1])


def brew_started() -> set[str]:
    if not shutil.which("brew"):
        return set()
    out = run(["brew", "services", "list"], timeout=8)
    return {l.split()[0] for l in out.splitlines()[1:]
            if len(l.split()) > 1 and l.split()[1] == "started"}


def build_tips(groups: list[Group], procs, sm: SysMem, deep=True) -> list[Tip]:
    tips: list[Tip] = []
    mine_chain = set(ancestors(os.getpid(), procs))
    dev = has_dev()

    def pids_of(g):
        return sorted(p.pid for p in g.procs)

    def guarded(t: Tip, g: Group) -> Tip:
        if mine_chain & set(pids_of(g)):
            t.protected = True
        return t

    lsp_groups = [g for g in groups if g.kind == "lsp"]
    agent_groups = [g for g in groups if g.kind == "agent"]

    for g in groups:
        mem, k = g.mem, g.kind

        if k == "vm" and mem >= 200 * MB:
            why = "the VM keeps its RAM reserved even when containers are idle"
            if deep and g.label == "Docker Desktop":
                cs = docker_containers()
                if cs is None:
                    pass    # daemon didn't answer — that isn't "no containers"
                elif not cs:
                    why = "no containers running — this RAM is doing nothing"
                else:
                    why = (f"{len(cs)} running: " + ", ".join(
                        f"{n} {human(s)}" for n, s in cs[:4])
                        + (" …" if len(cs) > 4 else ""))
            if g.label == "Docker Desktop":
                cmd = "dev stop docker" if dev else "osascript -e 'quit app \"Docker\"'"
                action = ("shell", cmd)
            elif g.label == "OrbStack":
                cmd, action = "orb stop", ("shell", "orb stop")
            elif g.label == "Colima":
                cmd, action = "colima stop", ("shell", "colima stop")
            else:
                app = g.main.app_name
                cmd, action = f"osascript -e 'quit app \"{app}\"'" if app else "", ()
            tips.append(Tip(k, g.label, mem, why, cmd, action, "stop"))

        elif k == "ai" and mem >= 50 * MB:
            loaded = ollama_loaded() if (deep and g.label == "Ollama") else None
            if loaded:
                names = ", ".join(n for n, _ in loaded)
                why = f"model loaded in RAM: {names}"
            else:
                # None = `ollama ps` didn't answer, which isn't "no model"
                why = "server idling — no model loaded" if loaded is not None \
                    else "local model server"
            if g.label == "Ollama":
                cmd = "dev stop ollama" if dev else "pkill -x ollama"
                action = ("shell", cmd)
                if loaded:
                    cmd = " && ".join(f"ollama stop {n}" for n, _ in loaded) \
                        + f"   (or {cmd})"
            elif g.main.bundle:
                cmd = f"osascript -e 'quit app \"{g.main.app_name}\"'"
                action = ("quit", g.main.bundle)
            else:
                cmd = f"kill {' '.join(map(str, pids_of(g)))}"
                action = ("kill", pids_of(g))
            tips.append(Tip(k, g.label, mem, why, cmd, action, "stop"))

        elif k == "db" and mem >= 30 * MB:
            base = g.main.name
            formula = DB_PROCS.get(base, (None, None))[1]
            started = brew_started() if deep else set()
            svc = next((s for s in started if formula and s.startswith(formula)), None)
            if svc:
                cmd, action = f"brew services stop {svc}", ("shell", f"brew services stop {svc}")
            else:
                cmd, action = f"kill {g.main.pid}", ("kill", [g.main.pid])
            ports = f" on :{','.join(map(str, g.ports))}" if g.ports else ""
            tips.append(Tip(k, g.label, mem,
                            f"running {ago(g.age)}{ports}"
                            + (" · idle" if g.idle else ""), cmd, action, "stop"))

        elif k == "orphan" and mem >= 20 * MB:
            tips.append(Tip(k, g.label, mem,
                            f"its terminal is gone, alive {ago(g.age)} · "
                            f"{g.main.detail}", f"kill {' '.join(map(str, pids_of(g)))}",
                            ("kill", pids_of(g)), "kill"))

        elif k == "devserver" and mem >= 40 * MB:
            ports = f":{','.join(map(str, g.ports))} · " if g.ports else ""
            # Never auto-kill: a long-running idle process with a port is as
            # likely a daemon you rely on (a bridge, a bot) as a forgotten server.
            tips.append(guarded(Tip(
                k, g.label, mem,
                f"{ports}up {ago(g.age)}{' · idle' if g.idle else ''} · {g.main.detail}",
                f"kill {g.main.pid}", ("kill", [g.main.pid]), "review"), g))

        elif k in ("browser", "electron", "app") and mem >= (
                700 * MB if k == "browser" else 250 * MB):
            if k == "browser" and g.label in (
                    "Google Chrome", "Google Chrome Beta", "Chromium", "Brave Browser", "Microsoft Edge", "Arc",
                    "Vivaldi", "Opera", "Comet", "Dia"):
                tabs = sum(1 for p in g.procs if "--type=renderer" in p.args
                           and "--extension-process" not in p.args)
                exts = sum(1 for p in g.procs if "--extension-process" in p.args)
                heavy = max((p for p in g.procs if "--type=renderer" in p.args),
                            key=lambda p: p.mem, default=None)
                why = f"≈{tabs} tabs, {exts} extensions"
                if heavy and heavy.mem > 400 * MB:
                    why += f" · one tab alone is {human(heavy.mem)}"
                why += " · close tabs or turn on Memory Saver (Settings › Performance)"
            elif k == "browser":
                why = f"{len(g.procs)} processes · close tabs you're done with"
            else:
                why = (f"idle, open {ago(g.age)}" if g.idle
                       else f"open {ago(g.age)}")
                if k == "electron":
                    why += " · Electron app (a whole Chrome inside)"
            action = ("quit", g.main.bundle) if g.main.bundle else ()
            tips.append(guarded(Tip(k, g.label, mem, why,
                                    f"osascript -e 'quit app \"{g.label}\"'",
                                    action, "quit"), g))

        elif k == "terminal" and mem >= 1 * GB:
            tips.append(guarded(Tip(
                k, g.label, mem,
                "scrollback of every tab lives in RAM · close old windows, "
                "or ⌘K to clear; restarting the app releases it", "", (),
                "review"), g))

        elif k == "system" and g.label == "WindowServer" and mem >= 1500 * MB:
            tips.append(Tip(k, g.label, mem,
                            "lots of windows / displays / transparency · "
                            "log out & in (or restart) resets it", "", (), "leave"))

        elif k == "system" and g.label in ("mds_stores", "mdworker_shared",
                                            "photoanalysisd", "mediaanalysisd") \
                and mem >= 500 * MB:
            tips.append(Tip(k, g.label, mem,
                            "background indexing — temporary, finishes on its own",
                            "", (), "leave"))

    if lsp_groups:
        # Servers of the same name share one group, so judge each process: only
        # the ones reparented to launchd lost their editor, not their siblings.
        gone: set[int] = set()
        for g in lsp_groups:
            for p in g.procs:
                if p.ppid != 1:
                    continue
                tree = {p.pid} | (set(descendants(p.pid, procs)) & set(pids_of(g)))
                gone |= tree
                tips.append(Tip("lsp", g.label, sum(procs[i].mem for i in tree),
                                "orphaned — the editor that started it is gone",
                                f"kill {p.pid}", ("kill", [p.pid]), "kill"))
        live = [p for g in lsp_groups for p in g.procs if p.pid not in gone]
        total = sum(p.mem for p in live)
        if total >= 300 * MB:
            counts: dict[str, int] = {}
            for p in live:
                counts[p.label] = counts.get(p.label, 0) + 1
            desc = ", ".join(f"{n}× {l}" for l, n in
                             sorted(counts.items(), key=lambda x: -x[1])[:4])
            tips.append(Tip("lsp", "Language servers", total,
                            f"{desc} · one per open project window — close "
                            "windows you aren't using", "", (), "review"))

    if agent_groups:
        total = sum(g.mem for g in agent_groups)
        if total >= 300 * MB:
            n = len(agent_groups)
            oldest = max(agent_groups, key=lambda g: g.age)
            labels = sorted({g.label for g in agent_groups})
            mcp = sum(1 for g in agent_groups for p in g.procs
                      if p.args and "claude" not in p.args.split()[0]
                      and runtime_of(p))
            tips.append(Tip("agent", " / ".join(labels), total,
                            f"{n} sessions open, oldest {ago(oldest.age)}"
                            + (f", {mcp} MCP servers with them" if mcp else "")
                            + " · exit the finished ones",
                            "memscope top --kind agent", (), "review"))

    for leak in growth_suspects(procs):
        # no `kill` for what isn't yours to kill (WindowServer and friends)
        tips.append(Tip("leak", leak["label"], leak["mem"],
                        f"grew +{human(leak['grew'])} in {ago(leak['span'])} "
                        "— likely a leak, restart it",
                        f"kill {leak['pid']}" if procs[leak["pid"]].mine else "",
                        (), "review"))

    order = {"stop": 0, "kill": 1, "quit": 2, "review": 3, "leave": 4}
    tips.sort(key=lambda t: (t.protected, order[t.tier], -t.mem))
    return tips


def system_tips(sm: SysMem) -> list[str]:
    out = []
    if sm.swap_used >= 2 * GB:
        out.append(f"{human(sm.swap_used)} is swapped to the SSD. It only comes back "
                   "when touched — after closing things, a restart clears it for good.")
    if sm.uptime >= 7 * 86400:
        out.append(f"Up {ago(sm.uptime)} without a restart — leaks and swap pile up; "
                   "restart this week.")
    if sm.disk_free < 20 * GB:
        out.append(f"Only {human(sm.disk_free)} disk free — swap files need room "
                   "and macOS slows down when the disk is nearly full. "
                   "Run `diskscope junk`.")
    return out

# ───────────────────────────────────────────────────────────── growth / leaks

def record(procs, sm: SysMem):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        now = int(time.time())
        snap = {"t": now, "used": sm.used, "swap": sm.swap_used,
                "p": [[p.pid, now - p.etime, p.mem, p.label or p.name]
                      for p in procs.values() if p.mem >= 100 * MB]}
        with open(HISTORY_FILE, "a") as f:
            f.write(json.dumps(snap) + "\n")
        if os.path.getsize(HISTORY_FILE) > 4 * MB:
            with open(HISTORY_FILE, errors="replace") as f:
                lines = f.readlines()[-1500:]
            with open(HISTORY_FILE, "w") as f:
                f.writelines(lines)
    except OSError:
        pass


def load_history(max_age=3 * 86400) -> list[dict]:
    out = []
    cutoff = time.time() - max_age
    try:
        with open(HISTORY_FILE, errors="replace") as f:
            for line in f:
                # A damaged line (bad bytes, valid JSON of the wrong shape)
                # is skipped — it must not crash every run from then on.
                try:
                    s = json.loads(line)
                    s["p"] = [(int(pid), int(start), int(mem), str(label))
                              for pid, start, mem, label in s["p"]]
                    if s["t"] >= cutoff:
                        out.append(s)
                except (ValueError, TypeError, KeyError):
                    continue
    except OSError:
        pass
    return out


def growth_suspects(procs, min_grow=300 * MB, min_span=20 * 60) -> list[dict]:
    """Same process (pid + start time) seen earlier with much less memory."""
    now = int(time.time())
    first: dict[tuple, tuple] = {}
    for snap in load_history():
        for pid, start, mem, label in snap["p"]:
            key = (pid, start // 30)
            if key not in first:
                first[key] = (snap["t"], mem, label)
    out = []
    for p in procs.values():
        start = now - p.etime
        # `start` wobbles by a few seconds between runs, so the first sighting
        # may sit in the bucket on either side — take the earliest of them.
        hits = [first[k] for k in ((p.pid, start // 30 + d) for d in (0, -1, 1))
                if k in first]
        if not hits:
            continue
        t0, m0, label = min(hits)
        span = now - t0
        if span >= min_span and p.mem - m0 >= min_grow and p.mem >= 1.5 * m0:
            out.append({"pid": p.pid, "label": p.label or label, "mem": p.mem,
                        "grew": p.mem - m0, "span": span})
    return sorted(out, key=lambda x: -x["grew"])

# ───────────────────────────────────────────────────────────────── rendering

def verdict(sm: SysMem) -> tuple[str, str]:
    if sm.pressure >= 4 or sm.free_pct < 15:
        return C["red"], "OUT OF MEMORY — macOS is thrashing to disk. Close something big now."
    if sm.pressure == 2 or sm.swap_used >= 2 * GB or sm.compressed >= 0.25 * sm.total:
        return C["yel"], (f"TIGHT — {human(sm.squeezed)} of apps squeezed into "
                          f"{human(sm.compressed)} and {human(sm.swap_used)} on the SSD. "
                          "That's the lag you feel.")
    return C["grn"], ("FINE — RAM isn't your problem right now. Check CPU "
                      "(`dev top`) or disk (`diskscope`).")


def print_header(sm: SysMem):
    lvl = {1: ("normal", C["grn"]), 2: ("WARNING", C["yel"]),
           4: ("CRITICAL", C["red"])}.get(sm.pressure, ("?", ""))
    print()
    print(f"  {C['b']}memscope{C['r']} {C['gry']}·{C['r']} {human(sm.total)} RAM "
          f"{C['gry']}·{C['r']} up {ago(sm.uptime)} {C['gry']}·{C['r']} "
          f"pressure {lvl[1]}{C['b']}{lvl[0]}{C['r']} "
          f"{C['gry']}({sm.free_pct}% free by kernel's measure){C['r']}")
    print()
    frac = sm.used / sm.total if sm.total else 0
    col = C["red"] if frac > 0.9 else C["yel"] if frac > 0.75 else C["grn"]
    print(f"  {C['b']}MEMORY{C['r']}  {bar(frac, 28, col)}  "
          f"{C['b']}{human(sm.used)}{C['r']} used of {human(sm.total)}")
    rows = [
        ("App memory", sm.app, C["blu"], "what running apps hold"),
        ("Compressed", sm.compressed, C["mag"],
         f"{human(sm.squeezed)} of app data squeezed in"),
        ("Wired", sm.wired, C["cya"], "macOS kernel, can't be freed"),
        ("Cached files", sm.cached, C["gry"], "reusable — macOS drops it instantly"),
        ("Free", sm.free, C["grn"], ""),
    ]
    for label, val, col, note in rows:
        print(f"     {label:<13}{human(val):>8}  {bar(val / sm.total, 16, col)}  "
              f"{C['gry']}{note}{C['r']}")
    if sm.swap_total:
        sf = sm.swap_used / sm.swap_total
        scol = C["red"] if sm.swap_used >= 4 * GB else C["yel"] if sm.swap_used >= GB else C["grn"]
        print(f"  {C['b']}SWAP{C['r']}    {bar(sf, 28, scol)}  "
              f"{C['b']}{human(sm.swap_used)}{C['r']} of {human(sm.swap_total)} "
              f"{C['gry']}on the SSD{C['r']}")
    col, msg = verdict(sm)
    print()
    print(f"  {col}{C['b']}●{C['r']} {col}{msg}{C['r']}")


def print_apps(groups: list[Group], n=10, title="BIGGEST"):
    total = sum(g.mem for g in groups) or 1
    print()
    print(f"  {C['b']}{title}{C['r']}  {C['gry']}(memory footprint, "
          f"helpers counted with their app){C['r']}")
    for g in groups[:n]:
        tc = TIER_COLOR.get(KINDS.get(g.kind, ("", "leave"))[1], "")
        extra = f"{len(g.procs)} procs" if len(g.procs) > 1 else f"pid {g.main.pid}"
        if g.ports:
            extra += f" · :{','.join(map(str, g.ports[:3]))}"
        print(f"   {tc}●{C['r']} {human(g.mem):>8}  {bar(g.mem / total, 12, tc)}  "
              f"{clip(g.label, 30):<30} {C['gry']}{KINDS[g.kind][0].lower()} · "
              f"{extra} · {ago(g.age)}{C['r']}")


def print_tips(tips: list[Tip], limit=None, show_leave=False):
    shown = [t for t in tips if show_leave or t.tier != "leave"]
    actionable = sum(t.mem for t in shown if t.tier in ("stop", "kill") and not t.protected)
    # a leaking process is already counted in the row of the app it belongs to
    optional = sum(t.mem for t in shown if t.tier in ("quit", "review")
                   and not t.protected and t.kind != "leak")
    print()
    print(f"  {C['b']}RELIEF{C['r']}  {C['grn']}{C['b']}{human(actionable)}{C['r']} "
          f"safe to free {C['gry']}·{C['r']} {C['yel']}{human(optional)}{C['r']} "
          f"more if you close apps you're not using")
    if not shown:
        print(f"   {C['grn']}nothing worth closing{C['r']}")
    for t in shown[:limit]:
        tc = TIER_COLOR.get(t.tier, "")
        tag = {"stop": "stop", "kill": "kill", "quit": "quit?", "review": "look",
               "leave": "info"}[t.tier]
        prot = f" {C['red']}(you're using this){C['r']}" if t.protected else ""
        print(f"   {tc}●{C['r']} {human(t.mem):>8}  {tc}{tag:<5}{C['r']} "
              f"{C['b']}{clip(t.title, 34)}{C['r']}{prot}")
        print(f"                   {C['gry']}{clip(t.why, 96)}{C['r']}")
        if t.cmd:
            print(f"                   {C['cya']}$ {t.cmd}{C['r']}")
    if limit and len(shown) > limit:
        print(f"     {C['gry']}… {len(shown) - limit} more — memscope relief{C['r']}")


def snapshot(deep=True, ports=True):
    sm = read_sysmem()
    procs = read_procs(with_ports=ports)
    classify(procs)
    groups = group(procs)
    tips = build_tips(groups, procs, sm, deep=deep)
    return sm, procs, groups, tips


def to_json(sm, groups, tips) -> dict:
    return {
        "system": {**sm.__dict__, "used": sm.used},
        "verdict": re.sub(r"\033\[[\d;]*m", "", verdict(sm)[1]),
        "apps": [{"label": g.label, "kind": g.kind, "mem": g.mem,
                  "procs": len(g.procs), "pids": [p.pid for p in g.procs],
                  "age": g.age, "idle": g.idle, "ports": g.ports}
                 for g in groups[:40]],
        "relief": [{k: v for k, v in t.__dict__.items()} for t in tips],
        "advice": system_tips(sm),
    }

# ──────────────────────────────────────────────────────────────────── commands

def cmd_dashboard(args):
    sm, procs, groups, tips = snapshot()
    record(procs, sm)
    if args.json:
        print(json.dumps(to_json(sm, groups, tips), indent=2, default=str))
        return 0
    print_header(sm)
    print_apps(groups, 8)
    print_tips(tips, limit=6)
    adv = system_tips(sm)
    if adv:
        print()
        print(f"  {C['b']}ALSO{C['r']}")
        for a in adv:
            print(f"   {C['gry']}•{C['r']} {a}")
    print()
    print(f"  {C['gry']}next: memscope relief (all tips) · memscope free (dry run) · "
          f"memscope apps · memscope watch{C['r']}\n")
    return 0


def cmd_relief(args):
    sm, procs, groups, tips = snapshot()
    record(procs, sm)
    if args.json:
        print(json.dumps(to_json(sm, groups, tips)["relief"], indent=2, default=str))
        return 0
    col, msg = verdict(sm)
    print(f"\n  {col}{C['b']}●{C['r']} {col}{msg}{C['r']}")
    print_tips(tips, show_leave=True)
    adv = system_tips(sm)
    if adv:
        print()
        for a in adv:
            print(f"   {C['gry']}•{C['r']} {a}")
    print(f"\n  {C['gry']}stop/kill = safe · quit? = only if you're not using it · "
          f"look = check first{C['r']}")
    print(f"  {C['gry']}memscope free            dry run of the safe ones\n"
          f"  memscope free --quit     also quit idle apps\n"
          f"  memscope free --apply    do it{C['r']}\n")
    return 0


def cmd_apps(args):
    sm, procs, groups, tips = snapshot(deep=False)
    if args.kind:
        groups = [g for g in groups if g.kind in args.kind.split(",")]
    if args.json:
        print(json.dumps(to_json(sm, groups, [])["apps"], indent=2))
        return 0
    print_apps(groups, args.n, title="MEMORY BY APP")
    print()
    return 0


def cmd_top(args):
    sm = read_sysmem()
    procs = read_procs()
    classify(procs)
    rows = sorted(procs.values(), key=lambda p: -p.mem)
    if args.kind:
        rows = [p for p in rows if p.kind in args.kind.split(",")]
    if args.json:
        print(json.dumps([{**p.__dict__, "name": p.name} for p in rows[: args.n]],
                         indent=2))
        return 0
    print()
    print(f"  {C['b']}{'PID':>6}  {'MEMORY':>8}  {'CPU':>5}  {'AGE':>4}  "
          f"{'KIND':<10} WHAT{C['r']}")
    for p in rows[: args.n]:
        tc = TIER_COLOR.get(KINDS.get(p.kind, ("", "leave"))[1], "")
        what = p.detail if p.kind in ("devserver", "orphan", "script", "agent") \
            else (p.label or p.name)
        if p.label and what != p.label and p.kind not in ("agent",):
            # clip the text, not the colour codes: losing the reset bleeds grey
            what = (f"{p.label}  {C['gry']}"
                    f"{clip(what, max(10, 88 - len(p.label)))}{C['r']}")
        else:
            what = clip(what, 90)
        port = f" {C['cya']}:{','.join(map(str, p.ports[:2]))}{C['r']}" if p.ports else ""
        print(f"  {p.pid:>6}  {human(p.mem):>8}  {p.cpu:>5.1f}  {ago(p.etime):>4}  "
              f"{tc}{p.kind:<10}{C['r']} {what}{port}")
    print(f"\n  {C['gry']}{human(sm.used)} used · {human(sm.swap_used)} swap · "
          f"kinds: {', '.join(KINDS)}{C['r']}\n")
    return 0


def cmd_growth(args):
    sm = read_sysmem()
    procs = read_procs(with_ports=False)
    classify(procs)
    record(procs, sm)
    hist = load_history()
    if len(hist) < 2:
        print(f"\n  {C['gry']}not enough history yet — memscope records a snapshot every "
              f"time it runs.\n  run it again later, or keep `memscope watch` open a "
              f"while.{C['r']}\n")
        return 0
    span = hist[-1]["t"] - hist[0]["t"]
    sus = growth_suspects(procs, min_grow=parse_mb(args.min), min_span=60)
    print(f"\n  {C['b']}GROWTH{C['r']}  {C['gry']}{len(hist)} snapshots over "
          f"{ago(span)}{C['r']}")
    if not sus:
        print(f"   {C['grn']}nothing has grown more than {args.min} — no leaks spotted"
              f"{C['r']}\n")
        return 0
    for s in sus[:20]:
        print(f"   {C['yel']}●{C['r']} {human(s['mem']):>8}  "
              f"{C['yel']}+{human(s['grew'])}{C['r']} in {ago(s['span']):>4}  "
              f"{clip(s['label'], 40)} {C['gry']}pid {s['pid']}{C['r']}")
    print()
    return 0


def parse_mb(s: str) -> int:
    return _size_m(str(s).upper().rstrip("B")) if not str(s).isdigit() else int(s) * MB


def cmd_watch(args):
    try:
        while True:
            sm, procs, groups, tips = snapshot(deep=False, ports=False)
            record(procs, sm)
            if sys.stdout.isatty():     # no clear-screen codes into a pipe or file
                sys.stdout.write("\033[H\033[2J")
            print_header(sm)
            print_apps(groups, 10)
            print(f"\n  {C['gry']}refreshing every {args.interval}s · ctrl-c to stop"
                  f"{C['r']}")
            sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print()
        return 0


def _same(p: Proc, seen: float) -> bool:
    """Is that pid still the process we listed at `seen`? Pids get reused, and
    the confirmation prompt can sit there for a long time."""
    f = run(["ps", "-o", "etime=,comm=", "-p", str(p.pid)]).split(None, 1)
    try:
        return (len(f) == 2 and f[1].strip() == p.path
                and abs(time.time() - _secs(f[0]) - (seen - p.etime)) < 5)
    except ValueError:
        return False


def cmd_free(args):
    seen = time.time()
    sm, procs, groups, tips = snapshot()
    tiers = {"stop", "kill"}
    if args.quit:
        tiers.add("quit")
    kinds = set(args.only.split(",")) if args.only else None
    keep = keep_list()
    picks = [t for t in tips if t.action and not t.protected
             and t.title not in keep
             and (t.kind in kinds if kinds else t.tier in tiers)
             and t.mem >= parse_mb(args.min)]
    if args.quit and not kinds:
        # Only idle apps get quit automatically; busy ones are probably in use.
        busy = {g.label for g in groups if not g.idle}
        picks = [t for t in picks if t.tier != "quit" or t.title not in busy]

    if not picks:
        print(f"\n  {C['grn']}nothing safe to close automatically.{C['r']} "
              f"{C['gry']}see `memscope relief` for manual tips{C['r']}\n")
        return 0

    total = sum(t.mem for t in picks)
    print()
    print(f"  {C['b']}{'FREEING' if args.apply else 'WOULD FREE'}{C['r']}  "
          f"~{C['b']}{human(total)}{C['r']}  {C['gry']}({len(picks)} items){C['r']}\n")
    for t in picks:
        tc = TIER_COLOR.get(t.tier, "")
        how = {"shell": lambda a: f"$ {a[1]}",
               "kill": lambda a: f"kill {' '.join(map(str, a[1]))}",
               "quit": lambda a: f"quit {os.path.basename(a[1])}"}[t.action[0]](t.action)
        print(f"   {tc}●{C['r']} {human(t.mem):>8}  {C['b']}{clip(t.title, 30):<30}{C['r']} "
              f"{C['cya']}{clip(how, 60)}{C['r']}")
        print(f"             {C['gry']}{clip(t.why, 90)}{C['r']}")
    print()

    if not args.apply:
        print(f"  {C['gry']}dry run — add {C['r']}{C['b']}--apply{C['r']}{C['gry']} to do it"
              f"{'' if args.quit else ' · --quit to include idle apps'}{C['r']}\n")
        return 0

    if not args.yes:
        try:
            ans = input(f"  close these? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if ans not in ("y", "yes"):
            print("  aborted")
            return 1

    before = sm.used + sm.swap_used
    stubborn, waiting = [], []
    tty = sys.stdout.isatty()
    for t in picks:
        kind, arg = t.action
        if tty:
            sys.stdout.write(f"  {C['gry']}closing {t.title}…{C['r']}\r")
            sys.stdout.flush()
        try:
            if kind == "shell":
                subprocess.run(arg, shell=True, capture_output=True, timeout=60)
            elif kind == "quit":
                subprocess.run(["osascript", "-e", f'tell application "{arg}" to quit'],
                               capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            waiting.append(t.title)     # e.g. the app is asking to save first
        if kind == "kill":
            targets = []
            for pid in arg:
                targets += descendants(pid, procs) + [pid]
            for pid in targets:
                if not _same(procs[pid], seen):
                    continue            # exited meanwhile; the pid may be reused
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            time.sleep(1.5)
            stubborn += [p for p in arg if _same(procs[p], seen)]
        if tty:
            sys.stdout.write("\033[K")
    time.sleep(2)
    after = read_sysmem()
    freed = before - (after.used + after.swap_used)
    print(f"  {C['grn']}done{C['r']} · memory used {human(sm.used)} → "
          f"{C['b']}{human(after.used)}{C['r']} · swap {human(sm.swap_used)} → "
          f"{human(after.swap_used)}"
          + (f" · {C['grn']}~{human(freed)} back{C['r']}" if freed > 0 else ""))
    if stubborn:
        print(f"  {C['yel']}still running: {' '.join(map(str, stubborn))} — "
              f"`kill -9 <pid>` if you're sure{C['r']}")
    if waiting:
        print(f"  {C['yel']}no answer yet from: {', '.join(waiting)} — "
              f"it may be waiting on you (a save dialog?){C['r']}")
    print(f"  {C['gry']}swap shrinks slowly on its own; a restart clears it fully{C['r']}\n")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="memscope",
        description="Find out what's eating your RAM, and get it back.")
    ap.add_argument("--version", action="version", version=f"memscope {VERSION}")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("scan", help="dashboard (same as no command)")
    sub.add_parser("relief", aliases=["junk"],
                   help="everything you could close, with commands")

    sp = sub.add_parser("top", help="biggest processes")
    sp.add_argument("-n", type=int, default=25)
    sp.add_argument("--kind", help=f"filter: {','.join(KINDS)}")

    sp = sub.add_parser("apps", help="memory grouped by app")
    sp.add_argument("-n", type=int, default=25)
    sp.add_argument("--kind", help="filter by kind")

    sp = sub.add_parser("free", help="close the safe stuff (dry run by default)")
    sp.add_argument("--apply", action="store_true", help="actually do it")
    sp.add_argument("--yes", "-y", action="store_true", help="skip the confirmation")
    sp.add_argument("--quit", action="store_true", help="also quit idle apps")
    sp.add_argument("--only", help="kinds, comma separated (vm,ai,db,orphan,devserver,…)")
    sp.add_argument("--min", default="0", help="skip items smaller than this (e.g. 200M)")

    sp = sub.add_parser("watch", help="live dashboard")
    sp.add_argument("-i", "--interval", type=int, default=3)

    sp = sub.add_parser("growth", aliases=["leaks"],
                        help="processes whose memory keeps growing")
    sp.add_argument("--min", default="200M", help="minimum growth to report")

    sub.add_parser("kinds", help="list the kinds memscope recognises")

    args = ap.parse_args(argv)
    for name in ("json",):
        if not hasattr(args, name):
            setattr(args, name, False)
    cmd = args.cmd or "scan"
    if cmd == "kinds":
        for k, (label, tier) in KINDS.items():
            print(f"   {TIER_COLOR[tier]}●{C['r']} {k:<10} {label}  "
                  f"{C['gry']}{tier}{C['r']}")
        return 0
    return {
        "scan": cmd_dashboard, "relief": cmd_relief, "junk": cmd_relief,
        "top": cmd_top, "apps": cmd_apps, "free": cmd_free, "watch": cmd_watch,
        "growth": cmd_growth, "leaks": cmd_growth,
    }[cmd](args)


if __name__ == "__main__":
    try:
        rc = main()
        sys.stdout.flush()      # hit a closed pipe (`| head`) here, not at exit
        sys.exit(rc)
    except BrokenPipeError:
        # Python flushes stdout once more on exit; give it somewhere to go, or
        # it prints "Exception ignored … BrokenPipeError" and exits 120.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
