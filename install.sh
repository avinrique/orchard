#!/bin/sh
# orchard installer — links the tools into ~/.local/bin and builds the
# virtualenvs the Python tools need. Nothing is started, nothing auto-runs.
#
#   ./install.sh                 core: orchard dev diskscope memscope mdv ss speak cctok
#   ./install.sh all             core + voice (tts, stt) + the-term + dev's MCP server
#   ./install.sh mdv voice       just these
#   ./install.sh --uninstall     remove the links orchard created (and the term uv tool)
#
# Env: BIN_DIR (default ~/.local/bin), PYTHON (default python3), FORCE=1 to
# replace existing commands with the same name.
set -e

ROOT="$(cd "$(dirname "$0")" && /bin/pwd -P)"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
PYTHON="${PYTHON:-python3}"

if [ -t 1 ]; then
  B="$(printf '\033[1m')"; G="$(printf '\033[32m')"; Y="$(printf '\033[33m')"
  R="$(printf '\033[31m')"; D="$(printf '\033[90m')"; N="$(printf '\033[0m')"
else
  B=""; G=""; Y=""; R=""; D=""; N=""
fi

ok()   { printf "  ${G}✓${N} %s\n" "$*"; }
warn() { printf "  ${Y}!${N} %s\n" "$*"; }
fail() { printf "  ${R}✗${N} %s\n" "$*"; }

if [ "$(uname -s)" != "Darwin" ]; then
  warn "orchard is built for macOS — some tools will not work on $(uname -s)"
fi

