#!/bin/zsh

# ─── dev-env setup ──────────────────────────────────
# Interactive installer for the dev CLI + MCP server

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
DIM='\033[2m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG_DIR="$HOME/.dev-env"
CONFIG_FILE="$CONFIG_DIR/config.json"

echo ""
echo "  ${BOLD}${CYAN}dev-env setup${NC}"
echo "  ${DIM}─────────────────────────────────────${NC}"
echo ""

# ─── Directories ────────────────────────────────────

echo "  ${BOLD}Configure directories${NC}  ${DIM}(press Enter for defaults)${NC}"
echo ""

echo -n "  Projects directory ${DIM}[~/projects]${NC}: "
read -r projects_dir
projects_dir="${projects_dir:-$HOME/projects}"
projects_dir="${projects_dir/#\~/$HOME}"

echo -n "  Tools directory ${DIM}[~/tools]${NC}: "
read -r tools_dir
tools_dir="${tools_dir:-$HOME/tools}"
tools_dir="${tools_dir/#\~/$HOME}"

echo -n "  Cloud keys directory ${DIM}[~/cloud]${NC}: "
read -r cloud_dir
cloud_dir="${cloud_dir:-$HOME/cloud}"
cloud_dir="${cloud_dir/#\~/$HOME}"

# Create directories if they don't exist
for d in "$projects_dir" "$tools_dir" "$cloud_dir"; do
    [ ! -d "$d" ] && mkdir -p "$d" && echo "  ${GREEN}Created${NC} $d"
done

# ─── Detect services ───────────────────────────────

echo ""
echo "  ${BOLD}Detecting installed services...${NC}"

services="["

# Docker
if command -v docker &>/dev/null || [ -d "/Applications/Docker.app" ]; then
    echo "  ${GREEN}✓${NC}  Docker"
    services+='{"name":"docker","type":"desktop","app":"Docker","check":"pgrep -x com.docker.backend","port":""},'
fi

# Ollama — a `process` run via `ollama serve`, same as dev.sh's built-in default
# and config.example.json. NOT `brew`: `brew services start` would register it
# to auto-start at every login, and fails outright for a non-Homebrew install.
if command -v ollama &>/dev/null; then
    echo "  ${GREEN}✓${NC}  Ollama"
    services+='{"name":"ollama","type":"process","port":"11434","check":"pgrep -x ollama","start_cmd":"ollama serve","log":"~/.ollama/logs/server.log"},'
fi

# Check Docker containers
if command -v docker &>/dev/null && docker ps &>/dev/null 2>&1; then
    containers=$(docker ps -a --format '{{.Names}}' 2>/dev/null)
    for cname in mongodb mongo redis postgres n8n mysql mariadb minio; do
        if echo "$containers" | grep -q "^${cname}$"; then
            cport=""
            case "$cname" in
                mongodb|mongo) cport="27017" ;;
                redis) cport="6379" ;;
                postgres) cport="5432" ;;
                n8n) cport="5678" ;;
                mysql|mariadb) cport="3306" ;;
                minio) cport="9000" ;;
            esac
            echo "  ${GREEN}✓${NC}  ${cname} ${DIM}(Docker container)${NC}"
            shell_cmd=""
            case "$cname" in
                mongodb|mongo) shell_cmd="mongosh" ;;
                redis) shell_cmd="redis-cli" ;;
                postgres) shell_cmd="psql" ;;
                mysql|mariadb) shell_cmd="mysql" ;;
            esac
            services+="{\"name\":\"${cname}\",\"type\":\"docker\",\"container\":\"${cname}\",\"port\":\"${cport}\",\"depends\":\"docker\",\"shell\":\"${shell_cmd}\"},"
        fi
    done
fi

# Remove trailing comma and close array
services="${services%,}]"

# ─── Write config ──────────────────────────────────

mkdir -p "$CONFIG_DIR"

# Back up an existing config before regenerating (avoid silently dropping
# services — e.g. container detection needs Docker running, and any
# hand-added services would otherwise be lost).
if [ -f "$CONFIG_FILE" ]; then
    backup_file="$CONFIG_FILE.bak.$(date +%Y%m%d%H%M%S)"
    cp "$CONFIG_FILE" "$backup_file"
    echo ""
    echo "  ${YELLOW}Existing config backed up${NC} → ${backup_file}"
    echo "  ${DIM}Config was regenerated from detected services; reconcile any"
    echo "  hand-added or currently-undetected services from the backup.${NC}"
fi

# Use Python for clean JSON writing
python3 - "$CONFIG_FILE" "$projects_dir" "$tools_dir" "$cloud_dir" "$SCRIPT_DIR/devtools.json" "$services" <<'PYEOF'
import json, sys

config_file = sys.argv[1]
config = {
    "projects_dir": sys.argv[2],
    "tools_dir": sys.argv[3],
    "cloud_dir": sys.argv[4],
    "devtools_path": sys.argv[5],
    "services": json.loads(sys.argv[6])
}

with open(config_file, 'w') as f:
    json.dump(config, f, indent=2)
PYEOF

echo ""
echo "  ${GREEN}Config saved${NC} → ${CONFIG_FILE}"

# ─── Install CLI ───────────────────────────────────

echo ""
echo "  ${BOLD}Installing dev CLI...${NC}"

# Ensure ~/.local/bin exists and is in PATH
mkdir -p "$HOME/.local/bin"

# Create symlink
ln -sf "$SCRIPT_DIR/dev.sh" "$HOME/.local/bin/dev"
chmod +x "$SCRIPT_DIR/dev.sh"
echo "  ${GREEN}Symlinked${NC} → ~/.local/bin/dev"

# Check if ~/.local/bin is in PATH
if ! echo "$PATH" | grep -q "$HOME/.local/bin"; then
    echo ""
    echo "  ${YELLOW}Add this to your ~/.zshrc:${NC}"
    echo "  ${CYAN}export PATH=\"\$HOME/.local/bin:\$PATH\"${NC}"
fi

# ─── MCP Server ───────────────────────────────────

echo ""
echo "  ${BOLD}Setting up MCP server...${NC}"

if command -v npm &>/dev/null; then
    if (cd "$SCRIPT_DIR/mcp-server" && npm install --silent); then
        echo "  ${GREEN}Dependencies installed${NC}"
    else
        echo "  ${YELLOW}npm install failed — run it manually in mcp-server/${NC}"
    fi
    echo ""
    echo "  ${BOLD}Add to Claude Code / Claude Desktop MCP config:${NC}"
    echo ""
    echo "  ${CYAN}{${NC}"
    echo "    ${CYAN}\"mcpServers\": {${NC}"
    echo "      ${CYAN}\"dev-env\": {${NC}"
    echo "        ${CYAN}\"command\": \"node\",${NC}"
    echo "        ${CYAN}\"args\": [\"${SCRIPT_DIR}/mcp-server/index.js\"]${NC}"
    echo "      ${CYAN}}${NC}"
    echo "    ${CYAN}}${NC}"
    echo "  ${CYAN}}${NC}"
else
    echo "  ${YELLOW}npm not found — install Node.js to use the MCP server${NC}"
fi

# ─── Done ──────────────────────────────────────────

echo ""
echo "  ${DIM}─────────────────────────────────────${NC}"
echo "  ${GREEN}${BOLD}Setup complete!${NC}"
echo ""
echo "  ${DIM}Try:${NC}"
echo "    ${GREEN}dev${NC}            Interactive menu"
echo "    ${GREEN}dev status${NC}     Service status"
echo "    ${GREEN}dev help${NC}       All commands"
echo ""
