const $ = (id) => document.getElementById(id);
const REFRESH_MS = 15000;

let state = { services: {}, ports: [], dirty: [], system: {} };
let busy = false;
let togglePending = false;
let pollTimer = null;

function setStatus(text) { $('status').textContent = text; }

function fmtTime() {
  const d = new Date();
  return d.toTimeString().slice(0, 8);
}

function renderServices() {
  const root = $('services');
  root.innerHTML = '';
  const names = Object.keys(state.services).sort();
  if (names.length === 0) {
    root.innerHTML = '<div class="empty">no services configured</div>';
    return;
  }
  names.forEach((name, i) => {
    const on = state.services[name] === 'on';
    const row = document.createElement('div');
    row.className = 'row';
    row.innerHTML = `
      <span class="dot ${on ? 'on' : 'off'}"></span>
      <span class="name">${escapeHtml(name)}</span>
      <span class="num">${i + 1}</span>
    `;
    row.addEventListener('click', () => toggleService(name));
    root.appendChild(row);
  });
}

function renderPorts() {
  const root = $('ports');
  root.innerHTML = '';
  if (!state.ports || state.ports.length === 0) {
    root.innerHTML = '<div class="empty">no active ports</div>';
    return;
  }
  state.ports.slice(0, 8).forEach((p) => {
    const row = document.createElement('div');
    row.className = 'row';
    row.innerHTML = `
      <span class="name">${escapeHtml(p.project || '?')}</span>
      <span class="port">${p.port}</span>
      <span class="pid" data-pid="${p.pid}">${p.pid}</span>
    `;
    row.querySelector('.pid').addEventListener('click', (e) => {
      e.stopPropagation();
      navigator.clipboard.writeText(String(p.pid));
      flash(e.currentTarget, 'copied');
    });
    root.appendChild(row);
  });
}

function renderDirty() {
  const root = $('dirty');
  root.innerHTML = '';
  if (!state.dirty || state.dirty.length === 0) {
    root.innerHTML = '<div class="empty">all clean</div>';
    return;
  }
  state.dirty.slice(0, 8).forEach((repo) => {
    const row = document.createElement('div');
    row.className = 'row';
    row.innerHTML = `
      <span class="dot off"></span>
      <span class="name">${escapeHtml(repo)}</span>
    `;
    root.appendChild(row);
  });
}

function renderSystem() {
  const root = $('system');
  root.innerHTML = '';
  const rows = [
    ['cpu',  state.system.cpu  || '—'],
    ['mem',  state.system.mem  || '—'],
    ['disk', state.system.disk || '—'],
  ];
  rows.forEach(([k, v]) => {
    const r = document.createElement('div');
    r.className = 'sys-row';
    r.innerHTML = `<span class="k">${k}</span><span class="v">${escapeHtml(v)}</span>`;
    root.appendChild(r);
  });
}

function escapeHtml(s) {
  return String(s)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;');
}

function flash(el, text) {
  const prev = el.textContent;
  el.textContent = text;
  setTimeout(() => { el.textContent = prev; }, 700);
}

async function refresh() {
  // Don't poll while the window is hidden — the user prioritizes battery.
  if (document.hidden) return;
  // Don't clobber an in-flight optimistic toggle with stale truth.
  if (busy || togglePending) return;
  busy = true;
  setStatus('refreshing…');
  try {
    const ctx = await window.dev.context();
    if (ctx.error) {
      setStatus(ctx.error);
      return;
    }
    state = {
      services: ctx.services || {},
      ports: ctx.ports || [],
      dirty: ctx.dirty_repos || [],
      system: ctx.system || {},
    };
    renderServices();
    renderPorts();
    renderDirty();
    renderSystem();
    setStatus(`updated ${fmtTime()}`);
  } finally {
    busy = false;
  }
}

async function toggleService(name) {
  const current = state.services[name];
  if (current === undefined) return;
  // optimistic flip
  state.services[name] = current === 'on' ? 'off' : 'on';
  renderServices();
  setStatus(`${current === 'on' ? 'stopping' : 'starting'} ${name}…`);
  // Suppress interval refreshes so slow `dev start` truth doesn't overwrite the
  // optimistic state mid-flip.
  togglePending = true;
  try {
    await window.dev.toggleService(name, current);
  } finally {
    togglePending = false;
  }
  // give the service a beat, then re-pull truth (togglePending is clear now, so
  // this refresh actually runs)
  setTimeout(refresh, 600);
}