# phys <absolute path> — the same path with its directory resolved through
# symlinks; fails (prints nothing) for a relative path or a missing directory
phys() {
  case "$1" in /*) ;; *) return 1 ;; esac
  pd="$(cd "$(dirname "$1")" 2>/dev/null && /bin/pwd -P)" || return 1
  printf '%s/%s\n' "$pd" "$(basename "$1")"
}

# link <command name> <target inside the repo>
link() {
  name="$1"; target="$2"; dest="$BIN_DIR/$name"
  if [ -L "$dest" ] && [ "$(phys "$(readlink "$dest")")" = "$target" ]; then
    ok "$name ${D}(already linked)${N}"; return 0
  fi
  if [ -L "$dest" ] && [ ! -e "$dest" ]; then
    # dangling link (e.g. to a clone that has moved): not a command, nothing to keep
    rm "$dest" || { fail "$name: cannot remove $dest"; return 1; }
  elif [ -e "$dest" ]; then
    if [ "${FORCE:-0}" != "1" ]; then
      warn "$name: $dest already exists — skipped (FORCE=1 to replace)"
      return 0
    fi
    if [ -e "$dest.orchard-backup" ] || [ -L "$dest.orchard-backup" ]; then
      fail "$name: $dest.orchard-backup is already there — not overwriting it; move it away and re-run"
      return 1
    fi
    mv "$dest" "$dest.orchard-backup" || { fail "$name: cannot move $dest aside"; return 1; }
    warn "$name: moved existing command to $dest.orchard-backup"
  fi
  ln -s "$target" "$dest" || { fail "$name: cannot create $dest"; return 1; }
  ok "$name → ${D}${target#"$ROOT"/}${N}"
}

# venv <tool dir> — private virtualenv from tools/<dir>/requirements.txt
venv() {
  dir="$ROOT/tools/$1"
  pyok='import sys; sys.exit(sys.version_info < (3, 10))'
  # $PYTHON only matters when the venv has to be (re)built: none yet, or one
  # whose interpreter is gone or older than 3.10
  if ! "$dir/.venv/bin/python" -c "$pyok" 2>/dev/null; then
    if ! command -v "$PYTHON" >/dev/null 2>&1; then
      fail "$1: $PYTHON not found"; return 1
    fi
    if ! "$PYTHON" -c "$pyok" 2>/dev/null; then
      fail "$1: needs Python 3.10+, but $PYTHON is $("$PYTHON" -V 2>&1) — set PYTHON=/path/to/newer/python3"
      return 1
    fi
    printf "  ${D}creating venv for %s…${N}\n" "$1"
    "$PYTHON" -m venv --clear "$dir/.venv" || { fail "$1: could not create the venv"; return 1; }
  fi
  "$dir/.venv/bin/python" -m pip install -q --upgrade pip >/dev/null
  if "$dir/.venv/bin/python" -m pip install -q -r "$dir/requirements.txt"; then
    ok "$1 dependencies installed"
  else
    fail "$1: pip install failed"; return 1
  fi
}

install_tool() {
  case "$1" in
    orchard)   link orchard "$ROOT/bin/orchard" ;;
    dev)       link dev "$ROOT/tools/dev/dev.sh"
               command -v zsh >/dev/null || warn "dev needs zsh"
               printf "    ${D}optional config wizard: %s/tools/dev/setup.sh${N}\n" "$ROOT" ;;
    diskscope) link diskscope "$ROOT/tools/diskscope/diskscope.py" &&
               link dsk "$ROOT/tools/diskscope/diskscope.py" ;;   # the short name its README uses
    memscope)  link memscope "$ROOT/tools/memscope/memscope.py" ;;
    speak)     link speak "$ROOT/tools/voice/speak" ;;
    cctok|tokens)
               link cctok "$ROOT/tools/cctok/cctok"
               # Claude Code users get the statusline + SessionEnd hook; an
               # existing statusLine is kept unless FORCE=1
               if [ -d "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" ]; then
                 if [ "${FORCE:-0}" = "1" ]; then force="--force"; else force=""; fi
                 if out="$("$ROOT/tools/cctok/cctok" setup $force 2>&1)"; then
                   printf '%s\n' "$out" | sed 's/^/    /'
                 else
                   printf '%s\n' "$out" | sed 's/^/    /'
                   warn "cctok: couldn't update Claude Code settings — run: cctok setup"
                 fi
               else
                 printf "    ${D}Claude Code not found — after installing it run: cctok setup${N}\n"
               fi ;;
    mdv)       venv mdv && link mdv "$ROOT/bin/mdv" ;;
    ss|ss-agent)
               venv ss-agent && link ss "$ROOT/bin/ss" || return 1
               command -v ollama >/dev/null || warn "ss needs Ollama + a vision model (ollama pull llava:7b)" ;;
    voice|tts|stt)
               venv voice && link tts "$ROOT/bin/tts" && link stt "$ROOT/bin/stt" || return 1
               kdir="${KOKORO_DIR:-$HOME/models/kokoro}"
               if [ ! -f "$kdir/kokoro-v1.0.onnx" ]; then
                 warn "tts needs the Kokoro model files in $kdir:"
                 printf "    ${D}mkdir -p %s && cd %s${N}\n" "$kdir" "$kdir"
                 printf "    ${D}curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx${N}\n"
                 printf "    ${D}curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin${N}\n"
               fi ;;
    term|the-term)
               if command -v uv >/dev/null 2>&1; then
                 if out="$(uv tool install --force "$ROOT/tools/the-term" 2>&1)"; then
                   ok "term (uv tool)"
                 else
                   printf '%s\n' "$out" | tail -5 | sed 's/^/    /'
                   fail "term: uv tool install failed"; return 1
                 fi
               else
                 warn "the-term needs uv (brew install uv) — skipped"
               fi ;;
    mcp)       if command -v npm >/dev/null 2>&1; then
                 if (cd "$ROOT/tools/dev/mcp-server" && npm install --silent); then
                   ok "dev MCP server deps installed"
                 else
                   fail "mcp: npm install failed"; return 1
                 fi
               else
                 warn "MCP server needs Node.js — skipped"
               fi ;;
    *) fail "unknown tool: $1"; return 1 ;;
  esac
}

uninstall() {
  # take cctok's statusline/hook out of Claude Code before its link goes
  if [ -f "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json" ]; then
    if out="$("$ROOT/tools/cctok/cctok" setup --remove 2>&1)"; then
      case "$out" in
        "nothing to remove"*) ;;
        *) ok "removed cctok from Claude Code settings" ;;
      esac
    else
      printf '%s\n' "$out" | tail -3 | sed 's/^/    /'
      warn "cctok: couldn't clean Claude Code settings — run: $ROOT/tools/cctok/cctok setup --remove"
    fi
  fi
  for f in "$BIN_DIR"/*; do
    [ -L "$f" ] || continue
    case "$(phys "$(readlink "$f")")" in
      "$ROOT"/*) rm "$f"; ok "removed $(basename "$f")"
                 if [ -e "$f.orchard-backup" ] || [ -L "$f.orchard-backup" ]; then
                   mv "$f.orchard-backup" "$f"; ok "restored your previous $(basename "$f")"
                 fi ;;
    esac
  done
  if command -v uv >/dev/null 2>&1 && uv tool list 2>/dev/null | grep -q '^the-term '; then
    if uv tool uninstall the-term >/dev/null 2>&1; then
      ok "removed term (uv tool)"
    else
      warn "term: couldn't remove the uv tool — run: uv tool uninstall the-term"
    fi
  fi
}

printf "\n  ${B}orchard${N} ${D}· %s${N}\n\n" "$ROOT"

case "$1" in
  -h|--help) sed -n '2,/^set -e/p' "$0" | sed -e '/^set -e/d' -e 's/^# \{0,1\}//'; exit 0 ;;
  --uninstall) uninstall; echo; exit 0 ;;
esac

mkdir -p "$BIN_DIR"
CORE="orchard dev diskscope memscope mdv ss speak cctok"
case "$1" in
  "")  tools="$CORE" ;;
  all) tools="$CORE voice term mcp" ;;
  *)   tools="$*" ;;
esac

status=0
for t in $tools; do
  install_tool "$t" || status=1
done

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo; warn "$BIN_DIR is not on your PATH — add to ~/.zshrc:"
     printf "    export PATH=\"%s:\$PATH\"\n" "$BIN_DIR" ;;
esac
printf "\n  ${D}run ${N}orchard${D} to see everything that's installed${N}\n\n"
exit $status
