// dev-env overlay — glass HUD for the `dev` CLI.
//
// Frameless transparent BrowserWindow, alwaysOnTop, global shortcuts:
//   Cmd+Ctrl+J   toggle show/hide
//   Cmd+Ctrl+G   ghost mode (click-through)
//
// The renderer polls main for `dev context` via IPC while visible, and
// can request `dev start/stop <svc>` to flip a service. The console panel
// runs arbitrary `dev <args>` via dev:run.

const { app, BrowserWindow, ipcMain, globalShortcut, screen } = require('electron');
const { exec } = require('child_process');
const fs = require('fs');
const path = require('path');
const os = require('os');

// Prefer the dev.sh this overlay ships next to (so the HUD drives the matching
// CLI, not whatever older `dev` is linked into ~/.local/bin); fall back to the
// installed link when there is no sibling (e.g. a packaged build).
const BUNDLED_DEV = path.join(__dirname, '..', 'dev.sh');
const DEV_BIN = process.env.DEV_BIN ||
  (fs.existsSync(BUNDLED_DEV) ? BUNDLED_DEV : path.join(os.homedir(), '.local/bin/dev'));
const WIDTH = 420;
const HEIGHT = 720;

let win = null;
let ghost = false;

// dev shells out to docker / mongosh / etc., and Electron's default PATH
// is barebones — make sure homebrew + ~/.local/bin are visible.
const SHELL_PATH = [
  path.join(os.homedir(), '.local/bin'),
  '/opt/homebrew/bin',
  '/usr/local/bin',
  '/usr/bin',
  '/bin',
  '/usr/sbin',
  '/sbin',
].join(':');

