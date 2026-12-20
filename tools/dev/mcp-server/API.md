# dev-env MCP Server — API Documentation

**Version:** 2.0.0
**Protocol:** [Model Context Protocol (MCP)](https://modelcontextprotocol.io)
**Transport:** stdio
**Runtime:** Node.js (ES modules)

## Setup

Install the server's dependencies once (`./install.sh mcp` from the orchard root does the same):

```bash
cd orchard/tools/dev/mcp-server
npm install
```

The server drives the `dev.sh` it ships next to (`tools/dev/dev.sh`), so `dev` does not need to be on your `PATH`.

### Claude Code / Claude Desktop

Add to your MCP config (`~/.claude.json` or Claude Desktop settings):

```json
{
  "mcpServers": {
    "dev-env": {
      "command": "node",
      "args": ["/path/to/orchard/tools/dev/mcp-server/index.js"]
    }
  }
}
```

### Running Standalone

```bash
cd orchard/tools/dev/mcp-server
npm start
```

The server communicates over stdin/stdout using JSON-RPC 2.0 per the MCP spec.

---

## Tools

### Context

#### `dev_context`

Get full dev environment context in ONE call — compact JSON with services status, active ports (with project names), system resources, and repos with uncommitted work. Call this FIRST. Parameters: none.

---

### Services

#### `dev_status`

Check on/off status of all managed services.

- **Parameters:** none
- **Returns:** text (for structured JSON, use `dev_context`)

```
Dev Services
─────────────────────
docker         ● on
ollama         ● off
mongodb        ● on
n8n            ● off
```

---

#### `dev_service`

Start, stop, or restart a service.

| Parameter | Type | Required | Values |
|-----------|------|----------|--------|
| `action` | enum | yes | `start`, `stop`, `restart` |
| `service` | string | yes | any configured service name, or `all` |

- **Returns:** text (status message)
- **Timeout:** 90s (Docker startup can take up to 60s)
- **Notes:** Starting `mongodb` or `n8n` auto-starts Docker if it's off.

```
// Example
action: "start", service: "mongodb"
→ "Starting Docker... Docker is ready\n  MongoDB started (localhost:27017)"
```

---

#### `dev_logs`

View the last 50 lines of a service's log.

| Parameter | Type | Required | Values |
|-----------|------|----------|--------|
| `service` | string | yes | any configured service name |

- **Returns:** text (log lines)
- **Sources:**
  - docker: `~/Library/Containers/com.docker.docker/Data/log/host/Docker.log`
  - mongodb/n8n: `docker logs --tail 50 <container>`
  - ollama: `~/.ollama/logs/server.log` (any service's `log` path from config; brew services: `/opt/homebrew/var/log/<name>.log`)

---

### Port Management

#### `dev_ports`

Smart port map. Auto-detects which project or service owns each listening port by tracing the process's working directory to a git root.

- **Parameters:** none
- **Returns:** JSON

```json
{
  "active": [
    { "project": "shop-web", "port": 3001, "pid": 8059 },
    { "project": "mongodb", "port": 27017, "pid": 7544 }
  ],
  "registered": {
    "myapp": { "port": 4000, "dir": "/Users/you/projects/myapp", "registered": "2026-04-15" }
  }
}
```

**How project detection works:**
1. Known ports are matched first — the `port` of each configured service (defaults: 11434=ollama, 27017=mongodb, 5678=n8n)
2. For other ports, `lsof` reads the owning PID's working directory
3. Walks up the directory tree to find the nearest `.git` parent (reported as `project`, with its `path`)
4. Falls back to the process name

The port registry (`~/.dev_ports.json`) is returned as-is under `registered`; it is not used to label active ports.

---

#### `dev_port_check`

Check if a specific port is available. If occupied, identifies what's using it and suggests the next free port.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `port` | number | yes | Port number to check |

- **Returns:** text

```
// Port occupied:
"✗ Port 3000 is in use by shop-web (PID: 8059)\n→ Next available: 3002"

// Port free:
"✓ Port 4000 is available"
```

---

#### `dev_port_free`

Find the next available port starting from a base number. Scans up to 100 ports.

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `base` | number | no | 3000 | Starting port to search from |

- **Returns:** text

```
"✓ Next free port from 3000: 3002"
```

---

#### `dev_port_register`

Register a project name to a port for tracking. Stored in `~/.dev_ports.json`.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `name` | string | yes | Project name |
| `port` | number | yes | Port number |
| `dir` | string | no | Project directory path |

- **Returns:** text
- **Security:** `name` and `dir` are shell-escaped before execution.

---

#### `dev_port_unregister`

Remove a port registration.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `name` | string | yes | Project name to unregister |

- **Returns:** text
- **Security:** `name` is shell-escaped.

---

#### `dev_kill_port`

Kill the process listening on a given TCP port (safer than killing an arbitrary PID). Refuses if nothing is listening on that port, and refuses a port published by Docker: its listener is the Docker backend, and killing that would stop every container.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `port` | integer | yes | TCP port whose listener should be killed (must be > 0) |

- **Returns:** text
- **Security:** Resolves the listening PID(s) via `lsof`; only kills PIDs >= 100 (protects system processes). Sends `kill -TERM`, waits 1s, then escalates to `kill -9`.

---

### Projects

#### `dev_projects`

List all git repositories in `~/projects/` with status info.

- **Parameters:** none
- **Returns:** JSON array

```json
[
  {
    "name": "shop-web",
    "branch": "main",
    "modified": 2,
    "untracked": 0,
    "path": "/Users/you/projects/clients/shop-web"
  }
]
```

**Notes:** Skips `node_modules` directories. Scans recursively with `os.walk`.

---

#### `dev_project_run`

Run a project by name. Supports partial name matching.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `name` | string | yes | Project name (partial match supported) |

- **Returns:** text (command output)
- **Timeout:** 30s
- **Security:** `name` is shell-escaped. Run commands are validated against a blocklist (rejects `;`, `&&`, `eval`, `rm -rf`, `curl|sh`, etc.)

**Entry point detection order:**
1. `.devrun` file (first line)
2. `package.json` → `npm run dev` or `npm start`
3. `main.py` → `python3 main.py`
4. `app.py` → `python3 app.py`
5. `manage.py` → `python3 manage.py runserver`
6. `index.html` → `open index.html`
7. `Makefile` → `make`

---

#### `dev_update_all`

Git pull all repositories in `~/projects/`. Uses `--ff-only` to avoid merge conflicts.

- **Parameters:** none
- **Returns:** text (per-repo pass/fail summary)
- **Timeout:** 120s

```
✓  shop-web  up to date
↓  reactcampus  updated
✗  myproject  failed
⊘  backend  (no remote)

Summary: 25 ok  1 failed  1 skipped
```

---

#### `dev_init`

Scaffold a new project from a template into `~/projects/`.

| Parameter | Type | Required | Values |
|-----------|------|----------|--------|
| `template` | enum | yes | `next`, `fastapi`, `express`, `flutter`, `python` |
| `name` | string | yes | Project name |

- **Returns:** text
- **Timeout:** 120s
- **Security:** `name` is shell-escaped.

**What each template creates:**

| Template | Command | Extras |
|----------|---------|--------|
| `next` | `npx create-next-app@latest` | — |
| `fastapi` | mkdir + venv + pip install | `main.py` boilerplate, `.devrun`, `.gitignore` |
| `express` | `npx express-generator` | npm install, git init |
| `flutter` | `flutter create` | git init |
| `python` | mkdir + venv | `main.py`, `.devrun`, `.gitignore` |

---

#### `dev_dirty`

Show all repos with uncommitted changes. Parameters: none.

---

#### `dev_size`

Rank all projects by disk usage. Parameters: none.

---

### System & Monitoring

#### `dev_system`

Get system hardware and resource info.

- **Parameters:** none
- **Returns:** JSON

```json
{
  "cpu": "Apple M2",
  "cores": "8",
  "ram_gb": "16",
  "cpu_usage": "10.23% user, 15.60% sys, 74.16% idle",
  "memory": "15G used (2093M wired, 6463M compressor), 80M unused.",
  "disk": "12Gi used / 228Gi total, 91Gi free (12%)",
  "uptime": "2 days",
  "load": "{ 2.53 2.24 2.90 }"
}
```

---

#### `dev_disk`

Disk usage breakdown showing what's consuming storage.

- **Parameters:** none
- **Returns:** text
- **Timeout:** 30s

```
System Disk    12Gi used / 228Gi  Free: 91Gi  (12%)

~/projects     4.4G
node_modules   2.7G  (13 dirs)
Ollama Models  15G

Docker:
    TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
    Images          2         2         3.215GB   3.215GB (100%)
    ...

Brew Cache     5.9G
Pip Cache      309M
```

---

#### `dev_ip`

Network information.

- **Parameters:** none
- **Returns:** text
- **Timeout:** 10s (includes external curl for public IP)

```
Local IP      10.250.1.180
Public IP     118.95.65.182
WiFi          MyNetwork
Tailscale     100.111.232.95  (Running)
Connections   128 established
```

---

#### `dev_docker_stats`

Container resource usage for all running Docker containers.

- **Parameters:** none
- **Returns:** text (table)
- **Timeout:** 10s

```
NAME                CPU %     MEM USAGE / LIMIT     NET I/O           PIDS
mongo-lspredictor   0.53%     228.5MiB / 7.653GiB   8.34MB / 23.9MB   56
```

---

### Environment & Tools

#### `dev_info`

Full environment snapshot. Includes service status, Node/Python versions, global npm packages, and all pip packages.

- **Parameters:** none
- **Returns:** JSON
- **Timeout:** 30s

---

#### `dev_env`

Show current language versions and available pyenv versions.

- **Parameters:** none
- **Returns:** text

```
Python    3.13.2  (pyenv: 3.13.2)
          installed: 3.13.2
Node      v25.8.2
npm       11.11.1
Dart      3.11.3
Flutter   3.41.5
```

---

#### `dev_env_switch`

Switch the local Python version using pyenv.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `version` | string | yes | Python version (e.g. `3.12.0`) |

- **Returns:** text
- **Security:** `version` is shell-escaped.

---

#### `dev_tools`

Returns the full `devtools.json` — a complete inventory of installed tools, applications, packages, and versions.

- **Parameters:** none
- **Returns:** JSON (raw file content)

---

#### `dev_search`

Search `devtools.json` for a tool, package, or application by name. Searches both keys and values recursively.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `query` | string | yes | Search term (case-insensitive) |

- **Returns:** JSON array of matches

```json
[
  {
    "path": "tools.ai_ml.pytorch",
    "key": "pytorch",
    "value": "2.11.0"
  }
]
```

---

### Ollama

#### `dev_ollama_models`

List installed Ollama models and which are loaded in memory.

- **Parameters:** none
- **Returns:** text
- **Notes:** Returns error message if Ollama is not running.

---

### Cloud

#### `cloud_aws`

Get AWS CLI configuration.

- **Parameters:** none
- **Returns:** JSON

```json
{
  "identity": "{ Account: 123456789, Arn: arn:aws:iam::... }",
  "region": "ap-south-1",
  "profiles": ["default", "prod"]
}
```

---

#### `cloud_azure`

Get Azure CLI configuration.

- **Parameters:** none
- **Returns:** text (account details + subscription table)

---

#### `cloud_vercel`

Get Vercel account and project list.

- **Parameters:** none
- **Returns:** text

---

#### `cloud_ssh`

List SSH public keys, cloud PEM keys, and SSH config entries.

- **Parameters:** none
- **Returns:** text (three sections: SSH Keys, PEM Keys, SSH Config)

---

#### `cloud_ssh_command`

Generate an SSH connection command using a PEM key from `~/cloud/`.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `pem_file` | string | yes | PEM key filename (e.g. `staging.pem`) |
| `user` | string | yes | SSH user (e.g. `ubuntu`) |
| `host` | string | yes | Hostname or IP |

- **Returns:** text (SSH command string)
- **Security:** Validates `pem_file` contains no path separators or shell metacharacters. Validates the resolved path stays inside your cloud directory. Rejects `user` and `host` with shell metacharacters.

```
ssh -i /Users/you/cloud/aws_pem_keys/staging.pem ubuntu@203.0.113.10
```

---

### Maintenance

#### `dev_doctor`

Health check — verifies all expected development tools are installed and reports their versions.

- **Parameters:** none
- **Returns:** text
- **Timeout:** 30s

**Checks 24 tools across 6 categories:**
Languages (Node, Python, Dart, Flutter, Deno), Package Managers (npm, pip, Homebrew, pyenv), Tools (Git, gh, Docker, Vercel, AWS, Azure), AI & Data (Ollama, Jupyter, ffmpeg), Security (nmap, sqlmap, hydra, gobuster), Networking (ngrok, Tailscale). Also reports service status.

```
Languages
✓  Node.js  25.8.2
✓  Python  3.13.2
...
Result: 24 ok  0 missing
```

---

#### `dev_backup`

Create a full environment backup. Saves to `~/.dev-env/backups/backup-YYYY-MM-DD.json`.

- **Parameters:** none
- **Returns:** text
- **Timeout:** 60s

**Backup includes:**
- System versions (Node, Python, npm, pip)
- `brew list --formula --versions`
- `pip list --format json`
- `npm list -g --json`
- `pyenv versions`
- `ollama list`
- Copy of `devtools.json`

---

#### `dev_deploy`

Deploy the current working directory to Vercel.

| Parameter | Type | Required | Default | Values |
|-----------|------|----------|---------|--------|
| `mode` | enum | no | `preview` | `preview`, `prod` |

- **Returns:** text (Vercel CLI output)
- **Timeout:** 120s

---

#### `dev_clean`

Preview disk cleanup — stale node_modules, caches, Docker. Parameters: none.

---

## Security

### Input Sanitization

All string parameters from MCP clients are shell-escaped using single-quote wrapping before being passed to shell commands:

```javascript
const esc = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";
```

**Escaped parameters:** `service` (service, logs), `name` (port register/unregister, project run, init), `dir` (port register), `version` (env switch), `pem_file` (ssh command).

**Enum-constrained parameters (safe by type):** `action`, `template`, `mode`.

**Numeric parameters (validated by zod):** `port`, `base`.

### Additional Protections

- `dev_kill_port`: resolves the listening PID(s) for the given `port` and only kills PIDs >= 100 (protects system processes); never kills `com.docker.backend`; TERM then KILL.
- `cloud_ssh_command`: Validates `pem_file` has no `/`, `;`, `` ` ``, `$`, `|`, `&`. Validates the resolved path stays inside your cloud directory
- `dev_project_run`: Run commands from `.devrun` files are validated against a blocklist before execution (rejects `eval`, `exec`, `;`, `&&`, `rm -rf`, `curl|sh`, `wget|sh`, subshell syntax)

### Timeouts

| Category | Timeout | Tools |
|----------|---------|-------|
| Default | 15s | Most tools |
| Network | 10s | dev_ip, dev_docker_stats, dev_ports |
| Heavy | 30s | dev_info, dev_disk, dev_doctor |
| Service ops | 90s | dev_service |
| Long-running | 120s | dev_update_all, dev_init, dev_deploy |
| Backup | 60s | dev_backup |

## Error Handling

All tools return a text response even on failure. The `run()` helper catches exceptions and returns stdout, else stderr, else `command failed`. Read-only tools and `dev_project_run` are force-killed (SIGKILL) when they outlive their timeout, so one stuck command cannot hang the server; a project started by `dev_project_run` keeps running in the background after that. Mutating tools (`dev_service`, `dev_port_register`/`unregister`, `dev_project_run`, `dev_update_all`, `dev_init`, `dev_env_switch`, `dev_backup`, `dev_deploy`) also set `isError` when the underlying `dev` command exits non-zero or times out. Tools that depend on a service being running (e.g., `dev_ollama_models`, `dev_docker_stats`) check status first and return an actionable error.

## Data Files

| File | Purpose | Format |
|------|---------|--------|
| `tools/dev/devtools.json` (or `devtools_path` in `~/.dev-env/config.json`) | Tool inventory — generated by `dev tools --refresh` | JSON |
| `~/.dev_ports.json` | Port registry | JSON |
| `~/.dev-env/recent` | Recently accessed projects | text (one path per line) |
| `~/.dev-env/backups/` | Environment snapshots | JSON |
