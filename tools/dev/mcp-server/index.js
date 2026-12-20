#!/usr/bin/env node

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { execSync } from "child_process";
import { readFileSync, existsSync } from "fs";
import { z } from "zod";
import { homedir } from "os";
import { join, dirname } from "path";
import { fileURLToPath } from "url";

// ─── Configuration ────────────────────────────────────

const HOME = process.env.HOME || homedir();
// devtools.json sits next to dev.sh, one level above this server
const __dirname_dev = join(dirname(fileURLToPath(import.meta.url)), "..");
const CONFIG_DIR = join(HOME, ".dev-env");
const CONFIG_PATH = join(CONFIG_DIR, "config.json");

// Load config
let config = {};
try {
  if (existsSync(CONFIG_PATH)) {
    config = JSON.parse(readFileSync(CONFIG_PATH, "utf-8"));
  }
} catch {}

const resolve = (p) => p?.replace(/^~/, HOME) || "";
const PROJECTS_DIR = resolve(config.projects_dir) || join(HOME, "projects");
const DEVTOOLS = resolve(config.devtools_path) || join(__dirname_dev, "devtools.json");
const CLOUD_DIR = resolve(config.cloud_dir) || join(HOME, "cloud");

// Find dev CLI — prefer the dev.sh this server ships next to, so the tools
// always drive the matching CLI (a `dev` on PATH may be another/older copy,
// and a GUI-launched host has no `dev` on PATH at all).
let DEV = join(__dirname_dev, "dev.sh");
if (!existsSync(DEV)) {
  DEV = "";
  try { DEV = execSync("which dev", { encoding: "utf-8", timeout: 3000 }).trim(); } catch {}
  if (!DEV) DEV = join(HOME, ".local", "bin", "dev");
}

// Service names from config (defaults mirror dev.sh's built-in services + ports)
const services = config.services || [
  { name: "docker" }, { name: "ollama", port: "11434" }, { name: "mongodb", port: "27017" }, { name: "n8n", port: "5678" }
];
const SERVICE_NAMES = services.map((s) => s.name);

// ─── Helpers ──────────────────────────────────────────

const esc = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

// Run a command; return { out, ok } where ok=false when it exits non-zero.
// killSignal is what a timeout sends. dev.sh traps TERM, and zsh defers a trap
// while a foreground child runs — so with SIGTERM a timed-out call (and the
// whole server, since execSync blocks) stays hung until that child exits, which
// for `dev run <server>` is never. Read-only callers and dev_project_run pass
// SIGKILL to make the timeout real; other mutations keep TERM so the step in
// flight (a git pull, an npx scaffold) is allowed to finish.
const runR = (cmd, timeout = 15000, killSignal = "SIGTERM") => {
  try {
    const out = execSync(cmd, {
      encoding: "utf-8",
      timeout,
      killSignal,
      maxBuffer: 16 * 1024 * 1024,
      shell: process.env.SHELL || "/bin/zsh",
      env: { ...process.env, HOME },
    }).trim();
    return { out, ok: true };
  } catch (e) {
    // Prefer real output/stderr over e.message — Node sets e.message to
    // "Command failed: <full command>\n...", which would echo the constructed
    // command line (paths, generated kill loops) back to the model.
    const out = e.stdout?.toString().trim();
    const err = e.stderr?.toString().trim();
    return { out: out || err || "command failed", ok: false };
  }
};
// String API — unchanged behaviour for all existing (read-only) callers.
const run = (cmd, timeout) => runR(cmd, timeout, "SIGKILL").out;

// Run a Python program passed on STDIN (never interpolated into a shell/py
// string) with caller values supplied through the environment. This keeps
// config-derived data (project dir, service names/ports) off the command line,
// so a backtick/$()/quote in ~/.dev-env/config.json can't inject a shell or
// break the python source.
const runPy = (program, extraEnv = {}, timeout = 15000) => {
  try {
    return execSync("python3 -", {
      input: program,
      encoding: "utf-8",
      timeout,
      maxBuffer: 16 * 1024 * 1024,
      env: { ...process.env, HOME, ...extraEnv },
    }).trim();
  } catch (e) {
    return e.stdout?.toString().trim() || e.stderr?.toString().trim() || "command failed";
  }
};

