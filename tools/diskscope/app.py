#!/usr/bin/env python3
"""
DiskScope.app — the diskscope scanner in a native macOS window.

Same engine as the CLI; the window is a WKWebView running the report UI with a
Python bridge, so deleting happens here rather than by copying rm -rf lines.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time

# When frozen, PyInstaller puts our modules beside the executable's bundle root.
sys.path.insert(0, getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))))

import diskscope as ds          # noqa: E402
import html_report as hr        # noqa: E402
import webview                  # noqa: E402

HOME = os.path.expanduser("~")


class Api:
    """Everything the page is allowed to ask Python to do."""

    def __init__(self):
        self.data = None        # last built view model
        self.raw = None         # last raw scan
        self.dupes = None       # last duplicate hunt
        self._dupe_progress = None
        self._lock = threading.Lock()

    # ---- reading -------------------------------------------------------
    def state(self):
        """Cached scan from a previous run (CLI or app), if there is one."""
        if self.data:
            return self.data
        raw = ds.load_scan(quiet=True)
        if not raw:
            return None
        self.raw = raw
        self.dupes = hr.load_dupes()
        self.data = hr.build_data(raw, self.dupes)
        return self.data

    def progress(self):
        c = ds.CURRENT
        if not c:
            return None
        return {"dirs": c.dirs_seen, "files": c.files_seen}

    def scan(self):
        with self._lock:
            raw = ds.scan(ds.DEFAULT_ROOTS, ds.parse_size("50M"))
            ds.save_scan(raw)
            self.raw = raw
            self.data = hr.build_data(raw, self.dupes)
        return self.data

    # ---- duplicates ----------------------------------------------------
    def dupe_progress(self):
        return self._dupe_progress

    def dupes_scan(self):
        def prog(phase, done, total):
            self._dupe_progress = {"phase": phase, "done": done, "total": total}
        with self._lock:
            self._dupe_progress = {"phase": "indexing", "done": 0, "total": 0}
            try:
                self.dupes = ds.find_dupes([HOME], ds.parse_size("1M"), prog)
                os.makedirs(ds.STATE_DIR, exist_ok=True)
                with open(ds.DUPE_FILE, "w") as f:
                    json.dump(self.dupes, f)
                if self.data:
                    self.data["dupes"] = self.dupes
            finally:
                self._dupe_progress = None
        return self.dupes

    def remove_files(self, paths):
        """Delete duplicate copies — never the one marked keep."""
        removable = {}
        keeper = {}
        for g in (self.dupes or {}).get("groups", []):
            for p in g["paths"][1:]:          # index 0 is the copy we keep
                removable[p] = g["size"]
                keeper[p] = g["paths"][0]
        ts = (self.dupes or {}).get("ts", 0)

        def unchanged(p, size):
            # The hunt may be days old: only a file that is still the size it
            # was, and untouched since, is still known to be a duplicate.
            try:
                st = os.lstat(p)
            except OSError:
                return False
            return st.st_size == size and st.st_mtime <= ts

        freed = failed = 0
        for p in paths:
            if p not in removable or not p.startswith(HOME + "/") or not os.path.isfile(p):
                failed += 1
                continue
            if not (unchanged(p, removable[p]) and unchanged(keeper[p], removable[p])):
                failed += 1                   # never delete what may be the last copy
                continue
            try:
                os.unlink(p)
                freed += removable[p]
            except Exception:
                failed += 1

        # Drop deleted copies, and groups that are no longer duplicates.
        if self.dupes:
            groups = []
            for g in self.dupes["groups"]:
                alive = [p for p in g["paths"] if os.path.exists(p)]
                if len(alive) > 1:
                    g = dict(g, paths=alive, n=len(alive),
                             waste=g["size"] * (len(alive) - 1))
                    groups.append(g)
            self.dupes["groups"] = groups
            self.dupes["waste"] = sum(g["waste"] for g in groups)
            with open(ds.DUPE_FILE, "w") as f:
                json.dump(self.dupes, f)
            if self.data:
                self.data["dupes"] = self.dupes
        return {"freed": freed, "failed": failed, "dupes": self.dupes}

    # ---- acting --------------------------------------------------------
    def remove(self, paths):
        """Delete folders — but only ones this scan actually offered."""
        allowed = {i["raw"]: i for i in (self.data or {}).get("items", [])
                   if not i["manual"]}
        freed = failed = 0
        gone = set()
        for p in paths:
            item = allowed.get(p)
            # Three independent guards: it was on the list, it is inside the
            # home directory, and it is still a real directory (not a link to
            # one — emptying that would empty whatever it points at).
            if (not item or not p.startswith(HOME + "/")
                    or os.path.islink(p) or not os.path.isdir(p)
                    or (item.get("cat") in ds.NAME_RULE_CATS and ds.git_tracked(p))):
                failed += 1                   # committed files are source, not output
                continue
            try:
                if item["cat"] == "trash":
                    for e in os.scandir(p):      # empty it, keep the folder
                        (shutil.rmtree(e.path, ignore_errors=True)
                         if e.is_dir(follow_symlinks=False) else os.unlink(e.path))
                else:
                    shutil.rmtree(p)
                freed += item["size"]
                gone.add(p)
            except Exception:
                failed += 1

        # Rebuild the view model from what survived, and refresh free space.
        # (`gone` as well as "still exists": an emptied Trash is still a folder.)
        if self.raw:
            self.raw["items"] = [a for a in self.raw["items"]
                                 if a[0] not in gone and os.path.exists(a[0])]
            self.raw["tree"] = [t for t in self.raw.get("tree", []) if os.path.exists(t[0])]
            self.raw["volume"] = ds.volume_info()
            ds.save_scan(self.raw)
            self.data = hr.build_data(self.raw, self.dupes)
        return {"freed": freed, "failed": failed, "data": self.data}

    def reveal(self, path):
        if os.path.exists(path):
            subprocess.run(["open", "-R", path], check=False)
        return True


def geometry():
    """Fit the window to the actual screen and centre it.

    Left to itself the window has landed thousands of points off the left edge
    of a single-display Mac — visible in the Dock, invisible on screen — so the
    position is pinned explicitly rather than left to the toolkit.
    """
    w, h, x, y = 1160, 860, None, None
    try:
        screen = webview.screens[0]
        sw, sh = int(screen.width), int(screen.height)
        w = max(760, min(w, sw - 80))
        h = max(560, min(h, sh - 140))
        x = max(0, (sw - w) // 2)
        y = max(32, (sh - h) // 3)
    except Exception:
        pass
    return w, h, x, y


def main():
    api = Api()
    w, h, x, y = geometry()
    window = webview.create_window(
        "diskscope",
        html=hr.shell_html(),
        js_api=api,
        width=w, height=h,
        min_size=(760, 560),
    )

    def place():
        # Getting this window on screen is fiddlier than it should be:
        # create_window takes no x/y in pywebview 6 (it accepts and ignores
        # them), and window.move() loses a race with Cocoa often enough to
        # land the window at x=-1398. So position the NSWindow itself, on the
        # main thread, and repeat while the window is still settling.
        for delay in (0.1, 0.4, 0.9, 1.8, 3.0):
            time.sleep(delay)
            _centre(window, x, y)

    webview.start(place)


def _centre(window, x, y):
    """Clamp the window into the screen's visible frame (menu bar/Dock aside)."""
    def do():
        try:
            from AppKit import NSApplication, NSScreen
            vf = NSScreen.mainScreen().visibleFrame()
            for win in NSApplication.sharedApplication().windows():
                f = win.frame()
                if f.size.height < 300:      # skip panels and helper windows
                    continue
                nx = vf.origin.x + max(0, (vf.size.width - f.size.width) / 2)
                ny = vf.origin.y + max(0, vf.size.height - f.size.height)
                win.setFrameOrigin_((nx, ny))
            return True
        except Exception:
            return False

    try:
        from PyObjCTools import AppHelper
        AppHelper.callAfter(do)             # Cocoa is main-thread only
        return
    except Exception:
        pass
    if not do() and x is not None:
        try:
            window.move(x, y)
        except Exception:
            pass


if __name__ == "__main__":
    main()