// ---- wiring -----------------------------------------------------------------

$('refresh').addEventListener('click', refresh);
$('close').addEventListener('click', () => window.dev.close());

window.dev.onGhostChanged((on) => {
  document.body.classList.toggle('ghost', on);
});

// ---- console (command palette) ----------------------------------------------

const cinput = $('console-input');
const coutput = $('console-output');
const history = [];
let histPos = -1;

function appendConsole(html) {
  coutput.insertAdjacentHTML('beforeend', html);
  coutput.scrollTop = coutput.scrollHeight;
}

function clearConsole() {
  coutput.innerHTML = '';
}

async function runConsole(raw) {
  const cmd = (raw || '').trim();
  if (!cmd) return;
  if (cmd === 'clear' || cmd === 'cls') { clearConsole(); return; }
  if (history[history.length - 1] !== cmd) history.push(cmd);
  histPos = history.length;
  appendConsole(`<div class="c-cmd">› ${escapeHtml(cmd)}</div>`);
  cinput.disabled = true;
  setStatus(`running: ${cmd}`);
  try {
    const res = await window.dev.run(cmd);
    if (res.stdout) appendConsole(`<div class="c-out">${escapeHtml(res.stdout.trimEnd())}</div>`);
    if (res.stderr) appendConsole(`<div class="c-err">${escapeHtml(res.stderr.trimEnd())}</div>`);
    if (!res.stdout && !res.stderr) appendConsole(`<div class="c-dim">(no output) exit ${res.code}</div>`);
    else if (res.code !== 0) appendConsole(`<div class="c-dim">exit ${res.code}</div>`);
    setStatus(`exit ${res.code}`);
    // many commands change state (start/stop/clean/port register) — re-pull context.
    refresh();
  } catch (err) {
    appendConsole(`<div class="c-err">${escapeHtml(String(err))}</div>`);
  } finally {
    cinput.disabled = false;
    cinput.focus();
  }
}

cinput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    const val = cinput.value;
    cinput.value = '';
    runConsole(val);
  } else if (e.key === 'ArrowUp') {
    if (history.length === 0) return;
    e.preventDefault();
    histPos = Math.max(0, histPos - 1);
    cinput.value = history[histPos] ?? '';
  } else if (e.key === 'ArrowDown') {
    if (history.length === 0) return;
    e.preventDefault();
    histPos = Math.min(history.length, histPos + 1);
    cinput.value = history[histPos] ?? '';
  } else if (e.key === 'l' && e.ctrlKey) {
    e.preventDefault();
    clearConsole();
  }
});

// keyboard shortcuts when the window has focus.
// Skip them while the console input is focused so typing doesn't trigger them.
document.addEventListener('keydown', (e) => {
  const typing = document.activeElement === cinput;
  if (e.key === 'Escape') {
    if (typing) { cinput.blur(); return; }
    window.dev.close();
  } else if (e.key === '/' && !typing) {
    e.preventDefault();
    cinput.focus();
  } else if (typing) {
    // don't run service/refresh hotkeys while typing
    return;
  } else if (e.key === 'r' && !e.metaKey && !e.ctrlKey) {
    refresh();
  } else if (/^[1-9]$/.test(e.key)) {
    const idx = parseInt(e.key, 10) - 1;
    const names = Object.keys(state.services).sort();
    if (names[idx]) toggleService(names[idx]);
  }
});

// ---- polling (visibility-aware to save battery) -----------------------------

function startPolling() {
  stopPolling();
  pollTimer = setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
}

function stopPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

// main forwards window hide/show; pause polling while hidden, resume on show.
window.dev.onVisibility((visible) => {
  if (visible) {
    refresh();
    startPolling();
  } else {
    stopPolling();
  }
});

// Also react to the browser visibility API in case the OS backgrounds us.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else {
    refresh();
    startPolling();
  }
});

// boot
refresh();
startPolling();