const dev = (args, timeout = 15000) => run(`${esc(DEV)} ${args}`, timeout);
const devR = (args, timeout = 15000, killSignal) => runR(`${esc(DEV)} ${args}`, timeout, killSignal);
const text = (t) => ({ content: [{ type: "text", text: t }] });
// Like text(), but flags a non-zero exit as an MCP error (isError) so the host
// can tell a failed mutation (e.g. a `dev stop` that didn't take) from success.
const result = ({ out, ok }) => (ok ? text(out) : { content: [{ type: "text", text: out }], isError: true });
const json = (o) => text(JSON.stringify(o, null, 2));

// ─── Server ───────────────────────────────────────────

const server = new McpServer({
  name: "dev-env",
  version: "2.0.0",
});

// Behavioral hints for MCP hosts: which tools only read state vs. mutate or
// destroy it. Lets a host surface/confirm destructive calls (stop, kill,
// deploy) and treat reads as safe to call freely. Injected by name below so the
// 35 tool registrations stay unchanged. (Note: these are advisory hints, not a
// security boundary — a host may ignore them.)
const ANNOTATIONS = {
  // read-only — no side effects
  dev_context: { readOnlyHint: true },
  dev_status: { readOnlyHint: true },
  dev_logs: { readOnlyHint: true },
  dev_ports: { readOnlyHint: true },
  dev_port_check: { readOnlyHint: true },
  dev_port_free: { readOnlyHint: true },
  dev_projects: { readOnlyHint: true },
  dev_system: { readOnlyHint: true },
  dev_disk: { readOnlyHint: true },
  dev_ip: { readOnlyHint: true },
  dev_docker_stats: { readOnlyHint: true },
  dev_info: { readOnlyHint: true },
  dev_env: { readOnlyHint: true },
  dev_tools: { readOnlyHint: true },
  dev_search: { readOnlyHint: true },
  dev_ollama_models: { readOnlyHint: true },
  dev_doctor: { readOnlyHint: true },
  dev_dirty: { readOnlyHint: true },
  dev_size: { readOnlyHint: true },
  dev_clean: { readOnlyHint: true }, // MCP maps to `dev clean` = preview only (no -f)
  cloud_ssh: { readOnlyHint: true },
  cloud_ssh_command: { readOnlyHint: true }, // only prints an ssh command; runs nothing
  cloud_aws: { readOnlyHint: true, openWorldHint: true },
  cloud_azure: { readOnlyHint: true, openWorldHint: true },
  cloud_vercel: { readOnlyHint: true, openWorldHint: true },
  // mutating, non-destructive
  dev_port_register: { readOnlyHint: false, destructiveHint: false, idempotentHint: true },
  dev_port_unregister: { readOnlyHint: false, destructiveHint: false, idempotentHint: true },
  dev_env_switch: { readOnlyHint: false, destructiveHint: false, idempotentHint: true },
  dev_init: { readOnlyHint: false, destructiveHint: false },
  dev_backup: { readOnlyHint: false, destructiveHint: false },
  dev_update_all: { readOnlyHint: false, destructiveHint: false, openWorldHint: true },
  dev_project_run: { readOnlyHint: false, destructiveHint: false, openWorldHint: true },
  // destructive — kills processes / ships code
  dev_service: { readOnlyHint: false, destructiveHint: true }, // stop/restart kill processes
  dev_kill_port: { readOnlyHint: false, destructiveHint: true },
  dev_deploy: { readOnlyHint: false, destructiveHint: true, openWorldHint: true },
};

