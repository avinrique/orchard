#!/usr/bin/env python3
"""
The diskscope UI, in two flavours from one template:

  write_report(scan, path)  static self-contained page (`diskscope report`)
  shell_html()              same UI with no data baked in — the .app fills it
                            over the pywebview bridge and can actually delete
"""

from __future__ import annotations

import json
import os
import time

HOME = os.path.expanduser("~")


def _tilde(p: str) -> str:
    return "~" + p[len(HOME):] if p.startswith(HOME) else p


def load_dupes():
    import diskscope as ds
    try:
        with open(ds.DUPE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def build_data(scan: dict, dupes=None) -> dict:
    """Flatten a raw scan into exactly what the page renders."""
    import diskscope as ds

    items = [ds.Item.from_json(a) for a in scan["items"]]
    groups = ds.group_items(items)
    reclaim = sum(g["size"] for g in groups)
    # Same figure `diskscope junk` prints: what `clean` would really take.
    auto = sum(i.size for i in ds.select(scan, ignores=ds.load_ignores()))

    # Same collapse the terminal view uses, so the two always agree.
    dirs, seen, drilled = [], [], {}
    for path, size, files in sorted(scan["dirs"], key=lambda d: (-d[1], d[0].count("/"))):
        parent = next(((pp, ps) for pp, ps in seen if path.startswith(pp + "/")), None)
        if parent:
            ratio = size / parent[1] if parent[1] else 0
            if not (0.55 <= ratio < 0.92) or drilled.get(parent[0], 0) >= 1:
                continue
            drilled[parent[0]] = 1
            drilled[path] = 1
        seen.append((path, size))
        dirs.append({"path": _tilde(path), "raw": path, "size": size, "files": files})
        if len(dirs) >= 18:
            break

    now = time.time()
    return {
        "ts": scan["ts"],
        "elapsed": scan["elapsed"],
        "files": scan["files"],
        "denied": scan.get("denied", 0),
        "home": HOME,
        "volume": scan["volume"],
        "reclaim": reclaim,
        "auto": auto,
        "dirs": dirs,
        "tree": scan.get("tree", []),
        "big": scan.get("big", []),
        "exts": scan.get("exts", []),
        "dupes": dupes,
        "tiers": {r.key: r.tier for r in ds.RULES},
        "labels": ds.CAT_LABEL,
        "groups": [{
            "cat": g["cat"], "label": ds.CAT_LABEL.get(g["cat"], g["cat"]),
            "size": g["size"], "n": g["n"], "tier": g["tier"],
            "stale": g["stale"], "restore": ds.CAT_RESTORE.get(g["cat"], ""),
            "manual": g["cat"] in ds.NO_AUTO_DELETE,
        } for g in groups],
        "items": [{
            "path": _tilde(i.path), "raw": i.path, "size": i.size,
            "files": i.files, "cat": i.cat,
            "label": ds.CAT_LABEL.get(i.cat, i.cat), "tier": i.tier,
            "age": int((now - (i.ref_mtime or i.mtime)) / 86400)
                   if (i.ref_mtime or i.mtime) else -1,
            "manual": i.cat in ds.NO_AUTO_DELETE,
        } for i in items],
    }


def _page(data_js: str, app: bool) -> str:
    # The data goes in last, so a folder called __APP__ is not taken for the
    # placeholder, and with every "<" escaped: a path containing "</script>"
    # would otherwise end the script block and run as markup.
    return (TEMPLATE
            .replace("__APP__", "true" if app else "false")
            .replace("__DATA__", data_js.replace("<", "\\u003c")))


def shell_html() -> str:
    """The app's window contents — data arrives from Python, not the file."""
    return _page("null", True)


def write_report(scan: dict, out_path: str) -> str:
    doc = _page(json.dumps(build_data(scan, load_dupes())), False)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w") as f:
        f.write(doc)
    return os.path.abspath(out_path)


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>diskscope</title>
<style>
  :root {
    color-scheme: light;
    --plane:#f9f9f7; --surface:#fcfcfb;
    --ink:#0b0b0b; --ink2:#52514e; --muted:#898781;
    --grid:#e1e0d9; --axis:#c3c2b7; --ring:rgba(11,11,11,.10);
    --s1:#2a78d6; --s2:#eb6834;
    --good:#0ca30c; --warn:#fab219; --crit:#d03b3b;
    --wash:rgba(11,11,11,.04);
  }
  @media (prefers-color-scheme: dark) {
    :root:where(:not([data-theme="light"])) {
      color-scheme: dark;
      --plane:#0d0d0d; --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7;
      --grid:#2c2c2a; --axis:#383835; --ring:rgba(255,255,255,.10);
      --s1:#3987e5; --s2:#d95926; --wash:rgba(255,255,255,.05);
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --plane:#0d0d0d; --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7;
    --grid:#2c2c2a; --axis:#383835; --ring:rgba(255,255,255,.10);
    --s1:#3987e5; --s2:#d95926; --wash:rgba(255,255,255,.05);
  }

  * { box-sizing:border-box; }
  /* Author display rules outrank the UA rule for [hidden], and .veil/.modal
     set display — without this the scan overlay never goes away. */
  [hidden] { display:none !important; }
  body { margin:0; background:var(--plane); color:var(--ink);
    font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;
    -webkit-font-smoothing:antialiased; }
  .wrap { max-width:1080px; margin:0 auto; padding:24px 24px 96px; }

  header { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:14px; }
  h1 { font-size:19px; font-weight:640; margin:0; letter-spacing:-.01em; }
  .sub { color:var(--muted); font-size:12.5px; }
  .spacer { margin-left:auto; }
  button.ghost { background:none; border:1px solid var(--ring); color:var(--ink2);
    border-radius:7px; padding:5px 11px; font:inherit; font-size:12px; cursor:pointer; }
  button.ghost:hover { background:var(--wash); }
  button.ghost:disabled { opacity:.45; cursor:default; }

  nav.tabs { display:flex; gap:2px; border-bottom:1px solid var(--grid); margin-bottom:18px;
    overflow-x:auto; }
  nav.tabs button { background:none; border:0; border-bottom:2px solid transparent;
    color:var(--muted); font:inherit; font-size:13px; font-weight:540; cursor:pointer;
    padding:9px 13px; white-space:nowrap; }
  nav.tabs button:hover { color:var(--ink2); }
  nav.tabs button[aria-selected="true"] { color:var(--ink); border-bottom-color:var(--s1); }

  .card { background:var(--surface); border:1px solid var(--ring);
    border-radius:12px; padding:20px 22px; margin-bottom:16px; }
  h2 { font-size:13px; font-weight:600; letter-spacing:.02em; margin:0 0 2px;
    text-transform:uppercase; color:var(--ink2); }
  .cap { color:var(--muted); font-size:12.5px; margin:0 0 18px; }

  .tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr));
    gap:12px; margin-bottom:16px; }
  .tile { background:var(--surface); border:1px solid var(--ring);
    border-radius:12px; padding:16px 18px; }
  .tile .k { font-size:11.5px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  .tile .v { font-size:30px; font-weight:600; letter-spacing:-.02em; margin-top:4px; }
  .tile .n { font-size:12.5px; color:var(--ink2); margin-top:2px; }
  .tile.hero .v { color:var(--s2); }

  .cap-bar { display:flex; gap:2px; height:30px; margin:4px 0 14px; }
  .cap-bar span { border-radius:2px; }
  .cap-bar span:first-child { border-radius:4px 2px 2px 4px; }
  .cap-bar span:last-child { border-radius:2px 4px 4px 2px; }
  .legend { display:flex; gap:18px; flex-wrap:wrap; font-size:12.5px; color:var(--ink2); }
  .legend i { width:9px; height:9px; border-radius:2px; display:inline-block; margin-right:6px; }
  .legend b { font-weight:600; color:var(--ink); font-variant-numeric:tabular-nums; }

  .rows { display:flex; flex-direction:column; gap:7px; }
  .row { display:grid; grid-template-columns:1fr 92px; align-items:center;
    gap:12px; padding:2px 4px; border-radius:6px; }
  .row:hover { background:var(--wash); }
  .row .lab { font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .row .lab em { font-style:normal; color:var(--muted); font-size:12px; margin-left:7px; }
  .track { height:9px; margin-top:5px; background:var(--grid); border-radius:4px; }
  .fill { height:9px; border-radius:4px; background:var(--s1); }
  .row .val { text-align:right; font-variant-numeric:tabular-nums; font-size:13px; font-weight:560; }
  .dot { width:8px; height:8px; border-radius:50%; display:inline-block;
    margin-right:7px; vertical-align:1px; }

  /* breadcrumb, shared by tree + map */
  .crumb { display:flex; align-items:center; gap:5px; flex-wrap:wrap; margin-bottom:14px;
    font-size:12.5px; }
  .crumb button { background:none; border:0; color:var(--s1); font:inherit; font-size:12.5px;
    cursor:pointer; padding:2px 5px; border-radius:5px; }
  .crumb button:hover { background:var(--wash); }
  .crumb span { color:var(--muted); }
  .crumb b { color:var(--ink); padding:2px 5px; }

  /* folder tree */
  .tnode { display:grid; grid-template-columns:1fr 118px 88px 74px; align-items:center;
    gap:10px; padding:3px 6px; border-radius:6px; font-size:13px; }
  .tnode:hover { background:var(--wash); }
  .tnode .nm { display:flex; align-items:center; gap:2px; min-width:0; }
  .tnode .nm span.txt { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tw { border:0; background:none; color:var(--muted); cursor:pointer; font:inherit;
    width:18px; text-align:center; padding:0; border-radius:4px; flex:none; }
  .tw:hover { color:var(--ink); background:var(--wash); }
  .tw.leaf { visibility:hidden; }
  .tnode .drill { border:0; background:none; font:inherit; color:inherit; cursor:pointer;
    padding:0; text-align:left; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tnode .drill:hover { text-decoration:underline; }
  .tnode .sz, .tnode .pc, .tnode .fc { text-align:right; font-variant-numeric:tabular-nums; }
  .tnode .sz { font-weight:560; }
  .tnode .pc, .tnode .fc { color:var(--muted); font-size:12px; }
  .minitrack { height:6px; background:var(--grid); border-radius:3px; overflow:hidden; }
  .minitrack i { display:block; height:6px; border-radius:3px; background:var(--s1); }

  /* treemap */
  #map { position:relative; width:100%; height:520px; border-radius:8px; overflow:hidden;
    background:var(--grid); }
  .tile-m { position:absolute; overflow:hidden; border-radius:3px; cursor:pointer;
    padding:5px 7px; color:#fff; }
  .tile-m .t1 { font-size:12px; font-weight:600; line-height:1.25;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
    text-shadow:0 1px 2px rgba(0,0,0,.45); }
  .tile-m .t2 { font-size:11px; opacity:.92; font-variant-numeric:tabular-nums;
    text-shadow:0 1px 2px rgba(0,0,0,.45); }
  .tile-m:hover { outline:2px solid var(--ink); outline-offset:-2px; }

  .bar-tools { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:14px; }
  .chip { border:1px solid var(--ring); background:none; color:var(--ink2);
    border-radius:20px; padding:5px 12px; font:inherit; font-size:12.5px; cursor:pointer; }
  .chip[aria-pressed="true"] { background:var(--ink); color:var(--surface); border-color:var(--ink); }
  input[type=search] { flex:1; min-width:160px; background:var(--plane); color:var(--ink);
    border:1px solid var(--ring); border-radius:7px; padding:6px 11px; font:inherit; font-size:13px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th { text-align:left; font-weight:600; font-size:11.5px; text-transform:uppercase;
    letter-spacing:.03em; color:var(--muted); padding:0 8px 8px; cursor:pointer;
    border-bottom:1px solid var(--grid); white-space:nowrap; }
  th.num, td.num { text-align:right; font-variant-numeric:tabular-nums; }
  td { padding:7px 8px; border-bottom:1px solid var(--grid); }
  tr:hover td { background:var(--wash); }
  td.p { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px;
    max-width:390px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .badge { font-size:11px; padding:2px 7px; border-radius:20px;
    border:1px solid var(--ring); color:var(--ink2); white-space:nowrap; }
  .rev { border:0; background:none; color:var(--muted); cursor:pointer;
    font:inherit; font-size:13px; padding:0 4px; border-radius:4px; }
  .rev:hover { background:var(--wash); color:var(--ink); }
  .scroll { overflow-x:auto; }

  /* duplicates */
  .dgroup { border:1px solid var(--ring); border-radius:10px; padding:12px 14px; margin-bottom:10px; }
  .dgroup .dh { display:flex; align-items:baseline; gap:10px; margin-bottom:8px; font-size:13px; }
  .dgroup .dh b { font-size:15px; }
  .dgroup .dh span { color:var(--muted); font-size:12.5px; }
  .dfile { display:flex; align-items:center; gap:9px; padding:3px 0; font-size:12.5px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
  .dfile .keep { color:var(--good); font-family:system-ui,sans-serif; font-size:11px;
    border:1px solid var(--ring); border-radius:20px; padding:1px 7px; }
  .dfile .path { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--ink2); }

  .sticky { position:sticky; bottom:0; margin-top:16px; background:var(--surface);
    border:1px solid var(--ring); border-radius:12px; padding:14px 18px;
    display:flex; align-items:center; gap:14px; flex-wrap:wrap;
    box-shadow:0 6px 24px rgba(0,0,0,.10); }
  .sticky .t { font-size:13px; color:var(--ink2); }
  .sticky .t b { color:var(--ink); font-size:15px; }
  button.go { margin-left:auto; background:var(--ink); color:var(--surface); border:0;
    border-radius:8px; padding:8px 15px; font:inherit; font-weight:560; cursor:pointer; }
  button.go.danger { background:var(--crit); color:#fff; }
  button.go:disabled { opacity:.4; cursor:default; }
  pre.cmd { background:var(--plane); border:1px solid var(--ring); border-radius:8px;
    padding:12px 14px; overflow:auto; font-size:12px; margin:12px 0 0; max-height:220px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
  .note { font-size:12.5px; color:var(--muted); margin:14px 0 0; }
  code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px;
    background:var(--wash); padding:1px 5px; border-radius:4px; }
  .empty { text-align:center; padding:40px 20px; color:var(--muted); font-size:13px; }
  .empty b { display:block; color:var(--ink); font-size:15px; margin-bottom:6px; }

  #tip { position:fixed; pointer-events:none; opacity:0; transition:opacity .1s;
    background:var(--ink); color:var(--plane); font-size:12px; padding:6px 9px;
    border-radius:6px; z-index:9; max-width:340px; }

  .veil { position:fixed; inset:0; background:var(--plane); display:flex;
    align-items:center; justify-content:center; z-index:20; }
  .veil .box { text-align:center; }
  .veil h3 { font-size:16px; font-weight:600; margin:0 0 6px; }
  .veil p { color:var(--muted); font-size:13px; margin:0; font-variant-numeric:tabular-nums; }
  .pulse { width:150px; height:4px; border-radius:3px; background:var(--grid);
    margin:0 auto 20px; overflow:hidden; }
  .pulse i { display:block; width:40%; height:100%; border-radius:3px;
    background:var(--s1); animation:sweep 1.1s ease-in-out infinite; }
  @keyframes sweep { 0%{transform:translateX(-105%)} 100%{transform:translateX(255%)} }

  .modal { position:fixed; inset:0; background:rgba(0,0,0,.45); z-index:30;
    display:flex; align-items:center; justify-content:center; padding:24px; }
  .modal .box { background:var(--surface); border:1px solid var(--ring);
    border-radius:14px; padding:22px 24px; max-width:460px; width:100%;
    box-shadow:0 20px 60px rgba(0,0,0,.35); }
  .modal h3 { margin:0 0 8px; font-size:16px; font-weight:620; }
  .modal p { margin:0 0 6px; font-size:13px; color:var(--ink2); }
  .modal ul { margin:10px 0; padding-left:18px; font-size:12.5px; color:var(--muted);
    max-height:130px; overflow:auto; }
  .modal .btns { display:flex; gap:10px; justify-content:flex-end; margin-top:18px; }
  #toast { position:fixed; bottom:22px; left:50%; transform:translateX(-50%) translateY(20px);
    background:var(--ink); color:var(--plane); padding:10px 16px; border-radius:9px;
    font-size:13px; opacity:0; transition:.2s; z-index:40; pointer-events:none; }
  #toast.on { opacity:1; transform:translateX(-50%) translateY(0); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>diskscope</h1>
    <span class="sub" id="scanline"></span>
    <span class="spacer"></span>
    <button class="ghost" id="rescan" hidden>Rescan</button>
    <button class="ghost" id="theme">Theme</button>
  </header>

  <nav class="tabs" id="tabs">
    <button data-tab="overview" aria-selected="true">Overview</button>
    <button data-tab="tree" aria-selected="false">Folder tree</button>
    <button data-tab="map" aria-selected="false">Map</button>
    <button data-tab="files" aria-selected="false">Files &amp; types</button>
    <button data-tab="dupes" aria-selected="false">Duplicates</button>
    <button data-tab="cleanup" aria-selected="false">Cleanup</button>
  </nav>

  <!-- OVERVIEW -->
  <div data-panel="overview">
    <div class="tiles" id="tiles"></div>
    <section class="card">
      <h2>Capacity</h2>
      <p class="cap" id="capcap"></p>
      <div class="cap-bar" id="capbar"></div>
      <div class="legend" id="caplegend"></div>
    </section>
    <section class="card">
      <h2>Where it went</h2>
      <p class="cap">Biggest folders on disk, largest first.</p>
      <div class="rows" id="tree0"></div>
    </section>
    <section class="card">
      <h2>Reclaimable by kind</h2>
      <p class="cap">Grouped by what the folder is, coloured by how safe it is to delete.</p>
      <div class="legend" style="margin-bottom:16px" id="tierlegend"></div>
      <div class="rows" id="cats"></div>
    </section>
  </div>

  <!-- FOLDER TREE -->
  <div data-panel="tree" hidden>
    <section class="card">
      <h2>Folder tree</h2>
      <p class="cap">Every folder over 1 MB. Click a name to drill in, the arrow to expand in place.</p>
      <div class="crumb" id="crumb"></div>
      <div class="tnode" style="color:var(--muted);font-size:11.5px;text-transform:uppercase;
           letter-spacing:.03em;border-bottom:1px solid var(--grid);padding-bottom:6px">
        <span>Folder</span><span style="text-align:right">Share of parent</span>
        <span style="text-align:right">Size</span><span style="text-align:right">Files</span>
      </div>
      <div id="treebody" style="margin-top:6px"></div>
    </section>
  </div>

  <!-- MAP -->
  <div data-panel="map" hidden>
    <section class="card">
      <h2>Map</h2>
      <p class="cap">Area is disk usage. Click a block to go into it, the breadcrumb to come back.</p>
      <div class="crumb" id="mcrumb"></div>
      <div class="legend" style="margin-bottom:12px" id="maplegend"></div>
      <div id="map"></div>
    </section>
  </div>

  <!-- FILES & TYPES -->
  <div data-panel="files" hidden>
    <section class="card">
      <h2>Biggest files</h2>
      <p class="cap">Individual files a folder view hides. Anything over 4 MB is tracked.</p>
      <div class="scroll"><table>
        <thead><tr><th>File</th><th class="num">Size</th><th class="num">Age</th><th style="width:30px"></th></tr></thead>
        <tbody id="bigfiles"></tbody>
      </table></div>
    </section>
    <section class="card">
      <h2>By file type</h2>
      <p class="cap">Where the bytes are, by extension.</p>
      <div class="rows" id="types"></div>
    </section>
  </div>

  <!-- DUPLICATES -->
  <div data-panel="dupes" hidden>
    <section class="card">
      <h2>Duplicate files</h2>
      <p class="cap">Byte-identical files, matched on size then content. Caches and build folders are skipped.</p>
      <div id="dupebody"></div>
    </section>
  </div>

  <!-- CLEANUP -->
  <div data-panel="cleanup" hidden>
    <section class="card">
      <h2>Every item</h2>
      <p class="cap" id="tablecap"></p>
      <div class="bar-tools">
        <button class="chip" data-tier="safe" aria-pressed="false">Safe</button>
        <button class="chip" data-tier="rebuild" aria-pressed="false">Rebuild</button>
        <button class="chip" data-tier="review" aria-pressed="false">Review</button>
        <button class="chip" data-age="90" aria-pressed="false">Untouched 90d+</button>
        <input type="search" id="q" placeholder="filter by path or kind…">
      </div>
      <div class="scroll"><table>
        <thead><tr>
          <th style="width:26px"><input type="checkbox" id="all"></th>
          <th data-sort="path">Path</th>
          <th data-sort="label">Kind</th>
          <th data-sort="size" class="num">Size</th>
          <th data-sort="age" class="num">Idle</th>
          <th data-sort="tier">Safety</th>
          <th style="width:30px"></th>
        </tr></thead>
        <tbody id="tb"></tbody>
      </table></div>
      <p class="note" id="tnote"></p>
    </section>
  </div>

  <div class="sticky" id="stickybar" hidden>
    <span class="t"><b id="seln">0</b> selected · <b id="selsz">0 B</b></span>
    <button class="go" id="act" disabled>Copy delete commands</button>
  </div>
  <pre class="cmd" id="cmd" hidden></pre>
  <p class="note" id="foot"></p>
</div>

<div id="tip"></div>
<div id="toast"></div>
<div class="veil" id="veil" hidden>
  <div class="box">
    <div class="pulse"><i></i></div>
    <h3 id="veilh">Scanning your disk</h3>
    <p id="veilp">starting…</p>
  </div>
</div>
<script>
const APP = __APP__;
let D = __DATA__;

const TIER = {
  safe:    {label:"Safe to delete",      icon:"✓", color:"var(--good)", note:"regenerates on its own"},
  rebuild: {label:"Needs a rebuild",     icon:"↻", color:"var(--warn)", note:"one command restores it"},
  review:  {label:"Look before deleting",icon:"!", color:"var(--crit)", note:"may be real data"},
};
// Sequential blue, darkest = biggest. White labels stay legible on all six.
const RAMP = ["#0d366b","#104281","#184f95","#1c5cab","#256abf","#2a78d6"];

const fmt = n => {
  n = Math.abs(n||0); const u=["B","KB","MB","GB","TB"]; let i=0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return (i===0 ? Math.round(n) : n < 10 ? n.toFixed(1) : Math.round(n)) + " " + u[i];
};
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// Single quotes: inside double quotes the shell still expands $x, $(…) and `…`.
const shq = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
const $ = id => document.getElementById(id);
const base = p => p.replace(/\/+$/,"").split("/").pop() || p;
const tilde = p => (D && D.home && p.startsWith(D.home)) ? "~" + p.slice(D.home.length) : p;
const days = ts => Math.round((Date.now()/1000 - ts) / 86400);

/* ---- tooltip & toast ---- */
const tip = $("tip");
function hover(el, text) {
  el.addEventListener("mousemove", e => {
    tip.innerHTML = text; tip.style.opacity = 1;
    const r = tip.getBoundingClientRect();
    tip.style.left = Math.min(e.clientX + 14, innerWidth - r.width - 10) + "px";
    tip.style.top  = Math.min(e.clientY + 16, innerHeight - r.height - 10) + "px";
  });
  el.addEventListener("mouseleave", () => tip.style.opacity = 0);
}
function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.classList.add("on");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 2800);
}

/* ---- view state ---- */
let tab = "overview";
let sortKey = "size", sortDir = -1, tiers = new Set(), minAge = 0, q = "";
let sel = new Set();       // folders ticked on the Cleanup tab
let selF = new Set();      // duplicate files ticked on the Duplicates tab
let IDX = null, ROOTS = [];
let treeAt = null, open = new Set(), mapAt = null;

/* ---- the folder index -------------------------------------------------- */
function index() {
  IDX = new Map(); ROOTS = [];
  for (const [path, size, files, cat] of (D.tree || []))
    IDX.set(path, {path, size, files, cat, kids: []});
  for (const n of IDX.values()) {
    const p = IDX.get(n.path.slice(0, n.path.lastIndexOf("/")));
    (p ? p.kids : ROOTS).push(n);
  }
  for (const n of IDX.values()) n.kids.sort((a,b) => b.size - a.size);
  ROOTS.sort((a,b) => b.size - a.size);
}
const kidsOf = p => p ? (IDX.get(p)?.kids || []) : ROOTS;
const sizeOf = p => p ? (IDX.get(p)?.size || 1) : ROOTS.reduce((s,n) => s+n.size, 0) || 1;

function crumbHTML(at, fn) {
  const parts = [`<button data-p="">All disks</button>`];
  if (at) {
    let chain = [], cur = at;
    while (cur && IDX.has(cur)) { chain.unshift(cur); cur = cur.slice(0, cur.lastIndexOf("/")); }
    chain.forEach((p, i) => {
      parts.push(`<span>›</span>`);
      parts.push(i === chain.length - 1
        ? `<b>${esc(base(p))}</b>`
        : `<button data-p="${esc(p)}">${esc(base(p))}</button>`);
    });
  }
  return parts.join("");
}
function wireCrumb(el, set) {
  el.querySelectorAll("button").forEach(b =>
    b.onclick = () => { set(b.dataset.p || null); });
}

/* ---- folder tree ------------------------------------------------------- */
function renderTree() {
  const body = $("treebody");
  if (!IDX || !IDX.size) {
    body.innerHTML = `<div class="empty"><b>No folder tree in this scan</b>
      Run <code>diskscope scan</code> again to collect it.</div>`;
    $("crumb").innerHTML = ""; return;
  }
  $("crumb").innerHTML = crumbHTML(treeAt);
  wireCrumb($("crumb"), p => { treeAt = p; open = new Set(); renderTree(); });

  const out = [];
  const emit = (n, lvl, parentSize) => {
    const pct = parentSize ? n.size / parentSize * 100 : 100;
    const isOpen = open.has(n.path);
    const t = n.cat ? TIER[D.tiers[n.cat]] : null;
    out.push(`<div class="tnode">
      <span class="nm" style="padding-left:${lvl*16}px">
        <button class="tw ${n.kids.length ? "" : "leaf"}" data-tog="${esc(n.path)}">${isOpen ? "▾" : "▸"}</button>
        ${t ? `<span class="dot" style="background:${t.color}" title="${t.label}"></span>` : ""}
        <button class="drill" data-in="${esc(n.path)}">${esc(base(n.path))}</button>
        ${n.cat ? `<span class="txt" style="color:var(--muted);font-size:12px">&nbsp;${esc(D.labels[n.cat] || n.cat)}</span>` : ""}
      </span>
      <span class="minitrack"><i style="width:${Math.max(pct,1)}%"></i></span>
      <span class="sz">${fmt(n.size)}</span>
      <span class="fc">${n.files.toLocaleString()}</span>
    </div>`);
    if (isOpen) for (const k of n.kids.slice(0, 40)) emit(k, lvl + 1, n.size);
  };
  const top = kidsOf(treeAt), tot = sizeOf(treeAt);
  if (!top.length) {
    out.push(`<div class="empty">Nothing over 1 MB inside this folder.</div>`);
  } else {
    for (const n of top) emit(n, 0, treeAt ? tot : top[0].size);
  }
  body.innerHTML = out.join("");
  body.querySelectorAll("[data-tog]").forEach(b => b.onclick = () => {
    const p = b.dataset.tog;
    open.has(p) ? open.delete(p) : open.add(p);
    renderTree();
  });
  body.querySelectorAll("[data-in]").forEach(b => b.onclick = () => {
    const p = b.dataset.in;
    if (!kidsOf(p).length) { if (APP) pywebview.api.reveal(p); return; }
    treeAt = p; open = new Set(); renderTree();
  });
}

/* ---- treemap ----------------------------------------------------------- */
function worst(row, sum, side) {
  const thick = sum / side; let w = 1;
  for (const it of row) { const len = it.v / sum * side; w = Math.max(w, thick/len, len/thick); }
  return w;
}
function squarify(vals, x, y, w, h) {
  const out = []; let i = 0;
  while (i < vals.length && w > 0.5 && h > 0.5) {
    const vertical = w >= h, side = vertical ? h : w;
    let row = [vals[i]], sum = vals[i].v, best = worst(row, sum, side), j = i + 1;
    while (j < vals.length) {
      const s2 = sum + vals[j].v, r2 = worst(row.concat([vals[j]]), s2, side);
      if (r2 > best) break;
      row.push(vals[j]); sum = s2; best = r2; j++;
    }
    const thick = sum / side; let off = 0;
    for (const it of row) {
      const len = it.v / sum * side;
      out.push(vertical ? {ref: it.ref, x, y: y+off, w: thick, h: len}
                        : {ref: it.ref, x: x+off, y, w: len, h: thick});
      off += len;
    }
    if (vertical) { x += thick; w -= thick; } else { y += thick; h -= thick; }
    i = j;
  }
  return out;
}
function renderMap() {
  const box = $("map");
  if (!IDX || !IDX.size) {
    box.innerHTML = `<div class="empty"><b>No folder tree in this scan</b>
      Run <code>diskscope scan</code> again.</div>`;
    return;
  }
  $("mcrumb").innerHTML = crumbHTML(mapAt);
  wireCrumb($("mcrumb"), p => { mapAt = p; renderMap(); });
  $("maplegend").innerHTML =
    `<span><i style="background:${RAMP[0]}"></i>darker = bigger</span>` +
    Object.entries(TIER).map(([k,t]) =>
      `<span><i style="background:${t.color}"></i>${t.icon} ${t.label}</span>`).join("");

  const kids = kidsOf(mapAt).filter(n => n.size > 0).slice(0, 120);
  if (!kids.length) { box.innerHTML = `<div class="empty">Nothing over 1 MB in here.</div>`; return; }
  const W = box.clientWidth || 900, H = box.clientHeight || 520;
  const total = kids.reduce((s,n) => s + n.size, 0) || 1;
  const scale = (W * H) / total;
  const laid = squarify(kids.map(n => ({v: n.size * scale, ref: n})), 0, 0, W, H);
  // Shade by rank, not by absolute size: on a real disk one folder dwarfs the
  // rest, and any size-proportional scale collapses everything onto one step.
  const rank = new Map(kids.map((n, i) => [n.path, i]));

  box.innerHTML = laid.map(({ref, x, y, w, h}) => {
    // sqrt spreads the shading across the handful of big tiles you can
    // actually see, instead of giving the top ten all the same step.
    const step = Math.min(RAMP.length - 1,
      Math.floor(Math.sqrt(rank.get(ref.path) / kids.length) * RAMP.length));
    const t = ref.cat ? TIER[D.tiers[ref.cat]] : null;
    const label = w > 62 && h > 26;
    return `<div class="tile-m" data-p="${esc(ref.path)}"
        style="left:${x+1}px;top:${y+1}px;width:${Math.max(w-2,0)}px;height:${Math.max(h-2,0)}px;
               background:${RAMP[step]}${t ? `;border-top:5px solid ${t.color}` : ""}">
      ${label ? `<div class="t1">${esc(base(ref.path))}</div><div class="t2">${fmt(ref.size)}</div>` : ""}
    </div>`;
  }).join("");
  box.querySelectorAll(".tile-m").forEach(el => {
    const n = IDX.get(el.dataset.p);
    hover(el, `<b>${esc(tilde(n.path))}</b><br>${fmt(n.size)} · ${n.files.toLocaleString()} files`
      + (n.cat ? `<br>${TIER[D.tiers[n.cat]].icon} ${esc(D.labels[n.cat] || n.cat)}` : "")
      + (n.kids.length ? "<br><i>click to open</i>" : ""));
    el.onclick = () => {
      if (n.kids.length) { mapAt = n.path; renderMap(); }
      else if (APP) pywebview.api.reveal(n.path);
    };
  });
}

/* ---- files & types ----------------------------------------------------- */
function renderFiles() {
  const big = D.big || [];
  $("bigfiles").innerHTML = big.length ? big.slice(0, 200).map(([p, sz, mt]) =>
    `<tr><td class="p" title="${esc(tilde(p))}">${esc(tilde(p))}</td>
      <td class="num">${fmt(sz)}</td><td class="num">${days(mt)}d</td>
      <td>${APP ? `<button class="rev" data-r="${esc(p)}" title="Reveal in Finder">⤴</button>` : ""}</td></tr>`
  ).join("") : `<tr><td colspan="4" class="empty">No files over 4 MB found.</td></tr>`;
  $("bigfiles").querySelectorAll(".rev").forEach(b =>
    b.onclick = () => pywebview.api.reveal(b.dataset.r));

  const exts = D.exts || [], host = $("types");
  host.innerHTML = "";
  const top = exts.length ? exts[0][1] : 1;
  exts.slice(0, 24).forEach(([ext, size, count]) => host.appendChild(rankRow(
    esc(ext ? "." + ext : "(no extension)"), count.toLocaleString() + " files",
    size, top, "var(--s1)",
    `<b>${esc(ext ? "." + ext : "no extension")}</b><br>${fmt(size)} · ${count.toLocaleString()} files`)));
}

/* ---- duplicates -------------------------------------------------------- */
function renderDupes() {
  const box = $("dupebody"), d = D.dupes;
  if (!d) {
    box.innerHTML = APP
      ? `<div class="empty"><b>No duplicate scan yet</b>
           Reads file contents, so it takes a minute or two.<br><br>
           <button class="go" id="rundupe" style="margin:0">Find duplicates</button></div>`
      : `<div class="empty"><b>No duplicate scan yet</b>
           Run <code>diskscope dupes</code>, then <code>diskscope report</code> again.</div>`;
    const b = $("rundupe");
    if (b) b.onclick = runDupes;
    return;
  }
  if (!d.groups.length) {
    box.innerHTML = `<div class="empty"><b>No duplicates</b>
      Nothing identical over ${fmt(d.min_size)} in ${d.indexed.toLocaleString()} files.</div>`;
    return;
  }
  box.innerHTML =
    `<p class="cap"><b style="color:var(--ink);font-size:15px">${fmt(d.waste)}</b> wasted across
      ${d.groups.length} groups · ${d.indexed.toLocaleString()} files indexed in
      ${Math.round(d.elapsed)}s${APP ? ` · <button class="ghost" id="redupe">Rescan</button>` : ""}</p>` +
    d.groups.slice(0, 120).map((g, gi) => `<div class="dgroup">
      <div class="dh"><b>${fmt(g.waste)}</b> wasted
        <span>${g.n} copies × ${fmt(g.size)}</span></div>
      ${g.paths.map((p, i) => `<div class="dfile">
        ${i === 0 ? `<span class="keep">keep</span>`
          : `<input type="checkbox" data-f="${esc(p)}" data-s="${g.size}" ${selF.has(p) ? "checked" : ""}>`}
        <span class="path" title="${esc(tilde(p))}">${esc(tilde(p))}</span>
        ${APP ? `<button class="rev" data-r="${esc(p)}" title="Reveal in Finder">⤴</button>` : ""}
      </div>`).join("")}
    </div>`).join("");
  box.querySelectorAll("input[data-f]").forEach(cb => cb.onchange = () => {
    cb.checked ? selF.add(cb.dataset.f) : selF.delete(cb.dataset.f);
    tally();
  });
  box.querySelectorAll(".rev").forEach(b => b.onclick = () => pywebview.api.reveal(b.dataset.r));
  const r = $("redupe");
  if (r) r.onclick = runDupes;
}
async function runDupes() {
  veil("Looking for duplicates", "indexing files…");
  const poll = setInterval(async () => {
    try {
      const p = await pywebview.api.dupe_progress();
      if (p) $("veilp").textContent = p.phase + " · " + p.done.toLocaleString()
        + (p.total ? " of " + p.total.toLocaleString() : "");
    } catch (e) {}
  }, 300);
  try { D.dupes = await pywebview.api.dupes_scan(); selF = new Set(); renderDupes(); tally(); }
  finally { clearInterval(poll); hideVeil(); }
}

/* ---- overview ---------------------------------------------------------- */
function rankRow(label, meta, size, max, color, tipText) {
  const d = document.createElement("div");
  d.className = "row";
  d.innerHTML =
    `<div><div class="lab">${label}${meta ? `<em>${meta}</em>` : ""}</div>
       <div class="track"><div class="fill" style="width:${Math.max(size/max*100,0.6)}%;background:${color}"></div></div></div>
     <div class="val">${fmt(size)}</div>`;
  hover(d, tipText);
  return d;
}
function renderOverview() {
  const v = D.volume;
  $("tiles").innerHTML = [
    ["Free now", fmt(v.free), Math.round(v.free/v.total*100) + "% of " + fmt(v.total), ""],
    ["Reclaimable", fmt(D.reclaim), fmt(D.auto) + " of it without thinking", "hero"],
    ["In use", fmt(v.used), D.dirs.length ? "top folder " + esc(D.dirs[0].path) : "", ""],
  ].map(([k,val,n,cls]) =>
    `<div class="tile ${cls}"><div class="k">${k}</div><div class="v">${val}</div><div class="n">${n}</div></div>`
  ).join("");

  const other = Math.max(0, v.used - D.reclaim);
  const segs = [["In use", other, "var(--s1)"], ["Reclaimable", D.reclaim, "var(--s2)"],
                ["Free", v.free, "var(--grid)"]];
  $("capcap").textContent =
    "Roughly " + fmt(D.reclaim) + " of what is in use is cache, build output or dependencies.";
  $("capbar").innerHTML = segs.map(([l,s,c]) =>
    `<span style="flex:${Math.max(s,1)};background:${c}" data-l="${l}" data-s="${fmt(s)}"></span>`).join("");
  $("caplegend").innerHTML = segs.map(([l,s,c]) =>
    `<span><i style="background:${c}"></i>${l} <b>${fmt(s)}</b></span>`).join("");
  document.querySelectorAll("#capbar span").forEach(el =>
    hover(el, `<b>${el.dataset.l}</b> · ${el.dataset.s}`));

  const tmax = D.dirs.length ? D.dirs[0].size : 1, host = $("tree0");
  host.innerHTML = "";
  D.dirs.forEach(f => host.appendChild(rankRow(esc(f.path),
    f.files.toLocaleString() + " files", f.size, tmax, "var(--s1)",
    `<b>${esc(f.path)}</b><br>${fmt(f.size)} · ${f.files.toLocaleString()} files`)));

  $("tierlegend").innerHTML = Object.entries(TIER).map(([k,t]) =>
    `<span><i style="background:${t.color}"></i>${t.icon} ${t.label} <b style="font-weight:400;color:var(--muted)">${t.note}</b></span>`).join("");

  const cmax = D.groups.length ? D.groups[0].size : 1, cats = $("cats");
  cats.innerHTML = "";
  D.groups.forEach(g => {
    const t = TIER[g.tier];
    const meta = [g.n + (g.n===1 ? " folder" : " folders"),
                  g.stale ? g.stale + " idle 90d+" : "",
                  g.manual ? "delete by hand" : ""].filter(Boolean).join(" · ");
    cats.appendChild(rankRow(
      `<span class="dot" style="background:${t.color}"></span>${esc(g.label)}`,
      meta, g.size, cmax, t.color,
      `<b>${esc(g.label)}</b><br>${fmt(g.size)} across ${g.n}<br>${t.icon} ${t.label}` +
      (g.restore ? `<br>restore: ${esc(g.restore)}` : "")));
  });
}

/* ---- cleanup table ----------------------------------------------------- */
function visible() {
  return D.items.filter(i =>
    (!tiers.size || tiers.has(i.tier)) && i.age >= minAge &&
    (!q || (i.path + " " + i.label).toLowerCase().includes(q)));
}
function renderCleanup() {
  $("tablecap").textContent = APP
    ? "Tick what you want gone, then delete it — rows marked — are left for you to handle by hand."
    : "Tick what you want gone — the delete commands are generated below.";
  const rows = visible().sort((a,b) => {
    const x = a[sortKey], y = b[sortKey];
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * sortDir;
  });
  $("tb").innerHTML = rows.map(i => {
    const t = TIER[i.tier];
    return `<tr><td>${i.manual
        ? '<span title="delete this one by hand" style="color:var(--muted)">—</span>'
        : `<input type="checkbox" data-p="${esc(i.raw)}" ${sel.has(i.raw)?"checked":""}>`}</td>
      <td class="p" title="${esc(i.path)}">${esc(i.path)}</td>
      <td>${esc(i.label)}</td>
      <td class="num">${fmt(i.size)}</td>
      <td class="num">${i.age < 0 ? "—" : i.age + "d"}</td>
      <td><span class="badge"><span class="dot" style="background:${t.color}"></span>${t.icon} ${t.label}</span></td>
      <td>${APP ? `<button class="rev" data-r="${esc(i.raw)}" title="Reveal in Finder">⤴</button>` : ""}</td></tr>`;
  }).join("");
  $("tnote").textContent =
    rows.length + " of " + D.items.length + " items shown · " +
    fmt(rows.reduce((s,i) => s + i.size, 0)) +
    " · rows marked — are left for you to remove by hand" +
    (D.denied ? " · " + D.denied + " folders were unreadable (grant Full Disk Access for the full picture)" : "");
  $("tb").querySelectorAll("input[type=checkbox]").forEach(cb =>
    cb.onchange = () => { cb.checked ? sel.add(cb.dataset.p) : sel.delete(cb.dataset.p); tally(); });
  $("tb").querySelectorAll(".rev").forEach(b => b.onclick = () => pywebview.api.reveal(b.dataset.r));
}

/* ---- selection & actions ----------------------------------------------- */
function activeSel() {
  if (tab === "dupes") {
    const sizes = new Map();
    (D.dupes?.groups || []).forEach(g => g.paths.forEach(p => sizes.set(p, g.size)));
    return {kind: "file",
            items: [...selF].filter(p => sizes.has(p)).map(p => ({raw: p, size: sizes.get(p)}))};
  }
  return {kind: "dir", items: D.items.filter(i => sel.has(i.raw))};
}
function tally() {
  const bar = $("stickybar");
  bar.hidden = !(tab === "cleanup" || tab === "dupes");
  const {kind, items} = activeSel(), total = items.reduce((s,i) => s + i.size, 0);
  $("seln").textContent = items.length;
  $("selsz").textContent = fmt(total);
  const act = $("act");
  act.disabled = !items.length;
  act.textContent = APP ? (items.length ? "Delete " + fmt(total) : "Delete") : "Copy delete commands";
  act.className = "go" + (APP && items.length ? " danger" : "");
  if (APP) return;
  const box = $("cmd");
  if (!items.length || bar.hidden) { box.hidden = true; return; }
  const restores = [...new Set(items.map(i =>
    D.groups.find(g => g.cat === i.cat)?.restore).filter(Boolean))];
  box.hidden = false;
  const rm = kind === "file" ? "rm -f " : "rm -rf ";
  box.textContent = "# frees ~" + fmt(total) +
    (restores.length ? " · restore with: " + restores.join("; ") : "") + "\n" +
    items.map(i => rm + shq(i.raw)).join("\n");
}
$("act").onclick = async () => {
  const {kind, items} = activeSel();
  if (!items.length) return;
  if (!APP) {
    try { await navigator.clipboard.writeText($("cmd").textContent); toast("Copied"); }
    catch { toast("Select the text below and copy it"); }
    return;
  }
  confirmDelete(kind, items);
};
function confirmDelete(kind, items) {
  const total = items.reduce((s,i) => s + i.size, 0);
  const noun = kind === "file" ? "file" : "folder";
  const restores = kind === "dir"
    ? [...new Set(items.map(i => D.groups.find(g => g.cat === i.cat)?.restore).filter(Boolean))] : [];
  const m = document.createElement("div");
  m.className = "modal";
  m.innerHTML = `<div class="box">
      <h3>Delete ${items.length} ${noun}${items.length>1?"s":""}?</h3>
      <p>This frees about <b>${fmt(total)}</b>. It is permanent — nothing goes to the Trash.</p>
      ${restores.length ? `<p>To get it back: ${esc(restores.join("; "))}</p>` : ""}
      ${kind === "file" ? `<p>One copy of each is kept.</p>` : ""}
      <ul>${items.slice(0,12).map(i => `<li>${esc(tilde(i.raw))} — ${fmt(i.size)}</li>`).join("")}
        ${items.length>12 ? `<li>+ ${items.length-12} more</li>` : ""}</ul>
      <div class="btns">
        <button class="ghost" data-x>Cancel</button>
        <button class="go danger" data-ok>Delete ${fmt(total)}</button>
      </div></div>`;
  document.body.appendChild(m);
  m.querySelector("[data-x]").onclick = () => m.remove();
  m.onclick = e => { if (e.target === m) m.remove(); };
  m.querySelector("[data-ok]").onclick = async () => {
    m.remove();
    veil("Deleting", items.length + " " + noun + "s");
    const paths = items.map(i => i.raw);
    const r = kind === "file"
      ? await pywebview.api.remove_files(paths)
      : await pywebview.api.remove(paths);
    if (kind === "file") { D.dupes = r.dupes; selF = new Set(); }
    else { D = r.data; sel = new Set(); }
    index(); render(); hideVeil();
    toast("Freed " + fmt(r.freed) + (r.failed ? " · " + r.failed + " could not be removed" : ""));
  };
}

/* ---- tabs & top-level render ------------------------------------------- */
function render() {
  if (!D) return;
  const ago = Date.now()/1000 - D.ts;
  $("scanline").textContent =
    (ago < 90 ? "just now" : ago < 3600 ? Math.round(ago/60)+"m ago"
      : ago < 86400 ? Math.round(ago/3600)+"h ago" : Math.round(ago/86400)+"d ago")
    + " · " + D.files.toLocaleString() + " files in " + Math.round(D.elapsed) + "s";
  $("foot").innerHTML = APP
    ? 'Same engine as the <code>diskscope</code> command line. Deletions are permanent — they do not go to the Trash.'
    : 'Generated by <code>diskscope report</code>. To delete from the terminal: <code>diskscope clean --tier safe --apply</code>.';
  if (!IDX) index();
  if (tab === "overview") renderOverview();
  else if (tab === "tree") renderTree();
  else if (tab === "map") renderMap();
  else if (tab === "files") renderFiles();
  else if (tab === "dupes") renderDupes();
  else if (tab === "cleanup") renderCleanup();
  tally();
}
$("tabs").querySelectorAll("button").forEach(b => b.onclick = () => {
  tab = b.dataset.tab;
  $("tabs").querySelectorAll("button").forEach(x =>
    x.setAttribute("aria-selected", x === b));
  document.querySelectorAll("[data-panel]").forEach(p =>
    p.hidden = p.dataset.panel !== tab);
  render();
});
addEventListener("resize", () => { if (tab === "map") renderMap(); });

document.querySelectorAll("th[data-sort]").forEach(th => th.onclick = () => {
  const k = th.dataset.sort;
  sortDir = sortKey === k ? -sortDir : (k === "size" || k === "age" ? -1 : 1);
  sortKey = k; renderCleanup(); tally();
});
document.querySelectorAll(".chip").forEach(c => c.onclick = () => {
  const on = c.getAttribute("aria-pressed") === "true";
  c.setAttribute("aria-pressed", !on);
  if (c.dataset.tier) { on ? tiers.delete(c.dataset.tier) : tiers.add(c.dataset.tier); }
  else { minAge = on ? 0 : +c.dataset.age; }
  renderCleanup(); tally();
});
$("q").oninput = e => { q = e.target.value.toLowerCase().trim(); renderCleanup(); tally(); };
$("all").onchange = e => {
  visible().forEach(i => { if (!i.manual) e.target.checked ? sel.add(i.raw) : sel.delete(i.raw); });
  renderCleanup(); tally();
};
$("theme").onclick = () => {
  const dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const cur = document.documentElement.dataset.theme || (dark ? "dark" : "light");
  document.documentElement.dataset.theme = cur === "dark" ? "light" : "dark";
  if (tab === "map") renderMap();
};

/* ---- app bootstrap ----------------------------------------------------- */
function veil(h, p) { $("veilh").textContent = h; $("veilp").textContent = p || ""; $("veil").hidden = false; }
function hideVeil() { $("veil").hidden = true; }
async function rescan() {
  $("rescan").disabled = true;
  veil("Scanning your disk", "starting…");
  const poll = setInterval(async () => {
    try {
      const p = await pywebview.api.progress();
      if (p) $("veilp").textContent =
        p.dirs.toLocaleString() + " folders · " + p.files.toLocaleString() + " files";
    } catch (e) {}
  }, 200);
  try { D = await pywebview.api.scan(); sel = new Set(); IDX = null; treeAt = mapAt = null; render(); }
  finally { clearInterval(poll); hideVeil(); $("rescan").disabled = false; }
}
if (APP) {
  $("rescan").hidden = false;
  $("rescan").onclick = rescan;
  window.addEventListener("pywebviewready", async () => {
    const cached = await pywebview.api.state();
    if (cached) { D = cached; render(); } else { rescan(); }
  });
} else {
  render();
}
</script>
</body>
</html>
"""
