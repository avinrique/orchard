#!/usr/bin/env python3
"""
diskscope — developer-focused disk usage analyzer for macOS.

Scans your disk once, tells you where the space actually went, and separates
"this is junk you can delete" from "this is your data". Knows about
node_modules, virtualenvs, Xcode, Docker, Ollama, browser caches, package
manager caches and build output.

    diskscope              full scan + dashboard
    diskscope top          biggest folders (from last scan)
    diskscope junk         reclaimable-space report
    diskscope clean        delete reclaimable stuff (dry-run unless --apply)
    diskscope report       open an HTML dashboard in the browser

No third-party dependencies.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import heapq
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

VERSION = "1.0"
HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".cache", "diskscope")
SCAN_FILE = os.path.join(STATE_DIR, "scan.json")
IGNORE_FILE = os.path.join(HOME, ".config", "diskscope", "ignore")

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
    C = dict.fromkeys(
        "r b d red grn yel blu mag cya gry".split(), "")


def human(n: float) -> str:
    """1234567 -> '1.2 MB' (base 1024, matches Finder closely enough)."""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:,.1f} {unit}" if n < 10 else f"{n:,.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def parse_size(s: str) -> int:
    """'500M' / '2g' / '1024' -> bytes."""
    s = str(s).strip().upper()
    mult = 1
    for suf, m in (("K", 1024), ("M", 1024**2), ("G", 1024**3), ("T", 1024**4)):
        if s.endswith(suf) or s.endswith(suf + "B"):
            mult = m
            s = s.rstrip("B").rstrip(suf)
            break
    return int(float(s) * mult)


def tilde(p: str) -> str:
    return "~" + p[len(HOME):] if p.startswith(HOME) else p


def bar(frac: float, width: int = 24, color: str = "") -> str:
    frac = max(0.0, min(1.0, frac))
    filled = int(round(frac * width))
    return f"{color}{'█' * filled}{C['gry']}{'░' * (width - filled)}{C['r']}"


def age_days(mtime: float) -> int:
    return int((time.time() - mtime) / 86400)

# ─────────────────────────────────────────────────────── classification rules
#
# tier:  "safe"    regenerated automatically, deleting costs you nothing but time
#        "rebuild" needs one command to restore (npm install, pip install…)
#        "review"  might be real data — always look before deleting

@dataclass
class Rule:
    key: str            # category id
    label: str          # human label
    tier: str
    restore: str = ""   # how to get it back
    names: tuple = ()   # exact directory names anywhere
    paths: tuple = ()   # path prefixes, ~ expanded
    stop: bool = True   # don't descend for reporting (size still counted)


RULES = [
    Rule("node_modules", "node_modules", "rebuild", "npm install",
         names=("node_modules",)),
    Rule("venv", "Python virtualenvs", "rebuild", "recreate the venv",
         names=(".venv", "venv", ".virtualenv", ".tox", ".conda")),
    Rule("pycache", "Python bytecode caches", "safe", "regenerates on next run",
         names=("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")),
    Rule("build", "Build output", "rebuild", "re-run your build",
         names=("dist", "build", ".next", ".nuxt", ".svelte-kit", ".turbo", ".cxx",
                ".parcel-cache", ".angular", "target", ".output", ".vite",
                "out", ".astro", ".docusaurus", "coverage", ".nyc_output")),
    Rule("xcode", "Xcode derived data & simulators", "safe", "Xcode rebuilds it",
         paths=("~/Library/Developer/Xcode/DerivedData",
                "~/Library/Developer/Xcode/iOS DeviceSupport",
                "~/Library/Developer/Xcode/watchOS DeviceSupport",
                "~/Library/Developer/CoreSimulator/Caches",
                "~/Library/Developer/CoreSimulator/Devices")),
    Rule("xcode_archives", "Xcode archives", "review", "not recoverable",
         paths=("~/Library/Developer/Xcode/Archives",)),
    Rule("pkgcache", "Package manager caches", "safe", "re-downloads on demand",
         paths=("~/.npm/_cacache", "~/Library/pnpm/store", "~/.pnpm-store",
                "~/.yarn/cache", "~/.yarn/berry/cache", "~/.bun/install/cache",
                "~/.cache/pip", "~/Library/Caches/pip", "~/.cargo/registry",
                "~/go/pkg/mod", "~/.m2/repository", "~/.gradle/caches",
                "~/.gem", "~/.cocoapods", "~/Library/Caches/CocoaPods",
                "~/Library/Caches/Homebrew", "~/Library/Caches/go-build",
                "~/.pyenv/cache", "~/.nvm/.cache", "~/.deno", "~/.electron",
                "~/Library/Caches/electron", "~/Library/Caches/ms-playwright",
                "~/Library/Caches/typescript", "~/.cache/puppeteer")),
    Rule("docker", "Docker disk image", "review",
         "docker system prune -a  (containers/images rebuild)",
         paths=("~/Library/Containers/com.docker.docker/Data",
                "~/.docker/desktop", "~/.colima", "~/.orbstack")),
    Rule("ollama", "Ollama models", "review", "ollama pull <model> to re-download",
         paths=("~/.ollama/models",)),
    Rule("browser", "Browser caches", "safe", "rebuilds as you browse",
         paths=("~/Library/Caches/Google",
                "~/Library/Caches/com.google.Chrome",
                "~/Library/Caches/com.apple.Safari",
                "~/Library/Caches/Firefox", "~/Library/Caches/BraveSoftware",
                "~/Library/Caches/company.thebrowser.Browser",
                "~/Library/Caches/com.microsoft.edgemac",
                "~/Library/Application Support/Google/Chrome/Default/Service Worker",
                "~/Library/Application Support/Google/Chrome/Default/Cache",
                "~/Library/Application Support/Google/Chrome/Profile 1/Cache")),
    Rule("appcache", "App caches", "safe", "apps rebuild them",
         paths=("~/Library/Caches", "~/.cache", "/Library/Caches")),
    Rule("logs", "Logs & diagnostics", "safe", "not needed",
         paths=("~/Library/Logs", "/Library/Logs",
                "~/Library/Application Support/CrashReporter")),
    Rule("trash", "Trash", "safe", "gone for good",
         paths=("~/.Trash",)),
    Rule("ios_backup", "iOS device backups", "review", "not recoverable",
         paths=("~/Library/Application Support/MobileSync/Backup",)),
    Rule("mail", "Mail downloads", "review", "re-download from server",
         paths=("~/Library/Mail",)),
    Rule("simruntime", "Simulator runtimes", "review",
         "re-download in Xcode settings",
         paths=("~/Library/Developer/CoreSimulator/Profiles/Runtimes",
                "/Library/Developer/CoreSimulator/Profiles/Runtimes")),
]

TIER_ORDER = {"safe": 0, "rebuild": 1, "review": 2}
TIER_COLOR = {"safe": C["grn"], "rebuild": C["yel"], "review": C["red"]}

_NAME_RULES = {}
for _r in RULES:
    for _n in _r.names:
        _NAME_RULES[_n] = _r
NAME_RULE_CATS = {r.key for r in RULES if r.names}
_PATH_RULES = sorted(
    ((os.path.expanduser(p).rstrip("/"), r) for r in RULES for p in r.paths),
    key=lambda t: -len(t[0]),
)

# Never descend into these — either system-owned, volatile, or a rabbit hole.
SKIP_DIRS = {
    "/System", "/Volumes", "/private/var/vm", "/private/var/db",
    "/dev", "/net", "/home", "/.vol", "/.Spotlight-V100",
    "/private/var/folders",
    os.path.expanduser("~/Library/Mobile Documents"),  # iCloud, may download
    os.path.expanduser("~/Library/CloudStorage"),
}


# A `node_modules` / `build` / `venv` inside these is part of something
# installed (an editor extension, a Claude extension, a global npm CLI, an app
# bundle, a Homebrew package), not a project's rebuildable output — `npm
# install` in your repo won't bring it back. Name rules never fire here; path
# rules still do.
INSTALLED_MARKERS = (
    ".app/", "/Library/Application Support/", "/Claude Extensions/",
    "/extensions/", "/lib/node_modules", "/.vscode-server/",
    "/.nvm/", "/.volta/", "/.bun/install/global", "/Library/pnpm/global",
    "/.npm-global/", "/.local/share/", "/.claude/", "/.rustup/",
    "/.cargo/", "/.pyenv/versions/", "/Library/Containers/",
    "/Library/Group Containers/", "/opt/homebrew/",
)


def is_installed_software(path: str) -> bool:
    p = path + "/"
    return any(m in p for m in INSTALLED_MARKERS)


def classify(path: str, name: str):
    """Return the Rule this directory belongs to, or None."""
    r = _NAME_RULES.get(name)
    if r is not None and not is_installed_software(path):
        return r
    for prefix, rule in _PATH_RULES:
        if path == prefix or path.startswith(prefix + "/"):
            return rule
    return None


# These are containers, not single blobs: capture each immediate child as its
# own line item so you see "Chrome — 3 GB" instead of "Caches — 19 GB".
CHILD_CAPTURE = {"appcache", "logs"}

# ──────────────────────────────────────────────────────────────────── scanner

@dataclass
class Item:
    """A reclaimable chunk of disk (a node_modules, a cache dir, …)."""
    path: str
    size: int
    files: int
    cat: str
    tier: str
    mtime: float = 0.0      # newest file inside
    ref_mtime: float = 0.0  # newest sibling activity — how stale the project is

    def to_json(self):
        return [self.path, self.size, self.files, self.cat, self.tier,
                round(self.mtime), round(self.ref_mtime)]

    @staticmethod
    def from_json(a):
        return Item(a[0], a[1], a[2], a[3], a[4], a[5], a[6])


TOP_FILES = 300         # how many individual big files to remember
BIG_FILE = 4 * 1024**2  # ignore anything smaller when hunting big files


def ext_of(name: str) -> str:
    """File extension, normalised — '' for the extensionless."""
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return ""
    e = name[dot + 1:].lower()
    return e if len(e) <= 12 and e.isalnum() else ""


class Ctx:
    def __init__(self, threshold: int, apparent: bool, tree_min: int = 1024**2):
        self.threshold = threshold
        self.tree_min = tree_min
        self.apparent = apparent
        self.tree: list = []        # [path, size, files, cat] every dir >= tree_min
        self.items: list[Item] = []
        self.files_seen = 0
        self.dirs_seen = 0
        self.denied = 0
        self.current = ""
        self.lock = threading.Lock()
        self.links: set = set()     # (dev, inode) of hardlinked files counted
        # Per-thread accumulators, merged at the end — a shared dict and heap
        # here would serialise the whole scan on one lock.
        self._tls = threading.local()
        self._parts: list = []

    def part(self) -> dict:
        p = getattr(self._tls, "p", None)
        if p is None:
            p = self._tls.p = {"ext": {}, "big": []}
            with self.lock:
                self._parts.append(p)
        return p

    def merge(self):
        """Fold the per-thread parts into (extension census, biggest files)."""
        ext: dict = {}
        big: list = []
        for p in self._parts:
            for k, v in p["ext"].items():
                e = ext.setdefault(k, [0, 0])
                e[0] += v[0]
                e[1] += v[1]
            big.extend(p["big"])
        big.sort(key=lambda t: -t[0])
        return ext, big[:TOP_FILES]

    def size_of(self, st) -> int:
        # Blocks, not st_size: matches what the disk actually gives back
        # (APFS compression and sparse files make st_size a lie).
        if self.apparent:
            return st.st_size
        return getattr(st, "st_blocks", 0) * 512

    def file_size(self, st) -> int:
        # A file with several hardlinks takes its space once, as in `du`:
        # the first name seen carries the size, the others count as 0.
        if st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            with self.lock:
                if key in self.links:
                    return 0
                self.links.add(key)
        return self.size_of(st)


def _walk(path, dev, ctx: Ctx, record=True, child_rule=None, inside=False):
    """Recursively size `path`. Returns (bytes, files, newest_mtime)."""
    total = 0
    nfiles = 0
    newest = 0.0
    local_newest = 0.0      # newest immediate entry that is NOT a captured dir
    mine: list[Item] = []   # items captured directly at this level
    part = None             # this thread's census bucket, fetched on first file

    try:
        it = os.scandir(path)
    except PermissionError:
        with ctx.lock:
            ctx.denied += 1
        return 0, 0, 0.0
    except OSError:
        return 0, 0, 0.0

    with it:
        while True:
            try:
                entry = next(it)
            except StopIteration:
                break
            except OSError:
                break
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            if entry.is_symlink():
                total += ctx.size_of(st)
                nfiles += 1
                continue

            if entry.is_dir(follow_symlinks=False):
                sub = entry.path
                if sub in SKIP_DIRS or st.st_dev != dev:
                    continue
                total += ctx.size_of(st)

                if inside:
                    sz, fl, mt = _walk(sub, dev, ctx, record=False, inside=True)
                    total += sz
                    nfiles += fl
                    newest = max(newest, mt)
                    continue

                rule = classify(sub, entry.name) or child_rule

                if rule is not None and rule.key in CHILD_CAPTURE and child_rule is None:
                    # Descend one level; its children become the line items.
                    sz, fl, mt = _walk(sub, dev, ctx, record=record, child_rule=rule)
                elif rule is not None:
                    sz, fl, mt = _walk(sub, dev, ctx, record=False, inside=True)
                    item = Item(sub, sz + ctx.size_of(st), fl, rule.key,
                                rule.tier, mt)
                    if sz >= ctx.threshold // 8:
                        mine.append(item)
                        ctx.items.append(item)
                    if sz >= ctx.tree_min:
                        # A leaf in the tree: you can see it, not open it.
                        ctx.tree.append([sub, sz + ctx.size_of(st), fl, rule.key])
                else:
                    sz, fl, mt = _walk(sub, dev, ctx, record=record)
                    local_newest = max(local_newest, st.st_mtime, mt)
                    if sz >= ctx.tree_min:
                        ctx.tree.append([sub, sz + ctx.size_of(st), fl, ""])

                total += sz
                nfiles += fl
                newest = max(newest, mt)
                with ctx.lock:
                    ctx.dirs_seen += 1
                    if ctx.dirs_seen % 256 == 0:
                        ctx.current = sub
            else:
                fsz = ctx.file_size(st)
                total += fsz
                nfiles += 1
                newest = max(newest, st.st_mtime)
                local_newest = max(local_newest, st.st_mtime)

                if part is None:
                    part = ctx.part()
                e = part["ext"].setdefault(ext_of(entry.name), [0, 0])
                e[0] += fsz
                e[1] += 1
                if fsz >= BIG_FILE:
                    h = part["big"]
                    rec = (fsz, entry.path, st.st_mtime)
                    if len(h) < TOP_FILES:
                        heapq.heappush(h, rec)
                    elif fsz > h[0][0]:
                        heapq.heapreplace(h, rec)

    if mine:
        # "How long since anyone touched the project around this?"
        ref = max(local_newest, 0.0)
        for item in mine:
            item.ref_mtime = ref or item.mtime

    with ctx.lock:
        ctx.files_seen += nfiles
    return total, nfiles, newest


class Progress(threading.Thread):
    def __init__(self, ctx: Ctx):
        super().__init__(daemon=True)
        self.ctx = ctx
        self.stop = threading.Event()
        self.t0 = time.time()

    def run(self):
        if not (sys.stderr and sys.stderr.isatty()):
            return
        spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        i = 0
        while not self.stop.wait(0.12):
            c = self.ctx
            head = (f"  {spin[i % 10]} scanning  "
                    f"{c.dirs_seen:,} dirs · {c.files_seen:,} files  ")
            # Stay on one line: a frame wider than the terminal wraps, and
            # \r only rewinds the last row — the rest scrolls away as garbage.
            try:
                cols = os.get_terminal_size(sys.stderr.fileno()).columns
            except OSError:
                cols = 80
            room = max(0, min(46, cols - len(head) - 1))
            cur = tilde(c.current)
            if len(cur) > room:
                cur = ("…" + cur[len(cur) - room + 1:]) if room else ""
            sys.stderr.write(
                f"\r\033[K{head[:max(0, cols - 1)]}"
                f"{C['gry']}{cur}{C['r']}")
            sys.stderr.flush()
            i += 1
        sys.stderr.write("\r\033[K")
        sys.stderr.flush()


CURRENT: "Ctx | None" = None   # the in-flight scan, for progress readers


def scan(roots, threshold: int, apparent=False, jobs=8, tree_min=1024**2) -> dict:
    global CURRENT
    ctx = Ctx(threshold, apparent, tree_min)
    CURRENT = ctx
    prog = Progress(ctx)
    prog.start()
    t0 = time.time()
    total = 0

    try:
        for root in roots:
            root = os.path.realpath(os.path.expanduser(root))
            if not os.path.isdir(root):
                continue
            try:
                dev = os.stat(root).st_dev
            except OSError:
                continue

            # Fan out over the root's immediate children — most of the wall
            # clock is stat() latency, so threads genuinely help here.
            try:
                kids = [e for e in os.scandir(root)]
            except OSError:
                continue

            results = {}
            mine: list[Item] = []   # project folders sitting directly in the root
            local_newest = 0.0      # newest thing beside them, as in _walk
            import concurrent.futures as cf
            with cf.ThreadPoolExecutor(max_workers=jobs) as pool:
                futs = {}
                for e in kids:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if e.is_symlink():
                        total += ctx.size_of(st)
                        continue
                    if not e.is_dir(follow_symlinks=False):
                        # A loose file in the root counts like any other:
                        # ~/huge.iso belongs in `files` and `types` too.
                        fsz = ctx.file_size(st)
                        total += fsz
                        local_newest = max(local_newest, st.st_mtime)
                        part = ctx.part()
                        ext = part["ext"].setdefault(ext_of(e.name), [0, 0])
                        ext[0] += fsz
                        ext[1] += 1
                        if fsz >= BIG_FILE:
                            part["big"].append((fsz, e.path, st.st_mtime))
                        with ctx.lock:
                            ctx.files_seen += 1
                        continue
                    if e.path in SKIP_DIRS or st.st_dev != dev:
                        continue
                    rule = classify(e.path, e.name)
                    if rule is not None and rule.key not in CHILD_CAPTURE:
                        futs[pool.submit(_walk, e.path, dev, ctx, False, None, True)] = (e, rule, st)
                    elif rule is not None:
                        futs[pool.submit(_walk, e.path, dev, ctx, True, rule, False)] = (e, None, st)
                    else:
                        futs[pool.submit(_walk, e.path, dev, ctx, True, None, False)] = (e, None, st)

                for fut in cf.as_completed(futs):
                    e, rule, st = futs[fut]
                    try:
                        sz, fl, mt = fut.result()
                    except Exception:
                        continue
                    sz += ctx.size_of(st)
                    total += sz
                    if rule is not None:
                        item = Item(e.path, sz, fl, rule.key, rule.tier, mt, mt)
                        ctx.items.append(item)
                        if rule.key in NAME_RULE_CATS:
                            mine.append(item)
                    elif classify(e.path, e.name) is None:
                        local_newest = max(local_newest, st.st_mtime, mt)
                    if sz >= ctx.tree_min:
                        ctx.tree.append([e.path, sz, fl, rule.key if rule else ""])
                    results[e.path] = sz

            # A node_modules / venv / build directly in the root is as stale as
            # the project around it, exactly like one found deeper down — not
            # as stale as its own newest file. (Trash and caches keep theirs.)
            for item in mine:
                item.ref_mtime = local_newest or item.mtime
    finally:
        prog.stop.set()
        prog.join(timeout=1)

    ctx.tree.sort(key=lambda d: -d[1])
    ctx.items.sort(key=lambda i: -i.size)
    exts, big = ctx.merge()
    # "Where it went" wants containers, not the reclaimable leaves inside them.
    dirs = [d[:3] for d in ctx.tree if d[1] >= threshold and not d[3]]
    return {
        "version": VERSION,
        "ts": time.time(),
        "elapsed": time.time() - t0,
        "roots": [os.path.realpath(os.path.expanduser(r)) for r in roots],
        "threshold": threshold,
        "total": total,
        "files": ctx.files_seen,
        "dirs_seen": ctx.dirs_seen,
        "denied": ctx.denied,
        "volume": volume_info(),
        "dirs": dirs[:4000],
        "tree": ctx.tree,
        "tree_min": tree_min,
        "exts": sorted(([k] + v for k, v in exts.items()),
                       key=lambda r: -r[1])[:60],
        "big": [[p, sz, round(mt)] for sz, p, mt in big],
        "items": [i.to_json() for i in ctx.items],
    }


def volume_info() -> dict:
    try:
        st = os.statvfs("/System/Volumes/Data")
    except OSError:
        st = os.statvfs("/")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {"total": total, "free": free, "used": total - free}

# ────────────────────────────────────────────────────────────────── reporting

CAT_LABEL = {r.key: r.label for r in RULES}
CAT_RESTORE = {r.key: r.restore for r in RULES}
CAT_TIER = {r.key: r.tier for r in RULES}

# Deleting these blind would break something or throw away real data —
# diskscope reports them but never removes them for you.
NO_AUTO_DELETE = {"docker", "ollama", "mail", "ios_backup", "simruntime",
                  "xcode_archives"}


def load_scan(quiet=False) -> dict | None:
    try:
        with open(SCAN_FILE) as f:
            data = json.load(f)
        # Valid JSON is not yet a scan: anything else in that file must read
        # as "no scan", not as a KeyError three calls later.
        items_of(data)
        if not all(k in data for k in ("ts", "elapsed", "files", "dirs", "volume")):
            raise ValueError("not a diskscope scan")
        return data
    except (OSError, ValueError, LookupError, TypeError):
        if not quiet:
            print(f"  {C['yel']}no scan yet{C['r']} — run {C['b']}diskscope scan{C['r']} first")
        return None


def save_scan(data: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = SCAN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, SCAN_FILE)


def items_of(data) -> list[Item]:
    return [Item.from_json(a) for a in data["items"]]


def group_items(items: list[Item]) -> list[dict]:
    """Collapse items into per-category groups, biggest first."""
    g: dict[str, dict] = {}
    for it in items:
        e = g.setdefault(it.cat, {"cat": it.cat, "size": 0, "n": 0,
                                  "tier": it.tier, "stale": 0, "items": []})
        e["size"] += it.size
        e["n"] += 1
        e["items"].append(it)
        if it.ref_mtime and age_days(it.ref_mtime) >= 90:
            e["stale"] += 1
    for e in g.values():
        e["items"].sort(key=lambda i: -i.size)
    return sorted(g.values(), key=lambda e: -e["size"])


def print_header(data):
    v = data["volume"]
    used_frac = v["used"] / v["total"] if v["total"] else 0
    col = C["grn"] if used_frac < 0.7 else (C["yel"] if used_frac < 0.88 else C["red"])
    age = age_days(data["ts"])
    when = "just now" if time.time() - data["ts"] < 120 else (
        f"{int((time.time()-data['ts'])//60)}m ago" if age < 1 else f"{age}d ago")
    print()
    print(f"  {C['b']}DISKSCOPE{C['r']}  {C['gry']}scan {when} · "
          f"{data['files']:,} files · {data['elapsed']:.0f}s{C['r']}")
    print()
    print(f"  {bar(used_frac, 28, col)}  {col}{human(v['used'])} used{C['r']} "
          f"of {human(v['total'])}   {C['b']}{human(v['free'])} free{C['r']}")
    print()


def print_tree(data, n=14):
    """Where the space went, as a collapsing folder list."""
    dirs = data["dirs"]
    if not dirs:
        return
    roots = data["roots"]
    # Keep only the shallowest interesting folders: a child is skipped when its
    # parent is already listed and the child is not the dominant part of it.
    shown, seen = [], []
    drilled: dict = {}
    # Equal-size ties: shallower path first, so we skip Foo.app/Contents
    # rather than skipping Foo.app.
    dirs = sorted(dirs, key=lambda d: (-d[1], d[0].count("/")))
    for path, size, files in dirs:
        parent = None
        for pp, ps in seen:
            if path.startswith(pp + "/"):
                parent = (pp, ps)
                break
        if parent is not None:
            # Only follow a folder inwards when the space really is in one
            # child, and only one hop deep — nobody needs .git/objects/pack.
            ratio = size / parent[1] if parent[1] else 0
            if not (0.55 <= ratio < 0.92) or drilled.get(parent[0], 0) >= 1:
                continue
            drilled[parent[0]] = drilled.get(parent[0], 0) + 1
            drilled[path] = 1
        seen.append((path, size))
        shown.append((path, size, files))
        if len(shown) >= n:
            break

    top = shown[0][1] if shown else 1
    print(f"  {C['b']}WHERE IT WENT{C['r']}")
    for path, size, files in shown:
        depth = 0
        for r in roots:
            if path.startswith(r + "/"):
                depth = path[len(r):].count("/") - 1
                break
        name = tilde(path)
        if len(name) > 42:
            name = "…" + name[-41:]
        print(f"   {human(size):>9}  {bar(size / top, 14, C['blu'])}  "
              f"{C['gry']}{'  ' * min(depth, 3)}{C['r']}{name}"
              f"  {C['gry']}{files:,} files{C['r']}")
    print()


def print_junk(data, limit_per_cat=3):
    items = items_of(data)
    groups = group_items(items)
    if not groups:
        print(f"  {C['grn']}nothing obviously reclaimable — nice{C['r']}\n")
        return 0

    reclaim = sum(g["size"] for g in groups)
    # What `clean` would really take: not the [manual] kinds, nothing outside
    # home, nothing on the ignore list.
    auto = sum(i.size for i in select(data, ignores=load_ignores()))
    print(f"  {C['b']}RECLAIMABLE{C['r']}  {C['b']}{human(reclaim)}{C['r']} total "
          f"{C['gry']}·{C['r']} {C['grn']}{human(auto)}{C['r']} "
          f"{C['gry']}safe for `diskscope clean`{C['r']}")
    print()
    for g in groups:
        tier = g["tier"]
        tc = TIER_COLOR.get(tier, "")
        label = CAT_LABEL.get(g["cat"], g["cat"])
        flag = "" if g["cat"] not in NO_AUTO_DELETE else f"  {C['gry']}[manual]{C['r']}"
        stale = (f"  {C['gry']}· {g['stale']} untouched 90d+{C['r']}"
                 if g["stale"] else "")
        print(f"   {tc}●{C['r']} {human(g['size']):>9}  {C['b']}{label}{C['r']}"
              f"  {C['gry']}({g['n']}){C['r']}{stale}{flag}")
        for it in g["items"][:limit_per_cat]:
            name = tilde(it.path)
            if len(name) > 52:
                name = "…" + name[-51:]
            aged = f"{age_days(it.ref_mtime or it.mtime)}d" if (it.ref_mtime or it.mtime) else ""
            print(f"       {C['gry']}{human(it.size):>9}  {name:<52} {aged:>5}{C['r']}")
        if g["n"] > limit_per_cat:
            rest = sum(i.size for i in g["items"][limit_per_cat:])
            print(f"       {C['gry']}{human(rest):>9}  + {g['n']-limit_per_cat} more{C['r']}")
    print()
    return reclaim


def print_advice(data):
    tips = []
    cats = {a[3] for a in data["items"]}
    if shutil.which("docker") and "docker" in cats:
        tips.append(("docker system prune -af --volumes",
                     "drop stopped containers, unused images & volumes"))
    if shutil.which("brew"):
        tips.append(("brew cleanup --prune=all", "old formula versions & downloads"))
    if shutil.which("xcrun") and "xcode" in cats:
        tips.append(("xcrun simctl delete unavailable", "dead simulator devices"))
    if "ollama" in cats and shutil.which("ollama"):
        tips.append(("ollama list", "then `ollama rm <model>` for ones you don't use"))
    snaps = local_snapshots()
    if snaps:
        tips.append((f"tmutil deletelocalsnapshots {snaps[0]}",
                     f"{len(snaps)} Time Machine local snapshot(s) holding space"))
    if not tips:
        return
    print(f"  {C['b']}ALSO WORTH RUNNING{C['r']}")
    for cmd, why in tips:
        print(f"   {C['cya']}{cmd}{C['r']}\n       {C['gry']}{why}{C['r']}")
    print()


def local_snapshots() -> list[str]:
    try:
        out = subprocess.run(["tmutil", "listlocalsnapshots", "/"],
                             capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return []
    return [l.rsplit(".", 1)[-1] for l in out.splitlines()
            if "com.apple.TimeMachine" in l]

# ──────────────────────────────────────────────────────────── the folder tree

def build_tree(data) -> dict:
    """Flat [path, size, files, cat] list -> {path: node} with children.

    Every ancestor of a recorded folder is itself recorded (a parent is never
    smaller than its child), so parents resolve by dirname alone.
    """
    nodes = {}
    for path, size, files, cat in data.get("tree", []):
        nodes[path] = {"path": path, "size": size, "files": files,
                       "cat": cat, "kids": []}
    roots = []
    for path, n in nodes.items():
        parent = nodes.get(os.path.dirname(path))
        (parent["kids"] if parent else roots).append(n)
    for n in nodes.values():
        n["kids"].sort(key=lambda k: -k["size"])
    roots.sort(key=lambda k: -k["size"])
    return {"nodes": nodes, "roots": roots}


def print_tree_view(data, start=None, depth=3, width=6):
    t = build_tree(data)
    if start:
        start = os.path.realpath(os.path.expanduser(start))
        node = t["nodes"].get(start)
        # A scanned root has no node of its own — its children are the tops.
        tops = [node] if node else [n for n in t["roots"]
                                    if os.path.dirname(n["path"]) == start][:width]
        if not tops:
            print(f"  {C['yel']}{tilde(start)} is not in the last scan{C['r']}"
                  f"  {C['gry']}(too small, or not scanned){C['r']}\n")
            return 1
    else:
        tops = t["roots"][:width]

    def walk(n, lvl, parent_size):
        pct = (n["size"] / parent_size * 100) if parent_size else 100.0
        name = os.path.basename(n["path"]) or n["path"]
        tag = ""
        if n["cat"]:
            tc = TIER_COLOR.get(CAT_TIER.get(n["cat"], ""), "")
            tag = f"  {tc}●{C['r']} {C['gry']}{CAT_LABEL.get(n['cat'], n['cat'])}{C['r']}"
        arrow = "▸" if (n["kids"] and lvl >= depth) else ("▾" if n["kids"] else " ")
        print(f"   {human(n['size']):>9}  {C['gry']}{pct:5.1f}%{C['r']}  "
              f"{'  ' * lvl}{C['gry']}{arrow}{C['r']} {name}{tag}"
              f"  {C['gry']}{n['files']:,}{C['r']}")
        if lvl < depth:
            for k in n["kids"][:width]:
                walk(k, lvl + 1, n["size"])
            rest = n["kids"][width:]
            if rest:
                print(f"   {human(sum(k['size'] for k in rest)):>9}  {C['gry']}"
                      f"       {'  ' * (lvl + 1)}  + {len(rest)} more{C['r']}")

    print(f"  {C['b']}FOLDER TREE{C['r']}  {C['gry']}size · share of parent · "
          f"name · files{C['r']}\n")
    for n in tops:
        walk(n, 0, n["size"])
        print()
    return 0


def print_files(data, n=25):
    big = data.get("big") or []
    if not big:
        print(f"  {C['gry']}no single file over {human(BIG_FILE)}{C['r']}\n")
        return
    print(f"  {C['b']}BIGGEST FILES{C['r']}")
    for path, size, mt in big[:n]:
        name = tilde(path)
        if len(name) > 58:
            name = "…" + name[-57:]
        print(f"   {human(size):>9}  {name:<58} {C['gry']}{age_days(mt)}d{C['r']}")
    print()


def print_types(data, n=18):
    exts = data.get("exts") or []
    if not exts:
        return
    top = exts[0][1] or 1       # all-empty files: every size is 0
    print(f"  {C['b']}BY FILE TYPE{C['r']}")
    for ext, size, count in exts[:n]:
        label = ("." + ext) if ext else "(no extension)"
        print(f"   {human(size):>9}  {bar(size / top, 14, C['blu'])}  "
              f"{label:<16} {C['gry']}{count:,} files{C['r']}")
    print()


# ────────────────────────────────────────────────────────────────── duplicates

DUPE_FILE = os.path.join(STATE_DIR, "dupes.json")
CHUNK = 1 << 16


def _digest(path: str, whole: bool) -> str | None:
    """Hash a file — head+tail only unless `whole`, which is the tiebreaker."""
    h = hashlib.blake2b(digest_size=16)
    try:
        with open(path, "rb", buffering=0) as f:
            if whole:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            else:
                h.update(f.read(CHUNK))
                try:
                    f.seek(-CHUNK, os.SEEK_END)
                    h.update(f.read(CHUNK))
                except OSError:
                    pass
    except OSError:
        return None
    return h.hexdigest()


def find_dupes(roots, min_size: int, on_progress=None) -> dict:
    """Identical files, found in three passes: size, then head+tail, then full.

    Caches and build output are skipped outright — duplicate files inside a
    node_modules are real but not something you would ever delete one at a time.
    """
    t0 = time.time()
    by_size: dict = {}
    scanned = 0
    links: set = set()      # hardlinks are one file with two names, not dupes

    def collect(path, dev):
        nonlocal scanned
        try:
            it = os.scandir(path)
        except OSError:
            return
        with it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if (entry.path in SKIP_DIRS or st.st_dev != dev
                            or classify(entry.path, entry.name) is not None):
                        continue
                    collect(entry.path, dev)
                elif st.st_size >= min_size:
                    if st.st_nlink > 1:
                        if (st.st_dev, st.st_ino) in links:
                            continue
                        links.add((st.st_dev, st.st_ino))
                    by_size.setdefault(st.st_size, []).append(entry.path)
                    scanned += 1
                    if on_progress and scanned % 2000 == 0:
                        on_progress("indexing", scanned, 0)

    for root in roots:
        root = os.path.realpath(os.path.expanduser(root))
        try:
            collect(root, os.stat(root).st_dev)
        except OSError:
            continue

    # Pass 2: cheap hash of the ends, only where a size is shared.
    cand = [(sz, ps) for sz, ps in by_size.items() if len(ps) > 1]
    by_head: dict = {}
    done = 0
    total = sum(len(ps) for _, ps in cand)
    for sz, paths in cand:
        for p in paths:
            d = _digest(p, whole=False)
            done += 1
            if on_progress and done % 200 == 0:
                on_progress("hashing", done, total)
            if d:
                by_head.setdefault((sz, d), []).append(p)

    # Pass 3: full hash decides. Only groups that survived pass 2 get read.
    groups = []
    for (sz, _), paths in by_head.items():
        if len(paths) < 2:
            continue
        full: dict = {}
        for p in paths:
            d = _digest(p, whole=True)
            if d:
                full.setdefault(d, []).append(p)
        for copies in full.values():
            if len(copies) > 1:
                copies.sort(key=lambda p: (len(p), p))
                groups.append({"size": sz, "n": len(copies),
                               "waste": sz * (len(copies) - 1),
                               "paths": copies})

    groups.sort(key=lambda g: -g["waste"])
    return {"ts": time.time(), "elapsed": time.time() - t0,
            "roots": [os.path.realpath(os.path.expanduser(r)) for r in roots],
            "min_size": min_size, "indexed": scanned,
            "waste": sum(g["waste"] for g in groups), "groups": groups}


def print_dupes(dupes, n=12):
    groups = dupes["groups"]
    if not groups:
        print(f"  {C['grn']}no duplicate files over "
              f"{human(dupes['min_size'])}{C['r']}\n")
        return
    print(f"  {C['b']}DUPLICATE FILES{C['r']}  {C['b']}{human(dupes['waste'])}{C['r']} "
          f"wasted across {len(groups)} groups "
          f"{C['gry']}· {dupes['indexed']:,} files indexed in "
          f"{dupes['elapsed']:.0f}s{C['r']}\n")
    for g in groups[:n]:
        print(f"   {C['b']}{human(g['waste']):>9}{C['r']} wasted  "
              f"{C['gry']}{g['n']} copies × {human(g['size'])}{C['r']}")
        for i, p in enumerate(g["paths"]):
            mark = f"{C['grn']}keep{C['r']}" if i == 0 else f"{C['red']}dupe{C['r']}"
            name = tilde(p)
            if len(name) > 62:
                name = "…" + name[-61:]
            print(f"       {mark}  {C['gry']}{name}{C['r']}")
    if len(groups) > n:
        rest = sum(g["waste"] for g in groups[n:])
        print(f"\n   {C['gry']}+ {len(groups)-n} more groups, "
              f"{human(rest)} wasted{C['r']}")
    print()


# ─────────────────────────────────────────────────────────────────── cleaning

def load_ignores(extra=()) -> list[str]:
    """Patterns from ~/.config/diskscope/ignore plus --exclude flags."""
    pats = list(extra or ())
    try:
        with open(IGNORE_FILE) as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if line:
                    pats.append(line)
    except OSError:
        pass
    return [os.path.expanduser(p).rstrip("/") for p in pats]


def is_ignored(path: str, pats) -> bool:
    """A pattern with a wildcard is a glob; otherwise a substring/prefix."""
    for pat in pats:
        if any(ch in pat for ch in "*?["):
            if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path, pat + "/*"):
                return True
        elif pat in path:
            return True
    return False


def select(data, cats=None, tiers=None, older=0, min_size=0,
           ignores=()) -> list[Item]:
    out = []
    for it in items_of(data):
        if it.cat in NO_AUTO_DELETE:
            continue
        if it.cat in NAME_RULE_CATS and is_installed_software(it.path):
            continue          # scans from older versions may still hold these
        if ignores and is_ignored(it.path, ignores):
            continue
        if cats and it.cat not in cats:
            continue
        if tiers and it.tier not in tiers:
            continue
        if older and age_days(it.ref_mtime or it.mtime) < older:
            continue
        if it.size < min_size:
            continue
        if not it.path.startswith(HOME + "/"):
            continue          # never touch anything outside your home dir
        out.append(it)
    return sorted(out, key=lambda i: -i.size)


def touched_since(path: str, cutoff: float) -> bool:
    """Has the project around `path` been modified after `cutoff`?

    Asked of the disk as it is now. It reads the same siblings the scan takes
    ref_mtime from — but the scan's answer is as old as the scan, and
    `clean --older` is about to delete on the strength of it.
    """
    def newer(d, top=False):
        seen, subs = False, []      # seen: there is something beside `path`
        try:
            entries = list(os.scandir(d))
        except OSError:
            return False, False
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if e.is_symlink() or (top and e.path == path):
                continue
            isdir = e.is_dir(follow_symlinks=False)
            if isdir:
                if top and classify(e.path, e.name) is not None:
                    continue
                subs.append(e.path)
            seen = True
            if (top or not isdir) and st.st_mtime > cutoff:
                return True, True
        return any(newer(s)[0] for s in subs), seen

    hit, beside = newer(os.path.dirname(path), top=True)
    return hit if beside else newer(path)[0]


def git_tracked(path: str) -> bool:
    """Does git track any file inside `path`?

    `build`, `dist`, `out`, `target` are matched by name alone, and some repos
    commit them (data exports, a published dist). Those are source, not
    rebuildable output, so they are never deleted.
    """
    try:
        r = subprocess.run(["git", "-C", path, "ls-files", "-z", "--", "."],
                           capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and bool(r.stdout)


def do_clean(args):
    data = load_scan()
    if not data:
        return 1
    cats = set(args.only.split(",")) if args.only else None
    tiers = set(args.tier.split(",")) if args.tier else None
    picks = select(data, cats, tiers, args.older, parse_size(args.min),
                   load_ignores(args.exclude))
    if args.older:
        # --older was answered from the cached scan, which may be weeks old.
        # A project picked up again since then is not "untouched for N days".
        cutoff = time.time() - args.older * 86400
        fresh = [p for p in picks if not (p.cat in NAME_RULE_CATS
                                          and touched_since(p.path, cutoff))]
        if len(fresh) < len(picks):
            print(f"  {C['yel']}skipping {len(picks) - len(fresh)}{C['r']} "
                  f"{C['gry']}touched since the scan — run diskscope scan "
                  f"to refresh{C['r']}")
        picks = fresh
    tracked = [p for p in picks if p.cat in NAME_RULE_CATS and git_tracked(p.path)]
    if tracked:
        print(f"  {C['yel']}skipping {len(tracked)}{C['r']} "
              f"{C['gry']}holding files tracked in git:{C['r']}")
        for p in tracked[:5]:
            print(f"     {C['gry']}{tilde(p.path)}{C['r']}")
        picks = [p for p in picks if p not in tracked]
    if not picks:
        print(f"  {C['grn']}nothing matches those filters{C['r']}")
        return 0

    total = sum(p.size for p in picks)
    print()
    print(f"  {C['b']}{'DELETING' if args.apply else 'WOULD DELETE'}{C['r']}  "
          f"{len(picks)} items · {C['b']}{human(total)}{C['r']}")
    print()
    for p in picks[: (None if args.all else 40)]:
        tc = TIER_COLOR.get(p.tier, "")
        name = tilde(p.path)
        if len(name) > 58:
            name = "…" + name[-57:]
        print(f"   {tc}●{C['r']} {human(p.size):>9}  {name}"
              f"  {C['gry']}{age_days(p.ref_mtime or p.mtime)}d{C['r']}")
    if not args.all and len(picks) > 40:
        print(f"     {C['gry']}… and {len(picks)-40} more (--all to list){C['r']}")
    print()

    restores = sorted({CAT_RESTORE.get(p.cat, "") for p in picks} - {""})
    if restores:
        print(f"  {C['gry']}to restore: {' · '.join(restores)}{C['r']}\n")

    if not args.apply:
        print(f"  {C['gry']}dry run — add {C['r']}{C['b']}--apply{C['r']}"
              f"{C['gry']} to actually delete{C['r']}\n")
        return 0

    if not args.yes:
        try:
            ans = input(f"  delete {C['b']}{human(total)}{C['r']}? type "
                        f"{C['b']}yes{C['r']}: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if ans != "yes":
            print("  aborted")
            return 1

    freed = 0
    failed = 0
    gone = set()
    tty = sys.stderr.isatty()
    for i, p in enumerate(picks, 1):
        # A real directory, still: if the path became a symlink since the scan,
        # emptying "it" would empty whatever the link points at.
        if os.path.islink(p.path) or not os.path.isdir(p.path):
            continue
        if tty:
            sys.stderr.write(f"\r\033[K  removing {i}/{len(picks)}  {tilde(p.path)[:60]}")
        try:
            if p.cat == "trash":
                for e in os.scandir(p.path):     # empty it, keep the folder
                    (shutil.rmtree(e.path, ignore_errors=True)
                     if e.is_dir(follow_symlinks=False) else os.unlink(e.path))
            else:
                shutil.rmtree(p.path)
            freed += p.size
            gone.add(p.path)
        except Exception:
            failed += 1
    if tty:
        sys.stderr.write("\r\033[K")

    print(f"  {C['grn']}freed ~{human(freed)}{C['r']}"
          + (f"  {C['yel']}({failed} failed — permissions or in use){C['r']}" if failed else ""))
    v = volume_info()
    print(f"  {C['gry']}{human(v['free'])} free now{C['r']}\n")
    # The cached scan is stale the moment we delete something. (`gone` and not
    # just "does it still exist": an emptied Trash is still a folder.)
    data["items"] = [it.to_json() for it in items_of(data)
                     if it.path not in gone and os.path.exists(it.path)]
    data["tree"] = [t for t in data.get("tree", []) if os.path.exists(t[0])]
    data["volume"] = v
    save_scan(data)
    return 0

# ──────────────────────────────────────────────────────────────────────── cli

DEFAULT_ROOTS = [HOME, "/Applications", "/Library/Caches", "/opt/homebrew"]


def do_scan(args) -> dict:
    roots = args.paths or DEFAULT_ROOTS
    for r in args.paths:
        # Otherwise a mistyped path scans nothing, reports "nothing
        # reclaimable" and replaces the cached scan with that.
        if not os.path.isdir(os.path.expanduser(r)):
            sys.exit(f"diskscope: {r}: not a folder")
    data = scan(roots, parse_size(args.min), apparent=args.apparent,
                jobs=max(1, args.jobs))
    save_scan(data)
    return data


def do_top(args):
    data = load_scan()
    if not data:
        return 1
    print()
    print_tree(data, args.n)
    return 0


def cmd_report(args):
    data = load_scan()
    if not data:
        return 1
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from html_report import write_report
    out = write_report(data, args.out)
    print(f"  {C['grn']}report{C['r']}  {out}")
    if not args.no_open:
        subprocess.run(["open", out])
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="diskscope",
        description="Find out where your disk went, and get it back.")
    p.add_argument("--version", action="version", version=f"diskscope {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    def add_scan_flags(sp):
        sp.add_argument("paths", nargs="*", help="folders to scan (default: home, /Applications, caches)")
        sp.add_argument("--min", default="50M", type=parse_size,
                        help="ignore folders under this size (default 50M)")
        sp.add_argument("--apparent", action="store_true", help="use file sizes, not disk blocks")
        sp.add_argument("--jobs", type=int, default=8, help="parallel workers (default 8)")

    sp = sub.add_parser("scan", help="rescan the disk and show the dashboard")
    add_scan_flags(sp)
    sp.add_argument("--json", action="store_true", help="print raw JSON instead")

    sp = sub.add_parser("top", help="biggest folders from the last scan")
    sp.add_argument("-n", type=int, default=25)

    sub.add_parser("junk", help="what you can delete, grouped by kind")

    sp = sub.add_parser("tree", help="drill down through folders, TreeSize style")
    sp.add_argument("path", nargs="?", help="folder to open (default: the top of each root)")
    sp.add_argument("--depth", type=int, default=3, help="levels to expand (default 3)")
    sp.add_argument("--width", type=int, default=6, help="children per level (default 6)")

    sp = sub.add_parser("files", help="biggest individual files")
    sp.add_argument("-n", type=int, default=25)

    sp = sub.add_parser("types", help="disk usage by file extension")
    sp.add_argument("-n", type=int, default=18)

    sp = sub.add_parser("dupes", help="find identical files")
    sp.add_argument("paths", nargs="*", help="where to look (default: your home folder)")
    sp.add_argument("--min", default="1M", type=parse_size,
                    help="ignore files under this size (default 1M)")
    sp.add_argument("-n", type=int, default=12, help="groups to print")
    sp.add_argument("--cached", action="store_true", help="reuse the last dupe scan")

    sp = sub.add_parser("clean", help="delete reclaimable folders (dry run by default)")
    sp.add_argument("--apply", action="store_true", help="actually delete")
    sp.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    sp.add_argument("--only", help="categories, comma separated (node_modules,build,…)")
    sp.add_argument("--tier", help="safe / rebuild (review items are never deleted)")
    sp.add_argument("--older", type=int, default=0, help="only if untouched for N days")
    sp.add_argument("--min", default="0", type=parse_size,
                    help="only items above this size")
    sp.add_argument("--all", action="store_true", help="list every match")
    sp.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                    help="skip paths containing this (or matching a glob); "
                         "repeatable. Permanent ones go in ~/.config/diskscope/ignore")

    sp = sub.add_parser("report", help="build + open an HTML dashboard")
    sp.add_argument("--out", default=os.path.join(STATE_DIR, "report.html"))
    sp.add_argument("--no-open", action="store_true")

    sub.add_parser("cats", help="list the categories diskscope knows about")

    args, extra = p.parse_known_args(argv)

    if args.cmd is None:
        # Bare `diskscope`: scan, then show everything.
        args = p.parse_args(["scan"] + (extra or []))
        args.cmd = "scan"
    elif extra:
        # A typo must stop the run, not be dropped: `clean --tiers safe
        # --apply` would otherwise delete every tier.
        p.error("unrecognized arguments: " + " ".join(extra))

    if args.cmd == "scan":
        data = do_scan(args)
        if args.json:
            print(json.dumps(data))
            return 0
        print_header(data)
        print_tree(data)
        print_types(data, 8)
        print_files(data, 8)
        print_junk(data)
        print_advice(data)
        if data["denied"]:
            print(f"  {C['gry']}{data['denied']} folders unreadable — grant Terminal "
                  f"Full Disk Access in System Settings › Privacy for the full picture{C['r']}\n")
        print(f"  {C['gry']}next: {C['r']}diskscope tree{C['gry']} (drill down) · "
              f"{C['r']}diskscope dupes{C['gry']} (duplicates) · "
              f"{C['r']}diskscope clean{C['gry']} (dry run) · "
              f"{C['r']}diskscope report{C['gry']} (visual){C['r']}\n")
        return 0

    if args.cmd == "top":
        return do_top(args)

    if args.cmd == "tree":
        data = load_scan()
        if not data:
            return 1
        if not data.get("tree"):
            print(f"  {C['yel']}this scan predates the folder tree{C['r']} — "
                  f"run {C['b']}diskscope scan{C['r']} again")
            return 1
        print()
        return print_tree_view(data, args.path, args.depth, args.width) or 0

    if args.cmd == "files":
        data = load_scan()
        if not data:
            return 1
        print()
        print_files(data, args.n)
        return 0

    if args.cmd == "types":
        data = load_scan()
        if not data:
            return 1
        print()
        print_types(data, args.n)
        return 0

    if args.cmd == "dupes":
        dupes = None
        if args.cached:
            try:
                with open(DUPE_FILE) as f:
                    dupes = json.load(f)
            except (OSError, ValueError):
                print(f"  {C['yel']}no cached dupe scan{C['r']}")
        if dupes is None:
            roots = args.paths or [HOME]
            spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            state = {"i": 0}

            def prog(phase, done, total):
                if not sys.stderr.isatty():
                    return
                state["i"] += 1
                pct = f" {done * 100 // total}%" if total else ""
                sys.stderr.write(f"\r\033[K  {spin[state['i'] % 10]} {phase} "
                                 f"{done:,}{pct}")
                sys.stderr.flush()

            dupes = find_dupes(roots, parse_size(args.min), prog)
            if sys.stderr.isatty():
                sys.stderr.write("\r\033[K")
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(DUPE_FILE, "w") as f:
                json.dump(dupes, f)
        print()
        print_dupes(dupes, args.n)
        return 0

    if args.cmd == "junk":
        data = load_scan()
        if not data:
            return 1
        print()
        print_junk(data, limit_per_cat=6)
        print_advice(data)
        return 0

    if args.cmd == "clean":
        return do_clean(args)

    if args.cmd == "report":
        return cmd_report(args)

    if args.cmd == "cats":
        print()
        for r in sorted(RULES, key=lambda r: TIER_ORDER[r.tier]):
            tc = TIER_COLOR[r.tier]
            print(f"   {tc}●{C['r']} {C['b']}{r.key:<15}{C['r']} {r.label}")
            print(f"     {C['gry']}{r.tier} · {r.restore or 'n/a'}{C['r']}")
        print()
        return 0

    p.print_help()
    return 0


if __name__ == "__main__":
    try:
        sys.setrecursionlimit(20000)
        rc = main()
        sys.stdout.flush()
        sys.exit(rc)
    except KeyboardInterrupt:
        sys.stderr.write("\r\033[K  interrupted\n")
        sys.exit(130)
    except BrokenPipeError:
        # `diskscope tree | head`: the reader left early, which is not an error.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(141)