// Inject annotations by tool name without touching the registrations below.
const _registerTool = server.tool.bind(server);
server.tool = (name, description, schema, cb) => {
  const ann = ANNOTATIONS[name];
  return ann
    ? _registerTool(name, description, schema, ann, cb)
    : _registerTool(name, description, schema, cb);
};

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  CONTEXT — single call for full environment awareness
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool(
  "dev_context",
  "Get full dev environment context in ONE call. Returns compact JSON with: services status, active ports (with project names), system resources (CPU/RAM/disk), and repos with uncommitted work. Use this FIRST before any other dev tool — it gives you everything you need to understand the current state.",
  {},
  () => text(dev("context", 20000))
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  SERVICES
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool(
  "dev_status",
  "Check status of all configured dev services. Returns a plain-text on/off summary (for structured JSON, use dev_context).",
  {},
  () => text(dev("status").replace(/\x1b\[[0-9;]*m/g, ""))
);

server.tool(
  "dev_service",
  `Start, stop, or restart a dev service. Configured services: ${SERVICE_NAMES.join(", ")}`,
  {
    action: z.enum(["start", "stop", "restart"]).describe("Action to perform"),
    service: z.string().describe(`Service name (${SERVICE_NAMES.join(", ")}, all)`),
  },
  ({ action, service }) => result(devR(`${action} ${esc(service)}`, 90000))
);

server.tool(
  "dev_logs",
  "View recent logs for a service. Returns last 50 lines.",
  {
    service: z.string().describe(`Service to get logs for (${SERVICE_NAMES.join(", ")})`),
  },
  ({ service }) => text(dev(`logs ${esc(service)}`))
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  PORT MANAGEMENT
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool(
  "dev_ports",
  "Smart port map — shows which project/service owns each port. Returns compact JSON.",
  {},
  () => {
    // Build the known-port→name map in JS; pass it (and the projects dir) to
    // Python via the environment so nothing config-derived is interpolated.
    const known = {};
    for (const s of services) {
      if (s.port != null && s.port !== "" && Number.isInteger(Number(s.port))) {
        known[String(Number(s.port))] = String(s.name);
      }
    }
    const program = `
import subprocess, json, re, os
lines = subprocess.check_output(['lsof','-iTCP','-sTCP:LISTEN','-nP'], text=True, stderr=subprocess.DEVNULL).strip().split('\\n')[1:]
known = json.loads(os.environ.get('DEV_KNOWN_PORTS', '{}'))
ports = []
seen = set()  # dual-stack (IPv4+IPv6) listeners show up twice: same pid+port
for line in lines:
    if not line: continue
    parts = line.split()
    if len(parts) < 9: continue
    proc, pid = parts[0], parts[1]
    addr = parts[-2] if parts[-1] == '(LISTEN)' else parts[-1]
    m = re.search(r':(\\d+)$', addr)
    if not m: continue
    port = int(m.group(1))
    if (pid, port) in seen: continue
    seen.add((pid, port))
    identity = known.get(str(port), proc)
    proj_path = None
    if str(port) not in known:
        try:
            # cwd descriptor only → the project enclosing the actual working
            # directory; never a stray open file in another project.
            cwd = subprocess.check_output(['lsof','-a','-d','cwd','-p',pid,'-Fn'], text=True, stderr=subprocess.DEVNULL)
            for cl in cwd.split('\\n'):
                if cl.startswith('n'):
                    p = cl[1:]
                    while p and p != '/':
                        if os.path.isdir(os.path.join(p, '.git')):
                            identity = os.path.basename(p); proj_path = p; break
                        p = os.path.dirname(p)
                    break
        except Exception: pass
    entry = {'project': identity, 'port': port, 'pid': int(pid)}
    if proj_path: entry['path'] = proj_path
    ports.append(entry)
reg = {}
try:
    with open(os.path.expanduser('~/.dev_ports.json')) as f: reg = json.load(f)
except Exception: pass
print(json.dumps({'active': ports, 'registered': reg}))
`;
    return text(runPy(program, { DEV_KNOWN_PORTS: JSON.stringify(known) }, 10000));
  }
);

server.tool(
  "dev_port_check",
  "Check if a port is available. If occupied, shows what's using it and suggests the next free port.",
  { port: z.number().describe("Port number to check") },
  ({ port }) => text(dev(`port check ${port}`))
);

server.tool(
  "dev_port_free",
  "Find the next available port starting from a base number.",
  { base: z.number().optional().describe("Starting port (default: 3000)") },
  ({ base }) => text(dev(`port free ${base || 3000}`))
);

server.tool(
  "dev_port_register",
  "Register a project name to a port number for tracking.",
  {
    name: z.string().describe("Project name"),
    port: z.number().describe("Port number"),
    dir: z.string().optional().describe("Project directory path"),
  },
  ({ name, port, dir }) => result(devR(`port register ${esc(name)} ${port} ${dir ? esc(dir) : ""}`))
);

server.tool(
  "dev_port_unregister",
  "Remove a port registration for a project.",
  { name: z.string().describe("Project name to unregister") },
  ({ name }) => result(devR(`port unregister ${esc(name)}`))
);

server.tool(
  "dev_kill_port",
  "Kill the process listening on a given TCP port (safer than killing an arbitrary PID). Refuses if nothing is listening on that port, or if the port is published by Docker.",
  { port: z.number().int().positive().describe("TCP port whose listener should be killed") },
  ({ port }) => {
    const p = Math.floor(port);
    // Resolve the listening PID(s) for this port — never kill an arbitrary PID.
    const pidOut = run(`lsof -tiTCP:${p} -sTCP:LISTEN -nP 2>/dev/null`);
    const pids = pidOut.split(/\s+/).filter((x) => /^\d+$/.test(x) && Number(x) >= 100);
    if (!pids.length) return text(`Nothing listening on port ${p} (or it's a protected system PID).`);
    // Docker publishes every container port through com.docker.backend, so the
    // listener is the Docker VM: killing it takes down ALL containers. dev's
    // own TUI refuses this too.
    const docker = pids.filter((pid) => /com\.docker\.backend/.test(run(`ps -p ${pid} -o comm= 2>/dev/null`)));
    if (docker.length) {
      return text(
        `Port ${p} is published by Docker (PID ${docker.join(", ")}). Killing that process would stop every container, ` +
        `so nothing was killed. Stop the container instead: docker ps --filter publish=${p}, then docker stop <name>.`
      );
    }
    // Graceful first, then escalate.
    const out = run(
      `for pid in ${pids.join(" ")}; do kill -TERM $pid 2>/dev/null; done; sleep 1; ` +
      `for pid in ${pids.join(" ")}; do kill -0 $pid 2>/dev/null && kill -9 $pid 2>/dev/null; done; ` +
      `echo "Killed PID(s) ${pids.join(", ")} on port ${p}"`
    );
    return text(out);
  }
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  PROJECTS
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool(
  "dev_projects",
  "List all projects with git status. Returns JSON with name, branch, modified/untracked counts, and path.",
  {},
  () => {
    const program = `
import subprocess, json, os
projects = []
base = os.environ.get('DEV_PROJ_DIR', os.path.expanduser('~/projects'))
for root, dirs, files in os.walk(base, topdown=True):
    dirs[:] = [d for d in dirs if d != 'node_modules' and d != '.git']
    git_dirs = [os.path.join(root, d) for d in dirs if os.path.isdir(os.path.join(root, d, '.git'))]
    for gd in git_dirs:
        try:
            name = os.path.basename(gd)
            branch = subprocess.check_output(['git','-C',gd,'branch','--show-current'], text=True, stderr=subprocess.DEVNULL).strip()
            st = subprocess.check_output(['git','-C',gd,'status','--porcelain'], text=True, stderr=subprocess.DEVNULL)
            lines = [l for l in st.split('\\n') if l.strip()]
            untracked = len([l for l in lines if l.startswith('??')])
            modified = len(lines) - untracked
            projects.append({'name': name, 'branch': branch, 'modified': modified, 'untracked': untracked, 'path': gd})
        except Exception: pass
    if git_dirs: dirs[:] = [d for d in dirs if os.path.join(root, d) not in git_dirs]
print(json.dumps(projects, indent=2))
`;
    return text(runPy(program, { DEV_PROJ_DIR: PROJECTS_DIR }, 15000));
  }
);

server.tool(
  "dev_project_run",
  "Run a project by name. Detects entry point from .devrun, package.json, or python files.",
  { name: z.string().describe("Project name (supports partial match)") },
  ({ name }) => result(devR(`run ${esc(name)}`, 30000, "SIGKILL"))
);

server.tool(
  "dev_update_all",
  "Git pull all projects. Returns pass/fail summary.",
  {},
  () => result(devR("update-all", 120000))
);

server.tool(
  "dev_init",
  "Scaffold a new project from a template.",
  {
    template: z.enum(["next", "fastapi", "express", "flutter", "python"]).describe("Project template"),
    name: z.string().describe("Project name"),
  },
  ({ template, name }) => result(devR(`init ${template} ${esc(name)}`, 120000))
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  SYSTEM & MONITORING
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool("dev_system", "Get system info — CPU, RAM, disk, uptime, load. Returns JSON.", {}, () => {
  // macOS reports the first top sample's CPU as a since-boot average; only the
  // second sample is live. Take 2 samples 1s apart and keep the last of each.
  const top = run("top -l 2 -n 0 -s 1 2>/dev/null");
  const cpu = run("sysctl -n machdep.cpu.brand_string 2>/dev/null");
  const cores = run("sysctl -n hw.ncpu 2>/dev/null");
  const ram = run("sysctl -n hw.memsize 2>/dev/null | awk '{printf \"%.0f\", $1/1073741824}'");
  const cpuUsage = [...top.matchAll(/CPU usage: (.+)/g)].pop()?.[1] || "";
  const memUsage = [...top.matchAll(/PhysMem: (.+)/g)].pop()?.[1] || "";
  const disk = run("df -h / | awk 'NR==2 {printf \"%s used / %s total, %s free (%s)\", $3, $2, $4, $5}'");
  const uptime = run("uptime | sed 's/.*up //' | sed 's/,.*//'");
  const load = run("sysctl -n vm.loadavg 2>/dev/null");
  return json({ cpu, cores, ram_gb: ram, cpu_usage: cpuUsage, memory: memUsage, disk, uptime, load });
});

server.tool("dev_disk", "Disk usage dashboard — projects, node_modules, Docker, Ollama, caches.", {}, () => text(dev("disk", 30000)));
server.tool("dev_ip", "Network info — local IP, public IP, WiFi, Tailscale, connections.", {}, () => text(dev("ip", 10000)));
server.tool("dev_docker_stats", "Docker container resource usage — CPU%, memory, network I/O.", {}, () => text(dev("docker stats", 10000)));

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  ENVIRONMENT & TOOLS
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool("dev_info", "Full environment snapshot — versions, packages, ports.", {}, () => text(dev("info", 30000)));
server.tool("dev_env", "Show current Python/Node/Dart versions and available pyenv versions.", {}, () => text(dev("env")));

server.tool(
  "dev_env_switch",
  "Switch Python version using pyenv.",
  { version: z.string().describe("Python version (e.g. 3.12.0)") },
  ({ version }) => result(devR(`env python ${esc(version)}`))
);

server.tool("dev_tools", "Get devtools.json — full inventory of installed tools and versions.", {}, () => {
  try { return text(readFileSync(DEVTOOLS, "utf-8")); } catch { return text("Could not read devtools.json"); }
});

server.tool(
  "dev_search",
  "Search devtools.json for a tool, package, or app by name.",
  { query: z.string().describe("Search term (e.g. 'pytorch', 'nmap')") },
  ({ query }) => {
    try {
      const data = JSON.parse(readFileSync(DEVTOOLS, "utf-8"));
      const q = query.toLowerCase();
      const matches = [];
      const search = (obj, path = "") => {
        for (const [key, val] of Object.entries(obj)) {
          const cur = path ? `${path}.${key}` : key;
          if (typeof val === "object" && val !== null && !Array.isArray(val)) { search(val, cur); }
          else {
            const keyMatch = key.toLowerCase().includes(q);
            const valMatch = Array.isArray(val) ? val.some((v) => String(v).toLowerCase().includes(q)) : String(val).toLowerCase().includes(q);
            if (keyMatch || valMatch) matches.push({ path: cur, key, value: val });
          }
        }
      };
      search(data);
      return matches.length ? json(matches) : text(`No matches for "${query}".`);
    } catch (e) { return text("Error: " + e.message); }
  }
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  OLLAMA
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool("dev_ollama_models", "List installed Ollama models and which are loaded in memory.", {}, () => {
  const st = run("pgrep -x ollama >/dev/null 2>&1 && echo on || echo off");
  if (st === "off") return text("Ollama is not running. Start with dev_service.");
  const models = run("ollama list 2>/dev/null");
  const running = run("ollama ps 2>/dev/null");
  return text(`Installed:\n${models}\n\nLoaded in memory:\n${running || "None"}`);
});

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  CLOUD
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool("cloud_aws", "Get AWS CLI config — account, region, profiles.", {}, () => {
  const identity = run("aws sts get-caller-identity 2>&1");
  const region = run("aws configure get region 2>/dev/null || echo 'not set'");
  const profiles = run("aws configure list-profiles 2>/dev/null || echo 'none'");
  return json({ identity, region, profiles: profiles.split("\n") });
});

server.tool("cloud_azure", "Get Azure CLI config — account, subscriptions.", {}, () => {
  const account = run("az account show 2>&1");
  const subs = run("az account list --output table 2>&1");
  return text(`Account:\n${account}\n\nSubscriptions:\n${subs}`);
});

server.tool("cloud_vercel", "Get Vercel config — user, projects.", {}, () => {
  const whoami = run("vercel whoami 2>/dev/null");
  const projects = run("vercel project list 2>/dev/null | head -20");
  return text(`User: ${whoami}\n\nProjects:\n${projects}`);
});

server.tool("cloud_ssh", "List SSH keys, cloud PEM keys, and SSH config.", {}, () => {
  const sshKeys = run("ls -la ~/.ssh/*.pub 2>/dev/null || echo 'No SSH keys'");
  let sshConfig = "No SSH config";
  try { sshConfig = readFileSync(join(HOME, ".ssh", "config"), "utf-8"); } catch {}
  const pemKeys = run(`find ${esc(CLOUD_DIR)} -name '*.pem' 2>/dev/null || echo 'No PEM keys'`);
  return text(`SSH Keys:\n${sshKeys}\n\nPEM Keys:\n${pemKeys}\n\nSSH Config:\n${sshConfig}`);
});

server.tool(
  "cloud_ssh_command",
  "Generate an SSH command using a PEM key.",
  {
    pem_file: z.string().describe("PEM key filename (e.g. staging.pem)"),
    user: z.string().describe("SSH user (e.g. ubuntu)"),
    host: z.string().describe("Hostname or IP"),
  },
  ({ pem_file, user, host }) => {
    if (/[\/;`$|&]/.test(pem_file)) return text("Invalid PEM filename");
    if (/[;`$|&]/.test(user) || /[;`$|&]/.test(host)) return text("Invalid user or host");
    const found = run(`find ${esc(CLOUD_DIR)} -name ${esc(pem_file)} 2>/dev/null`);
    const pemPath = found.split("\n")[0].trim();   // find can return several matches
    if (!pemPath || !pemPath.startsWith(CLOUD_DIR)) return text(`PEM key "${pem_file}" not found`);
    return text(`ssh -i ${esc(pemPath)} ${user}@${host}`);
  }
);

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  MAINTENANCE
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

server.tool("dev_doctor", "Health check — verify all tools are installed, show versions.", {}, () => text(dev("doctor", 30000)));
server.tool("dev_backup", "Create environment backup — packages, versions, config.", {}, () => result(devR("backup", 60000)));
server.tool("dev_deploy", "Deploy to Vercel.", {
  mode: z.enum(["preview", "prod"]).optional().describe("Deploy mode (default: preview)"),
}, ({ mode }) => result(devR(`deploy ${mode === "prod" ? "prod" : ""}`, 120000)));
server.tool("dev_dirty", "Show all repos with uncommitted changes.", {}, () => text(dev("dirty", 30000)));
server.tool("dev_size", "Rank all projects by disk usage.", {}, () => text(dev("size", 30000)));
server.tool("dev_clean", "Preview disk cleanup — stale node_modules, caches, Docker.", {}, () => text(dev("clean")));

// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
//  START
// ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

const transport = new StdioServerTransport();
await server.connect(transport);