function runDev(args, cb) {
  // DEV_BIN is a path (may contain spaces) — single-quote it for the shell.
  const child = exec(`'${DEV_BIN.replace(/'/g, `'\\''`)}' ${args}`, {
    timeout: 60000,
    // dev.sh traps TERM and zsh defers the trap while a foreground child runs
    // (`logs -f`, `serve`, `run <server>`), so the default SIGTERM never ends the
    // call and the console stays locked. KILL makes the 60s timeout real.
    killSignal: 'SIGKILL',
    env: { ...process.env, PATH: SHELL_PATH, HOME: os.homedir() },
    shell: '/bin/zsh',
    maxBuffer: 4 * 1024 * 1024,
  }, (err, stdout, stderr) => {
    if (err) {
      console.error(`[dev ${args}] exit=${err.code} signal=${err.signal}`);
      console.error(`  stderr: ${(stderr || '').slice(0, 600)}`);
      console.error(`  stdout: ${(stdout || '').slice(0, 600)}`);
    }
    // dev.sh emits raw ANSI color codes unconditionally; strip them here so
    // every consumer (console panel, JSON parse) gets clean text.
    const stripAnsi = (s) => (s || '').replace(/\x1b\[[0-9;]*[A-Za-z]/g, '');
    cb(err, stripAnsi(stdout), stripAnsi(stderr));
  });
  // No terminal behind the HUD: give dev EOF on stdin, or anything that reads it
  // (`open <project>` execs a shell, y/N prompts) hangs until the timeout.
  child.stdin.end();
}

function createWindow() {
  const { width: sw } = screen.getPrimaryDisplay().workAreaSize;
  win = new BrowserWindow({
    width: WIDTH,
    height: HEIGHT,
    x: sw - WIDTH - 20,
    y: 40,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    resizable: false,
    skipTaskbar: true,
    hasShadow: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  // Lock the HUD down: a file/URL dropped on this always-on-top window must not
  // navigate it to foreign content that would inherit the privileged bridge.
  win.webContents.on('will-navigate', (e) => e.preventDefault());
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.on('will-move', () => win.setOpacity(0.85));
  win.on('moved', () => win.setOpacity(1.0));
  // Forward visibility changes so the renderer can pause polling while hidden.
  win.on('hide', () => { if (win) win.webContents.send('visibility', false); });
  win.on('show', () => { if (win) win.webContents.send('visibility', true); });
  win.on('closed', () => { win = null; });
  win.once('ready-to-show', () => win.show());
}

function toggleWindow() {
  if (!win || win.isDestroyed()) {
    createWindow();
    return;
  }
  if (win.isVisible()) {
    win.hide();
  } else {
    win.show();
    win.focus();
  }
}

function toggleGhost() {
  if (!win || win.isDestroyed()) {
    createWindow();
    return;
  }
  ghost = !ghost;
  win.setIgnoreMouseEvents(ghost, { forward: true });
  win.webContents.send('ghost-changed', ghost);
}

function registerShortcuts() {
  globalShortcut.unregisterAll();
  // Cmd+Ctrl+D is reserved by macOS for Look Up / Show Definition, so the OS
  // intercepts it before Electron sees it. Cmd+Ctrl+J is free.
  const toggleOk = globalShortcut.register('Command+Control+J', toggleWindow);
  const ghostOk  = globalShortcut.register('Command+Control+G', toggleGhost);
  console.log(`[shortcuts] toggle (Cmd+Ctrl+J): ${toggleOk ? 'ok' : 'FAILED'}`);
  console.log(`[shortcuts] ghost  (Cmd+Ctrl+G):  ${ghostOk  ? 'ok' : 'FAILED'}`);
}

// ---- IPC --------------------------------------------------------------------

ipcMain.handle('dev:context', () => {
  return new Promise((resolve) => {
    runDev('context', (err, stdout) => {
      // Try to parse stdout regardless of exit code — the script can bail
      // on optional probes while still emitting valid JSON.
      const trimmed = (stdout || '').trim();
      if (trimmed) {
        try {
          return resolve(JSON.parse(trimmed));
        } catch {
          console.error(`[dev context] unparseable stdout: ${trimmed.slice(0, 500)}`);
          return resolve({ error: 'invalid JSON from dev context' });
        }
      }
      resolve({ error: err ? `dev exited ${err.code || '?'}` : 'no output from dev context' });
    });
  });
});

ipcMain.handle('dev:toggle-service', (_evt, name, current) => {
  return new Promise((resolve) => {
    // Validate untrusted renderer input before it reaches the shell — a service
    // name is a bare identifier, and `current` is a two-state flag.
    const svc = String(name || '');
    if (!/^[A-Za-z0-9_-]+$/.test(svc)) {
      return resolve({ error: 'invalid service name' });
    }
    if (current !== 'on' && current !== 'off') {
      return resolve({ error: 'invalid service state' });
    }
    const verb = current === 'on' ? 'stop' : 'start';
    runDev(`${verb} ${svc}`, () => resolve(true));
  });
});

// Arbitrary `dev <args>` from the console panel. Tokenize on whitespace and
// reject anything that looks like a shell metacharacter so the input box can't
// be turned into a generic shell — the panel is scoped to the dev CLI.
const SHELL_META = /[|&;<>`$()\\"'\n\r]/;

ipcMain.handle('dev:run', (_evt, raw) => {
  return new Promise((resolve) => {
    const input = String(raw || '').trim();
    if (!input) return resolve({ code: 0, stdout: '', stderr: '' });
    if (SHELL_META.test(input)) {
      return resolve({ code: -1, stdout: '', stderr: 'rejected: shell metacharacters not allowed' });
    }
    // Strip a leading "dev" if the user typed it — they're already in the dev console.
    let args = input.replace(/^dev(\s+|$)/, '');
    // A bare `dev` would launch the interactive TUI headlessly — fall back to help.
    if (!args.trim()) args = 'help';
    runDev(args, (err, stdout, stderr) => {
      resolve({
        code: err ? (err.code ?? -1) : 0,
        stdout: stdout || '',
        stderr: stderr || '',
      });
    });
  });
});

ipcMain.on('window:close', () => { if (win) win.hide(); });
ipcMain.on('window:quit', () => app.quit());

// ---- lifecycle --------------------------------------------------------------

app.whenReady().then(() => {
  createWindow();
  registerShortcuts();
});

// Keep the app alive with no windows (the HUD is toggled from a global shortcut).
// Electron passes no event arg here, so don't call preventDefault().
app.on('window-all-closed', () => {});

app.on('will-quit', () => {
  globalShortcut.unregisterAll();
});
