/* HL2DM Deck Panel — operator console.
 * Vanilla ES2022, no build step, no dependencies.
 * One EventSource drives every view; polling is only a fallback.
 */
'use strict';
(() => {

// ===========================================================================
// constants
// ===========================================================================
const CHUNK_SIZE   = 8 * 1024 * 1024;   // 8 MB upload slices
const CHUNK_TRIES  = 3;                 // retries per slice
const LOG_MAX      = 2500;              // console lines kept in the DOM
const POLL_MS      = 4000;              // fallback poll interval
const VIEWS        = ['dashboard', 'console', 'maps', 'bots', 'settings', 'deck'];
const RESYNC_TRIES = 3;
const QUICK_CMDS   = ['status', 'stats', 'nav_check_file_consistency', 'users', 'sv_gravity'];
const HIST_KEY     = 'hl2dm.panel.rconHistory';

// ===========================================================================
// tiny helpers
// ===========================================================================
const qs  = (sel, root = document) => root.querySelector(sel);
const qsa = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const sleep = ms => new Promise(r => setTimeout(r, ms));

/** Create an element. Never uses innerHTML, so nothing can be injected. */
function h(tag, attrs, kids) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = String(v);
      else if (k === 'dataset') Object.assign(node.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
      else if (v === true) node.setAttribute(k, '');
      else node.setAttribute(k, String(v));
    }
  }
  if (kids !== null && kids !== undefined) {
    for (const kid of (Array.isArray(kids) ? kids : [kids])) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.append(kid && kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
  }
  return node;
}

/** Strict HTML escape. Kept for any future template use; the UI prefers textContent. */
function esc(value) {
  return String(value === null || value === undefined ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/`/g, '&#96;');
}

function clear(node) { while (node && node.firstChild) node.removeChild(node.firstChild); }

/** Safe deep read: dig(state, 'deck.mem.used_percent', 0). */
function dig(obj, path, dflt = null) {
  let cur = obj;
  for (const key of String(path).split('.')) {
    if (cur === null || cur === undefined || typeof cur !== 'object') return dflt;
    cur = cur[key];
  }
  return (cur === undefined || cur === null) ? dflt : cur;
}

const num = (v, d = 0) => { const n = Number(v); return Number.isFinite(n) ? n : d; };
const int = (v, d = 0) => Math.trunc(num(v, d));
const pad2 = n => String(n).padStart(2, '0');

function fmtBytes(v, digits) {
  const n = Number(v);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1024) return `${Math.round(n)} B`;
  const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let x = n, i = -1;
  do { x /= 1024; i++; } while (x >= 1024 && i < units.length - 1);
  const d = digits === undefined ? (x < 10 ? 1 : 0) : digits;
  return `${x.toFixed(d)} ${units[i]}`;
}

function fmtNum(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return '—';
  return n.toLocaleString('en-US');
}

function fmtDur(sec) {
  const s = Math.floor(Number(sec));
  if (!Number.isFinite(s) || s < 0) return '—';
  const d = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600);
  const mm = Math.floor((s % 3600) / 60), ss = s % 60;
  if (d) return `${d}d ${hh}h ${mm}m`;
  if (hh) return `${hh}h ${pad2(mm)}m ${pad2(ss)}s`;
  if (mm) return `${mm}m ${pad2(ss)}s`;
  return `${ss}s`;
}

/** Accepts epoch seconds, epoch ms or an ISO string. Returns epoch ms or null. */
function epochMs(v) {
  if (v === null || v === undefined || v === '') return null;
  if (typeof v === 'number' && Number.isFinite(v)) return v > 1e12 ? v : v * 1000;
  const asNum = Number(v);
  if (Number.isFinite(asNum) && String(v).trim() !== '') return asNum > 1e12 ? asNum : asNum * 1000;
  const parsed = Date.parse(String(v));
  return Number.isFinite(parsed) ? parsed : null;
}

function fmtClock(v) {
  const ms = epochMs(v);
  if (ms === null) return '—';
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '—';
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtDate(v) {
  const ms = epochMs(v);
  if (ms === null) return '—';
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '—';
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

const yesNo = v => (v === true ? 'yes' : v === false ? 'no' : '—');

// ===========================================================================
// state
// ===========================================================================
const S = {
  authed: false,
  hostname: '',
  state: null,
  config: null,
  maps: [],
  mapcycle: [],
  cycleDraft: null,
  cycleDirty: false,
  diag: null,
  visitors: null,
  visSort: { key: 'seconds', dir: 1 },
  view: 'dashboard',
  sse: null,
  sseRetry: 0,
  linkMode: 'init',
  pollTimer: null,
  logLines: 0,
  follow: true,
  history: [],
  histIdx: -1,
  histDraft: '',
  tasks: new Map(),
  nav: null,
  uploads: [],
  uploadRunning: false,
  mapsSort: { key: 'name', dir: 1 },
  consoleLoaded: false,
  brightBusy: false,
};

// ===========================================================================
// toasts
// ===========================================================================
function toast(msg, kind = 'info', ms = 6000) {
  const box = qs('#toasts');
  if (!box) return;
  const el = h('div', { class: `toast toast-${kind}`, role: kind === 'error' ? 'alert' : 'status' });
  const close = h('button', { class: 'toast-x', type: 'button', 'aria-label': 'Dismiss message' }, '×');
  close.addEventListener('click', () => el.remove());
  el.append(h('span', { class: 'toast-msg', text: String(msg) }), close);
  box.append(el);
  if (ms > 0) setTimeout(() => el.remove(), ms);
  while (box.children.length > 6) box.firstChild.remove();
  return el;
}

// ===========================================================================
// the single fetch helper — every mutating call goes through here
// ===========================================================================
class ApiError extends Error {
  constructor(message, status, data) { super(message); this.name = 'ApiError'; this.status = status; this.data = data; }
}

async function request(method, path, opts = {}) {
  const { json, raw, quiet = false, signal } = opts;
  const headers = {};
  const mutating = method !== 'GET' && method !== 'HEAD';
  let body;

  if (mutating) headers['X-Panel-Request'] = '1';      // required, else 403
  if (raw !== undefined && raw !== null) {
    body = raw;
    headers['Content-Type'] = 'application/octet-stream';
  } else if (mutating) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(json === undefined ? {} : json);
  }

  let res;
  try {
    res = await fetch(path, { method, headers, body, credentials: 'same-origin', cache: 'no-store', signal });
  } catch (err) {
    const e = new ApiError(err && err.name === 'AbortError' ? 'aborted' : 'network error — panel unreachable', 0);
    if (err && err.name === 'AbortError') e.aborted = true;
    if (!quiet && !e.aborted) toast(e.message, 'error');
    throw e;
  }

  let data = null;
  const text = await res.text().catch(() => '');
  if (text) { try { data = JSON.parse(text); } catch { /* not JSON */ } }

  if (res.status === 401) {
    onUnauthorized();
    throw new ApiError('not logged in', 401, data);
  }
  if (!res.ok || (data && data.ok === false)) {
    const msg = (data && typeof data.error === 'string' && data.error) || `HTTP ${res.status} ${res.statusText || ''}`.trim();
    if (!quiet) toast(msg, 'error');
    throw new ApiError(msg, res.status, data);
  }
  return data === null ? {} : data;
}

const getJSON  = (path, opts) => request('GET', path, opts);
const postJSON = (path, json, opts) => request('POST', path, { ...(opts || {}), json });

// ===========================================================================
// auth gate
// ===========================================================================
function showGate(mode, message) {
  S.authed = false;
  closeSSE();
  stopPolling();
  qs('#app').hidden = true;
  qs('#gate').hidden = false;
  qs('#gate-host').textContent = S.hostname || location.host;
  const login = qs('#login-form'), setup = qs('#setup-form');
  login.hidden = mode !== 'login';
  setup.hidden = mode !== 'setup';
  qs('#login-msg').textContent = mode === 'login' && message ? message : '';
  qs('#setup-msg').textContent = mode === 'setup' && message ? message : '';
  const focusTarget = mode === 'setup' ? qs('#setup-pw') : qs('#login-pw');
  setTimeout(() => { try { focusTarget.focus(); } catch { /* ignore */ } }, 30);
}

function onUnauthorized() {
  if (!S.authed) return;
  showGate('login', 'Session expired — log in again.');
}

async function checkSession() {
  try {
    const s = await getJSON('/api/session', { quiet: true });
    S.hostname = s.hostname || '';
    if (s.authed) { enterApp(); return; }
    if (s.needs_setup) { showGate('setup'); return; }
    showGate('login');
  } catch (err) {
    if (err.status === 401) return;
    showGate('login', 'Cannot reach the panel API. Is the panel service running?');
  }
}

function enterApp() {
  S.authed = true;
  qs('#gate').hidden = true;
  qs('#app').hidden = false;
  connectSSE();
  // one immediate paint, then SSE owns updates
  getJSON('/api/state', { quiet: true }).then(applyState).catch(() => {});
  loadConfig().catch(() => {});
  loadDiag().catch(() => {});
  onViewEnter(S.view, true);
}

function wireGate() {
  qs('#login-form').addEventListener('submit', async ev => {
    ev.preventDefault();
    const btn = qs('#login-submit'), pw = qs('#login-pw');
    const msg = qs('#login-msg');
    btn.disabled = true; msg.textContent = 'checking…';
    try {
      await postJSON('/api/login', { password: pw.value }, { quiet: true });
      pw.value = ''; msg.textContent = '';
      const s = await getJSON('/api/session', { quiet: true }).catch(() => ({}));
      S.hostname = s.hostname || S.hostname;
      enterApp();
    } catch (err) {
      msg.textContent = err.status === 429
        ? (err.message || 'Too many attempts — wait a moment.')
        : (err.message || 'Wrong password.');
      pw.select();
    } finally { btn.disabled = false; }
  });

  qs('#setup-form').addEventListener('submit', async ev => {
    ev.preventDefault();
    const a = qs('#setup-pw').value, b = qs('#setup-pw2').value;
    const msg = qs('#setup-msg'), btn = qs('#setup-submit');
    if (a.length < 8) { msg.textContent = 'Use at least 8 characters.'; return; }
    if (a !== b) { msg.textContent = 'The two passwords do not match.'; return; }
    btn.disabled = true; msg.textContent = 'saving…';
    try {
      await postJSON('/api/setup', { password: a }, { quiet: true });
      qs('#setup-pw').value = ''; qs('#setup-pw2').value = '';
      msg.textContent = '';
      enterApp();
    } catch (err) {
      msg.textContent = err.message || 'Could not set the password.';
    } finally { btn.disabled = false; }
  });

  qs('#btn-logout').addEventListener('click', async () => {
    try { await postJSON('/api/logout', {}, { quiet: true }); } catch { /* ignore */ }
    S.authed = true;               // force showGate to actually tear down
    showGate('login', 'Logged out.');
  });
}

// ===========================================================================
// routing
// ===========================================================================
function currentRoute() {
  const hash = (location.hash || '').replace(/^#\/?/, '').split('?')[0];
  return VIEWS.includes(hash) ? hash : 'dashboard';
}

function applyRoute() {
  const view = currentRoute();
  S.view = view;
  for (const v of VIEWS) {
    const sec = qs(`#view-${v}`);
    if (sec) sec.hidden = v !== view;
  }
  for (const tab of qsa('#tabs .tab')) {
    const on = tab.dataset.view === view;
    tab.classList.toggle('is-active', on);
    if (on) tab.setAttribute('aria-current', 'page'); else tab.removeAttribute('aria-current');
  }
  if (S.authed) onViewEnter(view, false);
}

function onViewEnter(view) {
  if (!S.authed) return;
  if (view === 'console') {
    if (!S.consoleLoaded) { S.consoleLoaded = true; loadConsoleBacklog().catch(() => {}); }
    requestAnimationFrame(() => { if (S.follow) scrollLogToEnd(); });
  }
  if (view === 'console') {
    loadCommands().then(renderCommandRef).catch(() => {});
  }
  if (view === 'maps') loadMaps().catch(() => {});
  if (view === 'bots') loadBots().catch(() => {});
  if (view === 'settings') fillSettings();
  if (view === 'deck') renderDeckView();
  if (view === 'dashboard') {
    if (!S.diag) loadDiag().catch(() => {});
    loadHistory().catch(() => {});
    loadVisitors().catch(() => {});
  }
}

// ===========================================================================
// SSE — one stream for the whole app
// ===========================================================================
function setLink(mode) {
  if (S.linkMode === mode) return;
  S.linkMode = mode;
  const box = qs('#link-state'), text = qs('#link-text');
  if (!box || !text) return;
  box.dataset.mode = mode;
  text.textContent = ({
    live: 'live', polling: 'polling', reconnecting: 'reconnecting…', down: 'offline', init: 'connecting',
  })[mode] || mode;
}

function closeSSE() {
  if (S.sse) { try { S.sse.close(); } catch { /* ignore */ } S.sse = null; }
}

function connectSSE() {
  closeSSE();
  let es;
  try { es = new EventSource('/api/events'); }
  catch { setLink('down'); startPolling(); return; }
  S.sse = es;

  es.addEventListener('open', () => { S.sseRetry = 0; setLink('live'); stopPolling(); });

  es.addEventListener('state', ev => {
    setLink('live'); stopPolling();
    const data = safeParse(ev.data);
    if (data) applyState(data);
  });

  es.addEventListener('console', ev => {
    const data = safeParse(ev.data);
    if (data && typeof data.line === 'string') pushLog(data.line);
  });

  es.addEventListener('task', ev => {
    const data = safeParse(ev.data);
    if (data) onTask(data);
  });


  es.addEventListener('error', () => {
    if (!S.authed) return;
    setLink('reconnecting');
    startPolling();
    if (es.readyState === 2 /* CLOSED */) {
      const delay = Math.min(30000, 1000 * 2 ** Math.min(S.sseRetry++, 5));
      setTimeout(() => { if (S.authed && S.sse === es) connectSSE(); }, delay);
    }
  });
}

function safeParse(txt) {
  try { return JSON.parse(txt); } catch { return null; }
}

function startPolling() {
  if (S.pollTimer || !S.authed) return;
  S.pollTimer = setInterval(pollState, POLL_MS);
  pollState();
}

function stopPolling() {
  if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; }
}

async function pollState() {
  if (!S.authed) { stopPolling(); return; }
  try {
    const data = await getJSON('/api/state', { quiet: true });
    applyState(data);
    if (S.linkMode !== 'live') setLink('polling');
  } catch (err) {
    if (err.status !== 401) setLink('down');
  }
}

// ===========================================================================
// state fan-out
// ===========================================================================
function applyState(st) {
  if (!st || typeof st !== 'object') return;
  S.state = st;
  if (st.hostname) S.hostname = st.hostname;
  if (Array.isArray(st.tasks)) {
    // /api/state is authoritative, but keep very recent locally-known tasks so a
    // just-started job does not blink out before the backend reports it.
    const now = Date.now();
    const merged = new Map();
    for (const [k, v] of S.tasks) if (v && now - num(v._seen, 0) < 20000) merged.set(k, v);
    for (const t of st.tasks) if (t && t.key) merged.set(t.key, { ...t, _seen: now });
    S.tasks = merged;
  }
  renderTop();
  renderDashboard();
  renderTasks();
  renderDeckView();
  const foot = qs('#foot-ts');
  if (foot) foot.textContent = `updated ${fmtClock(st.ts)}`;
}

function renderTop() {
  const st = S.state || {};
  const online = st.online === true;
  const running = dig(st, 'unit.running', null);
  qs('#top-hostname').textContent = st.hostname || S.hostname || 'HL2:DM server';
  const bits = [];
  if (st.map) bits.push(st.map);
  bits.push(`${int(st.player_count, 0)}/${int(st.max_players, 0)} players`);
  if (int(st.bots, 0)) bits.push(`${int(st.bots)} bots`);
  qs('#top-sub').textContent = bits.join(' · ');

  const pill = qs('#pill-state');
  pill.classList.remove('pill-good', 'pill-bad', 'pill-warn', 'pill-unknown');
  if (online) { pill.textContent = 'ONLINE'; pill.classList.add('pill-good'); }
  else if (running) { pill.textContent = 'STARTING'; pill.classList.add('pill-warn'); }
  else { pill.textContent = 'OFFLINE'; pill.classList.add('pill-bad'); }
}

function renderDashboard() {
  const st = S.state || {};
  const unit = st.unit || {};
  const online = st.online === true;

  qs('#d-ts').textContent = st.ts ? fmtClock(st.ts) : '—';

  const big = qs('#d-state');
  big.textContent = online ? 'ONLINE' : (unit.running ? 'STARTING' : 'OFFLINE');
  big.className = 'bigstate ' + (online ? 'is-good' : unit.running ? 'is-warn' : 'is-bad');

  const sub = [unit.active || '—'];
  if (unit.sub) sub.push(`(${unit.sub})`);
  if (unit.result && unit.result !== 'success') sub.push(`result=${unit.result}`);
  qs('#d-substate').textContent = sub.join(' ');

  qs('#d-pid').textContent = unit.pid ? String(unit.pid) : '—';
  const startedMs = epochMs(unit.started_at);
  qs('#d-uptime').textContent = (startedMs && (unit.running || online))
    ? fmtDur((Date.now() - startedMs) / 1000) : '—';
  qs('#d-restarts').textContent = unit.restarts === undefined || unit.restarts === null ? '—' : String(unit.restarts);
  qs('#d-unit').textContent = unit.unit || '—';

  const auto = qs('#chk-autostart');
  // unit.autostart is the boolean; unit.enabled is systemd's UnitFileState string.
  if (document.activeElement !== auto) {
    auto.checked = unit.autostart === true || unit.enabled === 'enabled';
  }

  qs('#btn-start').disabled = !!unit.running;
  qs('#btn-stop').disabled = unit.running === false;

  qs('#d-map').textContent = st.map || '—';
  qs('#d-players').textContent = `${int(st.player_count, 0)} / ${int(st.max_players, 0)}`;
  qs('#d-humans').textContent = st.humans === undefined || st.humans === null ? '—' : String(st.humans);
  qs('#d-bots').textContent = st.bots === undefined || st.bots === null ? '—' : String(st.bots);
  setFlag(qs('#d-vac'), st.vac, 'secured', 'insecure');
  setFlag(qs('#d-public'), st.public, 'public', 'LAN only');
  const tvOn = dig(st, 'sourcetv.enabled', null);
  const tvEl = qs('#d-tv');
  if (tvOn === true) {
    tvEl.textContent = `on :${dig(st, 'sourcetv.port', '?')}`;
    tvEl.className = 'tile-v is-good';
  } else {
    tvEl.textContent = tvOn === false ? 'off' : '—';
    tvEl.className = 'tile-v dim';
  }
  qs('#d-subs').textContent = st.subscribers === undefined || st.subscribers === null ? '—' : String(st.subscribers);

  const err = qs('#srv-error');
  if (st.error) { err.hidden = false; err.textContent = String(st.error); }
  else err.hidden = true;

  // connect strings
  const game = dig(st, 'connect.game', '');
  const tv = dig(st, 'connect.tv', '');
  qs('#connect-game').textContent = game ? `connect ${game}` : '—';
  qs('#connect-tv').textContent = tv ? `connect ${tv}` : (tvOn === false ? 'SourceTV disabled' : '—');

  renderPlayers(st.players);
  renderDeckHealth(st.deck);
  renderFastdl(st.fastdl);
}

function setFlag(el, value, onText, offText) {
  if (!el) return;
  // Accept numbers as well as booleans: A2S reports vac and visibility as 0/1, so a
  // strict === true test left those tiles permanently showing a dash.
  const known = value === true || value === false || value === 0 || value === 1;
  const on = value === true || value === 1;
  if (!known) { el.textContent = '—'; el.className = 'tile-v dim'; return; }
  el.textContent = on ? onText : offText;
  el.className = on ? 'tile-v is-good' : 'tile-v is-warn';
}

function renderPlayers(players) {
  const body = qs('#players-tbody');
  const list = Array.isArray(players) ? players : [];
  clear(body);
  qs('#players-count').textContent = `${list.length} connected`;
  qs('#players-empty').hidden = list.length > 0;
  for (const p of list) {
    const tr = h('tr', null, [
      h('td', { class: 'col-num mono dim', text: p && p.index !== undefined && p.index !== null ? String(p.index) : '—' }),
      h('td', { class: 'p-name' }, h('span', { text: (p && p.name) ? String(p.name) : '(unnamed)' })),
      h('td', { class: 'col-num mono', text: p && p.score !== undefined && p.score !== null ? String(p.score) : '—' }),
      h('td', { class: 'col-num mono', text: fmtDur(p && p.duration) }),
    ]);
    body.append(tr);
  }
}

function tempClass(c) { return c >= 85 ? 'chip-bad' : c >= 72 ? 'chip-warn' : 'chip-ok'; }

function renderTempChips(container, temps) {
  if (!container) return;
  clear(container);
  const entries = temps && typeof temps === 'object' ? Object.entries(temps) : [];
  if (!entries.length) { container.append(h('span', { class: 'dim', text: 'no sensors' })); return; }
  for (const [name, value] of entries) {
    const c = num(value, NaN);
    const chip = h('span', { class: `chip ${Number.isFinite(c) ? tempClass(c) : ''}` }, [
      h('span', { class: 'chip-k', text: name }),
      h('span', { class: 'chip-v mono', text: Number.isFinite(c) ? `${c.toFixed(1)}°C` : '—' }),
    ]);
    container.append(chip);
  }
}

function setBar(el, percent) {
  if (!el) return;
  const p = Math.max(0, Math.min(100, num(percent, 0)));
  el.style.width = `${p}%`;
  el.className = p >= 92 ? 'is-bad' : p >= 78 ? 'is-warn' : '';
  const bar = el.parentElement;
  if (bar) {
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', '100');
    bar.setAttribute('aria-valuenow', String(Math.round(p)));
  }
}

function netSummary(net) {
  if (!net || typeof net !== 'object') return '—';
  const parts = Object.entries(net).map(([iface, info]) => {
    const state = dig(info, 'state', '?');
    const speed = dig(info, 'speed_mbit', null);
    return `${iface} ${state}${speed ? ` @ ${speed} Mbit` : ''}`;
  });
  return parts.length ? parts.join(' · ') : '—';
}

function renderDeckHealth(deck) {
  const d = deck || {};
  const load = Array.isArray(d.loadavg) ? d.loadavg : [];
  qs('#dh-load').textContent = load.length ? load.map(x => num(x, 0).toFixed(2)).join('  ') : '—';

  const mem = d.mem || {};
  qs('#dh-mem').textContent = mem.total
    ? `${fmtBytes(num(mem.total) - num(mem.available))} / ${fmtBytes(mem.total)} · ${num(mem.used_percent, 0).toFixed(0)}%`
    : '—';
  setBar(qs('#dh-mem-bar'), mem.used_percent);

  const disk = d.disk || {};
  qs('#dh-disk').textContent = disk.total
    ? `${fmtBytes(disk.free)} free of ${fmtBytes(disk.total)} · ${num(disk.used_percent, 0).toFixed(0)}% used`
    : '—';
  setBar(qs('#dh-disk-bar'), disk.used_percent);

  qs('#dh-net').textContent = netSummary(d.net);
  qs('#dh-uptime').textContent = d.uptime_s === undefined || d.uptime_s === null ? '—' : fmtDur(d.uptime_s);

  const b = d.brightness || {};
  qs('#dh-bright').textContent = b.available
    ? `${num(b.percent, 0).toFixed(0)}%${b.writable === false ? ' (read-only)' : ''}`
    : 'not available';

  renderTempChips(qs('#dh-temps'), d.temps);
}

function renderFastdl(fd) {
  const f = fd || {};
  const url = qs('#fd-url');
  if (url) {
    const c = S.config || {};
    url.textContent = c.fastdl_enabled === false
      ? 'FastDL is off — internet players cannot download custom maps.'
      : `sv_downloadurl http://${c.public_host || '?'}:${c.fastdl_port || 27080}/hl2mp`;
  }
  qs('#fd-req').textContent = fmtNum(f.requests);
  qs('#fd-bytes').textContent = fmtBytes(f.bytes_sent);
  qs('#fd-denied').textContent = fmtNum(f.denied);

  const top = qs('#fd-top');
  clear(top);
  const tops = Array.isArray(f.top) ? f.top : [];
  if (!tops.length) top.append(h('li', { class: 'dim', text: 'no requests yet' }));
  for (const t of tops.slice(0, 8)) {
    top.append(h('li', null, [
      h('span', { class: 'li-k', text: String(dig(t, 'path', '?')) }),
      h('span', { class: 'li-v', text: fmtNum(dig(t, 'count', 0)) }),
    ]));
  }

  const recent = qs('#fd-recent');
  clear(recent);
  const rows = Array.isArray(f.recent) ? f.recent : [];
  if (!rows.length) {
    recent.append(h('tr', null, h('td', { colspan: '4', class: 'dim', text: 'nothing downloaded yet' })));
  }
  for (const r of rows.slice(0, 25)) {
    const status = int(dig(r, 'status', 0), 0);
    recent.append(h('tr', null, [
      h('td', { class: 'mono trunc', title: String(dig(r, 'path', '')) , text: String(dig(r, 'path', '—')) }),
      h('td', { class: 'col-num mono', text: fmtBytes(dig(r, 'bytes', null)) }),
      h('td', { class: 'mono dim', text: String(dig(r, 'client', '—')) }),
      h('td', { class: `col-num mono ${status >= 400 ? 'is-bad' : status >= 300 ? 'is-warn' : 'is-good'}`, text: status || '—' }),
    ]));
  }
}

// ===========================================================================
// diagnostics
// ===========================================================================
async function loadDiag() {
  const list = qs('#diag-list');
  try {
    const r = await getJSON('/api/diag', { quiet: true });
    S.diag = r;
    clear(list);
    const checks = Array.isArray(r.checks) ? r.checks : [];
    if (!checks.length) list.append(h('li', { class: 'dim', text: 'no checks reported' }));
    for (const c of checks) {
      const ok = dig(c, 'ok', null) === true;
      const li = h('li', { class: ok ? 'diag-ok' : 'diag-bad' }, [
        h('span', { class: 'diag-mark', 'aria-hidden': 'true', text: ok ? '✔' : '✖' }),
        h('span', { class: 'diag-body' }, [
          h('strong', { text: String(dig(c, 'name', 'check')) }),
          h('span', { class: 'sr-only', text: ok ? ' passed. ' : ' failed. ' }),
          dig(c, 'detail', null) ? h('span', { class: 'diag-detail mono', text: String(c.detail) }) : null,
          (!ok && dig(c, 'hint', null)) ? h('span', { class: 'diag-hint', text: String(c.hint) }) : null,
        ]),
      ]);
      list.append(li);
    }
    const paths = [];
    if (r.server_dir) paths.push(`server: ${r.server_dir}`);
    if (r.panel_dir) paths.push(`panel: ${r.panel_dir}`);
    qs('#diag-paths').textContent = paths.join('   ');
  } catch (err) {
    if (err.status === 401) return;
    clear(list);
    list.append(h('li', { class: 'dim', text: `checks unavailable: ${err.message}` }));
  }
}

// ===========================================================================
// server control
// ===========================================================================
function wireDashboard() {
  const act = async (path, label, btn) => {
    btn.disabled = true;
    try {
      const r = await postJSON(path, {});
      toast(`${label}: ${dig(r, 'unit.active', 'ok')} ${dig(r, 'unit.sub', '')}`.trim(), 'ok', 4000);
      if (r && r.unit) applyState({ ...(S.state || {}), unit: r.unit });
    } catch { /* toast already shown */ }
    finally { btn.disabled = false; }
  };
  qs('#btn-start').addEventListener('click', ev => act('/api/server/start', 'start', ev.currentTarget));
  qs('#btn-restart').addEventListener('click', ev => act('/api/server/restart', 'restart', ev.currentTarget));
  qs('#btn-toggle').addEventListener('click', ev => act('/api/server/toggle', 'toggle', ev.currentTarget));
  qs('#btn-stop').addEventListener('click', ev => {
    const n = int(dig(S.state, 'humans', 0), 0);
    if (n > 0 && !confirm(`${n} human player${n === 1 ? '' : 's'} connected. Stop the server anyway?`)) return;
    act('/api/server/stop', 'stop', ev.currentTarget);
  });

  qs('#chk-autostart').addEventListener('change', async ev => {
    const el = ev.currentTarget;
    const want = el.checked;
    el.disabled = true;
    try {
      const r = await postJSON('/api/server/enable', { enabled: want });
      toast(`Autostart ${want ? 'enabled' : 'disabled'}`, 'ok', 3000);
      if (r && r.unit) applyState({ ...(S.state || {}), unit: r.unit });
    } catch { el.checked = !want; }
    finally { el.disabled = false; }
  });

  qs('#copy-game').addEventListener('click', () => copyFrom('#connect-game', 'game address'));
  qs('#copy-tv').addEventListener('click', () => copyFrom('#connect-tv', 'SourceTV address'));
  qs('#btn-diag').addEventListener('click', ev => {
    ev.currentTarget.disabled = true;
    loadDiag().finally(() => { ev.currentTarget.disabled = false; });
  });
}

async function copyFrom(sel, label) {
  const node = qs(sel);
  const text = node ? node.textContent.trim() : '';
  if (!text || text === '—') { toast('Nothing to copy yet.', 'warn', 3000); return; }
  if (await copyText(text)) toast(`Copied ${label}`, 'ok', 2500);
  else {
    selectNode(node);
    toast('Clipboard blocked over plain HTTP — the text is selected, press Ctrl+C.', 'warn', 7000);
  }
}

async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall through */ }
  try {
    const ta = h('textarea', { class: 'offscreen', readonly: true });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    const ok = document.execCommand('copy');
    ta.remove();
    return !!ok;
  } catch { return false; }
}

function selectNode(node) {
  try {
    const range = document.createRange();
    range.selectNodeContents(node);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    node.focus({ preventScroll: true });
  } catch { /* ignore */ }
}

// ===========================================================================
// console + rcon
// ===========================================================================
function logNode() { return qs('#log'); }

function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 40; }

function scrollLogToEnd() {
  const el = logNode();
  if (el) el.scrollTop = el.scrollHeight;
}

function lineClass(line) {
  const l = line.toLowerCase();
  if (l.startsWith('rcon>')) return 'l-cmd';
  if (l.includes('error') || l.includes('failed') || l.includes('fatal')) return 'l-err';
  if (l.includes('warning') || l.includes('warn')) return 'l-warn';
  if (l.includes('connected') || l.includes('entered the game') || l.includes('disconnect')) return 'l-conn';
  return '';
}

function pushLog(line, cls) {
  const el = logNode();
  if (!el) return;
  const text = String(line).replace(/\r?\n$/, '');
  const row = h('div', { class: `l ${cls || lineClass(text)}`.trim(), text });
  el.append(row);
  S.logLines++;
  while (S.logLines > LOG_MAX && el.firstChild) { el.firstChild.remove(); S.logLines--; }
  qs('#log-count').textContent = `${S.logLines} line${S.logLines === 1 ? '' : 's'}`;
  if (S.follow) scrollLogToEnd();
}

async function loadConsoleBacklog() {
  try {
    const r = await getJSON('/api/console?lines=200', { quiet: true });
    const lines = Array.isArray(r.lines) ? r.lines : [];
    for (const l of lines) pushLog(l);
    if (!lines.length) pushLog('(no console output buffered yet)', 'l-meta');
    scrollLogToEnd();
  } catch (err) {
    if (err.status !== 401) pushLog(`(console backlog unavailable: ${err.message})`, 'l-meta');
  }
}

function setFollow(on) {
  S.follow = on;
  qs('#chk-follow').checked = on;
  qs('#log-jump').hidden = on;
  if (on) scrollLogToEnd();
}

function wireConsole() {
  const el = logNode();

  el.addEventListener('scroll', () => {
    if (nearBottom(el)) { if (!S.follow) setFollow(true); }
    else if (S.follow) setFollow(false);
  }, { passive: true });

  qs('#log-jump').addEventListener('click', () => setFollow(true));
  qs('#chk-follow').addEventListener('change', ev => setFollow(ev.currentTarget.checked));
  qs('#chk-wrap').addEventListener('change', ev => el.classList.toggle('wrap', ev.currentTarget.checked));
  qs('#btn-clear-log').addEventListener('click', () => {
    clear(el); S.logLines = 0; qs('#log-count').textContent = '0 lines';
  });

  const quick = qs('#quick-cmds');
  for (const cmd of QUICK_CMDS) {
    const b = h('button', { class: 'btn btn-sm btn-ghost mono', type: 'button', text: cmd });
    b.addEventListener('click', () => runRcon(cmd, false));
    quick.append(b);
  }

  try {
    const stored = JSON.parse(localStorage.getItem(HIST_KEY) || '[]');
    if (Array.isArray(stored)) S.history = stored.filter(x => typeof x === 'string').slice(0, 60);
  } catch { /* ignore */ }

  const input = qs('#rcon-input');
  qs('#rcon-form').addEventListener('submit', ev => {
    ev.preventDefault();
    const cmd = input.value.trim();
    if (!cmd) return;
    input.value = '';
    S.histIdx = -1;
    runRcon(cmd, true);
  });

  input.addEventListener('keydown', ev => {
    if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (!S.history.length) return;
      if (S.histIdx === -1) S.histDraft = input.value;
      S.histIdx = Math.min(S.histIdx + 1, S.history.length - 1);
      input.value = S.history[S.histIdx] || '';
      input.setSelectionRange(input.value.length, input.value.length);
    } else if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      if (S.histIdx <= 0) { S.histIdx = -1; input.value = S.histDraft || ''; return; }
      S.histIdx -= 1;
      input.value = S.history[S.histIdx] || '';
      input.setSelectionRange(input.value.length, input.value.length);
    } else if (ev.key === 'Escape') {
      input.value = ''; S.histIdx = -1;
    }
  });
}

function rememberCmd(cmd) {
  if (S.history[0] === cmd) return;
  S.history.unshift(cmd);
  S.history = S.history.slice(0, 60);
  try { localStorage.setItem(HIST_KEY, JSON.stringify(S.history)); } catch { /* ignore */ }
}

async function runRcon(cmd, remember) {
  if (remember) rememberCmd(cmd);
  if (S.view !== 'console') location.hash = '#/console';
  pushLog(`rcon> ${cmd}`, 'l-cmd');
  const btn = qs('#rcon-send');
  btn.disabled = true;
  try {
    const r = await postJSON('/api/rcon', { cmd }, { quiet: true });
    const out = typeof r.output === 'string' ? r.output : '';
    if (!out.trim()) pushLog('(no output)', 'l-meta');
    else for (const line of out.replace(/\s+$/, '').split('\n')) pushLog(line, 'l-out');
  } catch (err) {
    if (err.status === 401) return;
    const why = err.status === 503 ? 'server is not running'
      : err.status === 403 ? 'rcon password rejected — check Settings → Security'
      : err.message;
    pushLog(`(rcon failed: ${why})`, 'l-err');
    toast(`RCON failed: ${why}`, 'error');
  } finally { btn.disabled = false; }
}

// ===========================================================================
// tasks (nav generation etc.)
// ===========================================================================
function onTask(task) {
  if (!task || !task.key) return;
  const prev = S.tasks.get(task.key);
  S.tasks.set(task.key, { ...task, _seen: Date.now() });
  if (task.state && task.state !== 'running' && (!prev || prev.state === 'running')) {
    const label = task.label || task.key;
    if (task.state === 'error') toast(`${label} failed: ${task.message || 'unknown error'}`, 'error', 9000);
    else toast(`${label} finished${task.message ? ` — ${task.message}` : ''}`, 'ok', 5000);
    setTimeout(() => { loadMaps().catch(() => {}); }, 300);
    setTimeout(() => { S.tasks.delete(task.key); renderTasks(); }, 12000);
  }
  renderTasks();
}

function renderTasks() {
  const strip = qs('#tasks-strip');
  if (!strip) return;
  const all = Array.from(S.tasks.values()).filter(Boolean);
  const running = all.filter(t => t.state === 'running');
  const now = Date.now();
  const recent = all.filter(t => {
    if (!t.state || t.state === 'running') return false;
    const done = epochMs(t.finished) || num(t._seen, 0);
    return done ? (now - done) < 60000 : false;
  });
  const show = running.length ? running : recent.slice(-1);
  if (!show.length) { clear(strip); strip.hidden = true; return; }

  clear(strip);
  strip.hidden = false;
  for (const t of show) {
    const row = h('div', { class: `task task-${t.state}` }, [
      h('span', { class: 'task-spin', 'aria-hidden': 'true', text: t.state === 'running' ? '⟳' : t.state === 'error' ? '✖' : '✔' }),
      h('span', { class: 'task-label', text: String(t.label || t.key) }),
      t.message ? h('span', { class: 'task-msg mono dim', text: String(t.message) }) : null,
    ]);
    strip.append(row);
  }
}

// ===========================================================================
// maps
// ===========================================================================
async function loadMaps() {
  try {
    const r = await getJSON('/api/maps', { quiet: true });
    S.maps = Array.isArray(r.maps) ? r.maps : [];
    S.mapcycle = Array.isArray(r.mapcycle) ? r.mapcycle.slice() : [];
    S.mapcycleIsDefault = r.mapcycle_is_default === true;
    if (!S.cycleDirty) S.cycleDraft = S.mapcycle.slice();
    renderMaps();
    renderCycle();
  } catch (err) {
    if (err.status !== 401) toast(`Could not load maps: ${err.message}`, 'error');
  }
}

function mapsSorted() {
  const { key, dir } = S.mapsSort;
  const arr = S.maps.slice();
  arr.sort((a, b) => {
    let x, y;
    if (key === 'size') { x = num(a.size); y = num(b.size); }
    else if (key === 'mtime') { x = num(epochMs(a.mtime)); y = num(epochMs(b.mtime)); }
    else if (key === 'bots') { x = a.has_waypoints ? 1 : 0; y = b.has_waypoints ? 1 : 0; }
    else { x = String(a.name || '').toLowerCase(); y = String(b.name || '').toLowerCase(); }
    if (x < y) return -1 * dir;
    if (x > y) return 1 * dir;
    return String(a.name || '').localeCompare(String(b.name || ''));
  });
  return arr;
}

function renderMaps() {
  const body = qs('#maps-tbody');
  if (!body) return;
  const filter = (qs('#maps-filter').value || '').trim().toLowerCase();
  const hideStock = qs('#chk-hidestock').checked;
  const draft = S.cycleDraft || S.mapcycle || [];
  const current = dig(S.state, 'map', '');

  clear(body);
  let shown = 0;
  for (const m of mapsSorted()) {
    const name = String(dig(m, 'name', ''));
    if (!name) continue;
    if (filter && !name.toLowerCase().includes(filter)) continue;
    if (hideStock && m.stock) continue;
    shown++;
    body.append(mapRow(m, name, draft, current));
  }
  qs('#maps-empty').hidden = shown > 0;

  const total = S.maps.length;
  const noWp = S.maps.filter(m => !m.has_waypoints).length;
  const badPack = S.maps.filter(m => !m.has_bz2 || m.bz2_stale).length;
  qs('#maps-summary').textContent =
    `${total} maps · ${noWp} without waypoints · ${badPack} pack${badPack === 1 ? '' : 's'} missing/stale · ${draft.length} in cycle`;

  for (const th of qsa('.th-sort')) {
    const on = th.dataset.sort === S.mapsSort.key;
    th.classList.toggle('is-sorted', on);
    th.setAttribute('aria-label', `Sort by ${th.textContent}`);
    const parent = th.closest('th');
    if (parent) parent.setAttribute('aria-sort', on ? (S.mapsSort.dir === 1 ? 'ascending' : 'descending') : 'none');
  }
  refreshCycleAddOptions();
}

function mapRow(m, name, draft, current) {
  const inCycle = draft.includes(name);
  const isCurrent = current && name === current;
  // bots (waypoint) cell — advisory: Botrix auto-generates a graph for maps it lacks.
  let botsCell;
  if (m.has_waypoints) botsCell = h('span', { class: 'badge badge-ok', text: 'waypointed' });
  else botsCell = h('span', { class: 'badge badge-dim', title: 'Botrix will auto-generate a waypoint graph on load', text: 'auto on load' });

  // pack cell
  let packCell;
  if (m.bz2_pending) packCell = h('span', { class: 'badge badge-run', text: 'packing…' });
  else if (!m.has_bz2) packCell = h('span', { class: 'badge badge-warn', title: 'Internet clients will download the raw .bsp — much slower', text: 'no pack' });
  else if (m.bz2_stale) packCell = h('span', { class: 'badge badge-warn', title: 'The .bsp is newer than the .bsp.bz2 — repack it', text: `stale · ${fmtBytes(m.bz2_size)}` });
  else packCell = h('span', { class: 'badge badge-ok', text: `pack ok · ${fmtBytes(m.bz2_size)}` });

  const cycleBox = h('input', { type: 'checkbox', 'aria-label': `Include ${name} in the mapcycle` });
  cycleBox.checked = inCycle;
  cycleBox.addEventListener('change', () => toggleCycle(name, cycleBox.checked));

  const btnPlay = h('button', { class: 'btn btn-xs', type: 'button', text: 'Play now' });
  btnPlay.disabled = dig(S.state, 'online', false) !== true;
  btnPlay.title = btnPlay.disabled ? 'Server must be online to change level' : `changelevel ${name}`;
  btnPlay.addEventListener('click', () => changeLevel(name, btnPlay));

  const btnPack = h('button', { class: 'btn btn-xs', type: 'button', text: 'Pack' });
  btnPack.disabled = !!m.bz2_pending;
  btnPack.addEventListener('click', () => packMap(name, btnPack));

  const btnDel = h('button', { class: 'btn btn-xs btn-bad', type: 'button', text: 'Delete' });
  if (m.stock) { btnDel.disabled = true; btnDel.title = 'Stock maps cannot be deleted'; }
  btnDel.addEventListener('click', () => deleteMap(name, btnDel));

  return h('tr', { class: isCurrent ? 'is-current' : '' }, [
    h('td', null, [
      h('span', { class: 'm-name mono', text: name }),
      m.stock ? h('span', { class: 'badge badge-dim', text: 'stock' }) : null,
      isCurrent ? h('span', { class: 'badge badge-live', text: 'live now' }) : null,
    ]),
    h('td', { class: 'col-num mono', text: fmtBytes(m.size) }),
    h('td', null, botsCell),
    h('td', null, packCell),
    h('td', { class: 'col-num mono dim', text: fmtDate(m.mtime) }),
    h('td', { class: 'col-num' }, cycleBox),
    h('td', null, h('div', { class: 'row-actions' }, [btnPlay, btnPack, btnDel])),
  ]);
}

async function changeLevel(name, btn) {
  if (!confirm(`Change the level to ${name} now? Everyone on the server reloads.`)) return;
  btn.disabled = true;
  try {
    const r = await postJSON('/api/maps/changelevel', { name });
    toast(`Changing level to ${r.map || name}`, 'ok', 4000);
  } catch { /* toasted */ }
  finally { btn.disabled = false; }
}

async function packMap(name, btn) {
  btn.disabled = true;
  try {
    const r = await postJSON('/api/maps/compress', { name });
    const queued = Array.isArray(r.queued) ? r.queued : [name];
    toast(`Packing ${queued.join(', ')} for FastDL`, 'ok', 4000);
    setTimeout(() => loadMaps().catch(() => {}), 800);
  } catch { btn.disabled = false; }
}

async function deleteMap(name, btn) {
  if (!confirm(`Delete ${name}? This removes the .bsp and its FastDL pack from the Deck.`)) return;
  btn.disabled = true;
  try {
    const r = await request('DELETE', `/api/maps/${encodeURIComponent(name)}`);
    toast(`Removed ${(Array.isArray(r.removed) ? r.removed : [name]).join(', ')}`, 'ok', 5000);
    await loadMaps();
  } catch { btn.disabled = false; }
}

function wireMapsToolbar() {
  qs('#maps-filter').addEventListener('input', renderMaps);
  qs('#chk-hidestock').addEventListener('change', renderMaps);
  qs('#btn-maps-refresh').addEventListener('click', ev => {
    ev.currentTarget.disabled = true;
    loadMaps().finally(() => { ev.currentTarget.disabled = false; });
  });

  for (const th of qsa('.th-sort')) {
    th.addEventListener('click', () => {
      const key = th.dataset.sort;
      if (S.mapsSort.key === key) S.mapsSort.dir *= -1;
      else S.mapsSort = { key, dir: key === 'name' ? 1 : -1 };
      renderMaps();
    });
  }

  qs('#btn-pack-all').addEventListener('click', async ev => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      const r = await postJSON('/api/maps/compress', {});
      const queued = Array.isArray(r.queued) ? r.queued : [];
      toast(queued.length ? `Packing ${queued.length} map(s) for FastDL` : 'All FastDL packs are already current.', 'ok', 5000);
      setTimeout(() => loadMaps().catch(() => {}), 1000);
    } catch { /* toasted */ }
    finally { btn.disabled = false; }
  });
}

// ---------------------------------------------------------------- mapcycle
function markCycleDirty() {
  const same = JSON.stringify(S.cycleDraft) === JSON.stringify(S.mapcycle);
  S.cycleDirty = !same;
  qs('#cycle-dirty').hidden = same;
  renderCycle();
  renderMaps();
}

function toggleCycle(name, want) {
  if (!S.cycleDraft) S.cycleDraft = (S.mapcycle || []).slice();
  const idx = S.cycleDraft.indexOf(name);
  if (want && idx === -1) S.cycleDraft.push(name);
  if (!want && idx !== -1) S.cycleDraft.splice(idx, 1);
  markCycleDirty();
}

function moveCycle(idx, delta) {
  const list = S.cycleDraft;
  if (!list) return;
  const to = idx + delta;
  if (to < 0 || to >= list.length) return;
  const [item] = list.splice(idx, 1);
  list.splice(to, 0, item);
  markCycleDirty();
  const buttons = qsa('#cycle-list .cy-move');
  const target = buttons.find(b => int(b.dataset.idx, -1) === to && b.dataset.dir === String(delta));
  if (target) target.focus();
}

function renderCycle() {
  const list = qs('#cycle-list');
  if (!list) return;
  const draft = S.cycleDraft || [];
  clear(list);
  qs('#cycle-count').textContent = `${draft.length} map${draft.length === 1 ? '' : 's'}`;
  if (!draft.length) {
    // An empty *configured* cycle is not an empty rotation: the server falls back to
    // every installed map. Saying "empty" here would be simply wrong.
    list.append(h('li', {
      class: 'dim',
      text: S.mapcycleIsDefault
        ? 'No custom order set — the server rotates through every installed map.'
        : 'Empty cycle — the server will just stay on its current map.',
    }));
  }
  draft.forEach((name, i) => {
    const known = S.maps.find(m => m.name === name);
    const up = h('button', { class: 'btn btn-xs cy-move', type: 'button', dataset: { idx: String(i), dir: '-1' }, 'aria-label': `Move ${name} up`, text: '↑' });
    const down = h('button', { class: 'btn btn-xs cy-move', type: 'button', dataset: { idx: String(i), dir: '1' }, 'aria-label': `Move ${name} down`, text: '↓' });
    const rm = h('button', { class: 'btn btn-xs btn-ghost', type: 'button', 'aria-label': `Remove ${name} from the cycle`, text: '✕' });
    up.disabled = i === 0;
    down.disabled = i === draft.length - 1;
    up.addEventListener('click', () => moveCycle(i, -1));
    down.addEventListener('click', () => moveCycle(i, 1));
    rm.addEventListener('click', () => toggleCycle(name, false));
    list.append(h('li', { class: 'cy' }, [
      h('span', { class: 'cy-n mono dim', text: String(i + 1).padStart(2, '0') }),
      h('span', { class: 'cy-name mono', text: name }),
      !known ? h('span', { class: 'badge badge-bad', title: 'This map is in the cycle but not installed', text: 'missing file' }) : null,
      h('span', { class: 'cy-actions' }, [up, down, rm]),
    ]));
  });
}

function refreshCycleAddOptions() {
  const sel = qs('#cycle-add');
  if (!sel) return;
  const draft = S.cycleDraft || [];
  const prev = sel.value;
  clear(sel);
  const candidates = S.maps.map(m => m.name).filter(n => n && !draft.includes(n)).sort();
  if (!candidates.length) {
    sel.append(h('option', { value: '', text: 'every installed map is already in the cycle' }));
    sel.disabled = true;
    qs('#btn-cycle-add').disabled = true;
    return;
  }
  sel.disabled = false;
  qs('#btn-cycle-add').disabled = false;
  for (const n of candidates) sel.append(h('option', { value: n, text: n }));
  if (candidates.includes(prev)) sel.value = prev;
}

function wireCycle() {
  qs('#btn-cycle-add').addEventListener('click', () => {
    const sel = qs('#cycle-add');
    if (sel.value) toggleCycle(sel.value, true);
  });
  qs('#btn-cycle-reset').addEventListener('click', () => {
    S.cycleDraft = (S.mapcycle || []).slice();
    markCycleDirty();
  });
  qs('#btn-cycle-save').addEventListener('click', async ev => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      const r = await postJSON('/api/mapcycle', { maps: (S.cycleDraft || []).slice() });
      S.mapcycle = Array.isArray(r.mapcycle) ? r.mapcycle.slice() : (S.cycleDraft || []).slice();
      S.cycleDraft = S.mapcycle.slice();
      markCycleDirty();
      toast(`Mapcycle saved — ${S.mapcycle.length} map(s)`, 'ok', 4000);
    } catch { /* toasted */ }
    finally { btn.disabled = false; }
  });
}

// ===========================================================================
// chunked resumable upload
// ===========================================================================
function baseName(path) {
  const n = String(path).split(/[\\/]/).pop();
  return n;
}

function queueFiles(files) {
  const addCycle = qs('#chk-add-cycle').checked;
  const overwrite = qs('#chk-overwrite').checked;
  let added = 0;
  for (const file of files) {
    const name = baseName(file.name);
    if (!/\.bsp$/i.test(name)) { toast(`${name}: not a .bsp file, skipped`, 'warn'); continue; }
    if (S.uploads.some(u => u.name === name && u.state !== 'done' && u.state !== 'error')) {
      toast(`${name} is already queued`, 'warn'); continue;
    }
    S.uploads.push({
      id: `u${Date.now()}${Math.random().toString(36).slice(2, 7)}`,
      file, name, size: file.size, sent: 0, base: 0, t0: 0,
      state: 'queued', message: '', addCycle, overwrite, cancel: false,
    });
    added++;
  }
  if (added) { renderUploads(); runUploadQueue(); }
}

function renderUploads() {
  const list = qs('#uploads');
  if (!list) return;
  clear(list);
  if (!S.uploads.length) {
    list.append(h('li', { class: 'dim', text: 'No uploads yet. Files are sent in 8 MB slices and resume after a drop.' }));
    return;
  }
  for (const u of S.uploads) {
    const pct = u.size > 0 ? Math.min(100, (u.sent / u.size) * 100) : 0;
    const elapsed = u.t0 ? (performance.now() - u.t0) / 1000 : 0;
    const rate = (elapsed > 0.4 && u.sent > u.base) ? (u.sent - u.base) / elapsed : 0;
    const eta = rate > 0 ? (u.size - u.sent) / rate : null;

    const meta = [];
    meta.push(`${fmtBytes(u.sent)} / ${fmtBytes(u.size)}`);
    if (u.state === 'uploading') {
      meta.push(`${pct.toFixed(1)}%`);
      if (rate > 0) meta.push(`${fmtBytes(rate, 1)}/s`);
      if (eta !== null && Number.isFinite(eta)) meta.push(`ETA ${fmtDur(eta)}`);
    }

    const cancel = h('button', { class: 'btn btn-xs btn-ghost', type: 'button', text: (u.state === 'done' || u.state === 'error') ? 'Dismiss' : 'Cancel' });
    cancel.addEventListener('click', () => {
      if (u.state === 'done' || u.state === 'error' || u.state === 'queued') {
        S.uploads = S.uploads.filter(x => x.id !== u.id);
        if (u.state === 'queued') abortUpload(u.name).catch(() => {});
        renderUploads();
      } else {
        u.cancel = true;
        u.message = 'cancelling…';
        renderUploads();
      }
    });

    const retry = (u.state === 'error')
      ? h('button', { class: 'btn btn-xs', type: 'button', text: 'Resume' })
      : null;
    if (retry) retry.addEventListener('click', () => { u.state = 'queued'; u.message = ''; u.cancel = false; renderUploads(); runUploadQueue(); });

    list.append(h('li', { class: `up up-${u.state}` }, [
      h('div', { class: 'up-head' }, [
        h('span', { class: 'up-name mono', text: u.name }),
        h('span', { class: `badge badge-${u.state === 'done' ? 'ok' : u.state === 'error' ? 'bad' : u.state === 'queued' ? 'dim' : 'run'}`, text: u.state }),
        h('span', { class: 'up-meta mono dim', text: meta.join('  ·  ') }),
        h('span', { class: 'up-actions' }, [retry, cancel]),
      ]),
      h('div', {
        class: 'bar', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100',
        'aria-valuenow': String(Math.round(pct)), 'aria-label': `Upload progress for ${u.name}`,
      }, h('i', { class: u.state === 'error' ? 'is-bad' : '', style: `width:${pct.toFixed(2)}%` })),
      u.message ? h('div', { class: `up-msg ${u.state === 'error' ? 'is-bad' : 'dim'}`, text: u.message }) : null,
    ]));
  }
}

async function runUploadQueue() {
  if (S.uploadRunning) return;
  S.uploadRunning = true;
  try {
    for (;;) {
      const next = S.uploads.find(u => u.state === 'queued');
      if (!next) break;
      try {
        await uploadOne(next);
      } catch (err) {
        if (err && err.cancelled) { next.state = 'error'; next.message = 'cancelled'; }
        else { next.state = 'error'; next.message = err && err.message ? err.message : 'upload failed'; }
        renderUploads();
        if (err && err.status === 401) break;
      }
    }
  } finally {
    S.uploadRunning = false;
  }
}

function cancelledError() { const e = new Error('cancelled'); e.cancelled = true; return e; }

async function abortUpload(name) {
  try { await postJSON('/api/maps/upload/abort', { name }, { quiet: true }); } catch { /* ignore */ }
}

async function uploadOne(u) {
  u.state = 'starting'; u.message = ''; renderUploads();

  const begin = await request('POST', '/api/maps/upload/begin', {
    json: { name: u.name, size: u.size, overwrite: !!u.overwrite }, quiet: true,
  }).catch(err => { throw err; });

  let offset = Math.max(0, int(begin && begin.offset, 0));
  u.sent = offset; u.base = offset; u.t0 = performance.now();
  u.state = 'uploading';
  if (offset > 0) u.message = `resuming at ${fmtBytes(offset)}`;
  renderUploads();

  let lastPaint = 0;
  while (offset < u.size) {
    if (u.cancel) { await abortUpload(u.name); throw cancelledError(); }
    const end = Math.min(offset + CHUNK_SIZE, u.size);
    const slice = u.file.slice(offset, end);
    let attempt = 0;

    for (;;) {
      try {
        const url = `/api/maps/upload/chunk?name=${encodeURIComponent(u.name)}&offset=${offset}`;
        const r = await request('PUT', url, { raw: slice, quiet: true });
        const newOffset = int(r && r.offset, end);
        offset = newOffset > 0 ? newOffset : end;
        break;
      } catch (err) {
        if (err.status === 401) throw err;
        if (u.cancel) { await abortUpload(u.name); throw cancelledError(); }
        if (err.status === 409) {
          // Server disagrees about where we are. Re-sync and carry on — but bound it:
          // if the server-side .part has been swept away, every PUT 409s and the resync
          // keeps answering 0, which would re-upload the file forever.
          const sync = await request('GET', `/api/maps/upload/offset?name=${encodeURIComponent(u.name)}`, { quiet: true });
          const synced = Math.max(0, int(sync && sync.offset, 0));
          u.resyncs = (u.resyncs || 0) + 1;
          if (u.resyncs > RESYNC_TRIES || (synced === offset && synced === 0)) {
            throw new Error('the server lost this upload (its partial file is gone) — start it again');
          }
          offset = synced;
          u.message = `re-synced to ${fmtBytes(offset)} after an offset mismatch`;
          u.base = offset; u.t0 = performance.now();
          break;
        }
        attempt++;
        if (attempt > CHUNK_TRIES) throw new Error(`${err.message} (slice at ${fmtBytes(offset)} failed ${CHUNK_TRIES} times)`);
        u.message = `slice at ${fmtBytes(offset)} failed (${err.message}) — retry ${attempt}/${CHUNK_TRIES}`;
        renderUploads();
        await sleep(500 * 2 ** attempt);
      }
    }

    u.sent = Math.min(offset, u.size);
    const now = performance.now();
    if (now - lastPaint > 150) { lastPaint = now; renderUploads(); }
  }

  u.state = 'finishing'; u.message = 'validating BSP header…'; renderUploads();
  const fin = await request('POST', '/api/maps/upload/finish', {
    json: { name: u.name, size: u.size, add_to_cycle: !!u.addCycle }, quiet: true,
  });
  u.state = 'done';
  u.sent = u.size;
  const secs = (performance.now() - u.t0) / 1000;
  u.message = `uploaded ${fmtBytes(fin && fin.size !== undefined ? fin.size : u.size)}`
    + (fin && fin.bsp_version ? ` · BSP v${fin.bsp_version}` : '')
    + ` in ${secs < 10 ? `${secs.toFixed(1)}s` : fmtDur(secs)}`
    + (u.addCycle ? ' · added to mapcycle' : '')

  renderUploads();
  toast(`${u.name} uploaded`, 'ok', 5000);
  await loadMaps().catch(() => {});
}

function wireUpload() {
  const zone = qs('#dropzone');
  const input = qs('#file-input');

  input.addEventListener('change', () => {
    if (input.files && input.files.length) queueFiles(Array.from(input.files));
    input.value = '';
  });
  zone.addEventListener('click', () => input.click());
  zone.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); input.click(); }
  });
  for (const type of ['dragenter', 'dragover']) {
    zone.addEventListener(type, ev => { ev.preventDefault(); zone.classList.add('is-over'); });
  }
  for (const type of ['dragleave', 'dragend']) {
    zone.addEventListener(type, () => zone.classList.remove('is-over'));
  }
  zone.addEventListener('drop', ev => {
    ev.preventDefault();
    zone.classList.remove('is-over');
    const dt = ev.dataTransfer;
    if (!dt) return;
    const files = dt.files && dt.files.length ? Array.from(dt.files)
      : Array.from(dt.items || []).map(i => (i.kind === 'file' ? i.getAsFile() : null)).filter(Boolean);
    if (files.length) queueFiles(files);
  });
  // stop the browser from navigating when a file misses the zone
  window.addEventListener('dragover', ev => ev.preventDefault());
  window.addEventListener('drop', ev => ev.preventDefault());

  window.addEventListener('beforeunload', ev => {
    if (S.uploads.some(u => u.state === 'uploading' || u.state === 'starting' || u.state === 'finishing')) {
      ev.preventDefault(); ev.returnValue = '';
    }
  });

  renderUploads();
}

// ===========================================================================
// bots
// ===========================================================================
const MODE_HINTS = {
  fill: 'Bots top the server up to the quota as a total headcount. Quota 8 with 3 humans means 5 bots; '
      + 'as more humans join, bots leave.',
  match: 'Bots are kept as a ratio against humans. Quota 2 means two bots for every human on the server.',
  normal: 'Exactly this many bots, always, no matter how many humans are playing.',
};

// ===========================================================================
// settings
// ===========================================================================
const REGIONS = [
  [255, '255 — world (no region)'], [0, '0 — US east'], [1, '1 — US west'], [2, '2 — South America'],
  [3, '3 — Europe'], [4, '4 — Asia'], [5, '5 — Australia'], [6, '6 — Middle East'], [7, '7 — Africa'],
];
const ONOFF = [[1, '1 — on'], [0, '0 — off']];

const SETTINGS_GROUPS = [
  {
    id: 'identity', title: 'Identity',
    fields: [
      { k: 'hostname', label: 'Server name', type: 'text', hint: 'Shown in the server browser and in the panel header.' },
      { k: 'public_host', label: 'Public hostname / IP', type: 'text', hint: 'Used to build the connect strings, e.g. your-server.example.com or a bare public IP.' },
      { k: 'sv_contact', label: 'Contact (sv_contact)', type: 'text' },
      { k: 'sv_password', label: 'Server password (sv_password)', type: 'password', hint: 'Set a password players must enter to join — applied immediately, no restart. Leave empty for an open server.' },
      { k: 'motd', label: 'MOTD', type: 'textarea', hint: 'Shown to players when they join.' },
    ],
  },
  {
    id: 'gameplay', title: 'Gameplay',
    fields: [
      { k: 'mp_timelimit', label: 'Time limit (minutes)', type: 'int' },
      { k: 'mp_fraglimit', label: 'Frag limit', type: 'int' },
      {
        k: 'mp_teamplay', label: 'Game mode', type: 'select-int', restart: true,
        options: [[0, '0 — free-for-all deathmatch'], [1, '1 — team deathmatch (Rebels vs Combine)']],
        hint: 'Botrix bots play either mode. Read at map load, so changing it is restart-only; '
            + 'the panel restarts rather than flipping it live under connected players.',
      },
      { k: 'sv_gravity', label: 'Gravity', type: 'int', hint: '600 is the HL2 default; 200 is moon-jump territory.' },
      { k: 'mp_falldamage', label: 'Fall damage', type: 'select-int', options: ONOFF },
      { k: 'mp_weaponstay', label: 'Weapons stay', type: 'select-int', options: ONOFF },
      { k: 'mp_flashlight', label: 'Flashlight allowed', type: 'select-int', options: ONOFF },
      { k: 'mp_footsteps', label: 'Footsteps', type: 'select-int', options: ONOFF },
      { k: 'mp_friendlyfire', label: 'Friendly fire', type: 'select-int', options: ONOFF },
      { k: 'mp_forcerespawn', label: 'Force respawn', type: 'select-int', options: ONOFF },
      { k: 'sv_hl2mp_weapon_respawn_time', label: 'Weapon respawn (s)', type: 'int' },
      { k: 'sv_hl2mp_item_respawn_time', label: 'Item respawn (s)', type: 'int' },
      { k: 'sv_alltalk', label: 'All-talk voice', type: 'select-int', options: [[0, '0 — team only'], [1, '1 — everyone hears everyone'], [2, '2 — everyone, dead included']] },
      { k: 'extra_cvars', label: 'Extra cvars', type: 'textarea', mono: true, hint: 'One cvar per line, appended to server.cfg verbatim. Applied on the next restart.' },
    ],
  },
  {
    id: 'network', title: 'Network & ports',
    fields: [
      { k: 'game_port', label: 'Game port', type: 'int', restart: true },
      { k: 'tv_port', label: 'SourceTV port', type: 'int', restart: true },
      { k: 'fastdl_port', label: 'FastDL port', type: 'int', restart: true, hint: 'The only port that faces the internet.' },
      { k: 'fastdl_bind', label: 'FastDL bind address', type: 'text', restart: true },
      { k: 'panel_port', label: 'Panel port', type: 'int', restart: true, hint: 'Changing this restarts the panel — you will have to reconnect on the new port.' },
      { k: 'panel_bind', label: 'Panel bind address', type: 'text', restart: true },
      { k: 'maxplayers', label: 'Max players', type: 'int', restart: true },
      { k: 'sv_region', label: 'Region (sv_region)', type: 'select-int', options: REGIONS },
    ],
  },
  {
    id: 'sourcetv', title: 'SourceTV',
    note: 'SourceTV is a spectator feed on its own port. Connect a real HL2DM client to the TV address to watch.',
    fields: [
      { k: 'tv_enable', label: 'SourceTV enabled', type: 'bool', restart: true },
      { k: 'tv_name', label: 'TV name', type: 'text' },
      { k: 'tv_title', label: 'TV title', type: 'text' },
      { k: 'tv_delay', label: 'Delay (s)', type: 'int', hint: 'Broadcast delay. 30–90 s stops spectators being used to cheat.' },
      { k: 'tv_maxclients', label: 'Max TV clients', type: 'int' },
      { k: 'tv_password', label: 'TV password', type: 'password' },
      { k: 'tv_autorecord', label: 'Auto-record demos', type: 'bool' },
    ],
  },
  {
    id: 'fastdl', title: 'FastDL',
    note: 'Internet players pull custom maps from here. The .bsp.bz2 pack is what clients actually download, '
        + 'so keep packs current or downloads crawl.',
    fields: [
      { k: 'fastdl_enabled', label: 'FastDL enabled', type: 'bool' },
      { k: 'auto_bz2', label: 'Auto-pack new maps to .bz2', type: 'bool' },
      { k: 'net_maxfilesize', label: 'net_maxfilesize (MB)', type: 'int', hint: 'Upper size limit clients will accept for a single file.' },
    ],
  },
  {
    id: 'public', title: 'Public listing & GSLT',
    note: 'A Game Server Login Token makes the server show up in the public browser under your Steam account. '
        + 'Create one for App ID 320 (Half-Life 2: Deathmatch).',
    link: { href: 'https://steamcommunity.com/dev/managegameservers', text: 'steamcommunity.com/dev/managegameservers' },
    fields: [
      { k: 'public', label: 'List publicly (sv_lan off)', type: 'bool' },
      { k: 'gslt', label: 'GSLT token', type: 'password', mono: true, hint: 'App ID 320. Without a token the server stays unlisted; a token banned for abuse blocks listing too.' },
      {
        k: 'vac_secure', label: 'VAC secured', type: 'bool', restart: true,
        hint: 'Only matters while listed publicly — a private/LAN server is never VAC-secured regardless '
            + 'of this setting. There is no live cvar for it: VAC is controlled by a launch flag '
            + '(-insecure), so flipping this restarts the server. Off lets clients without a working VAC '
            + 'session join (e.g. the known HL2DM client bug where Steam forces the game through Proton '
            + 'and it gets stuck reporting itself as insecure) at the cost of no cheat protection.',
      },
    ],
  },
  {
    id: 'security', title: 'Security & host',
    note: 'This panel is served over plain HTTP with no TLS, and it is not port-forwarded — reach it over the '
        + 'LAN or over ZeroTier only. Only the FastDL port is exposed to the internet. Anyone who can reach '
        + 'this page and knows the password owns the server, so treat the panel password like the rcon password.',
    fields: [
      { k: 'rcon_password', label: 'RCON password', type: 'password', mono: true, hint: 'Used by the panel console and by any remote admin tool.' },
      { k: 'inhibit_sleep', label: 'Inhibit Deck sleep while hosting', type: 'bool' },
    ],
    password: true,
  },
];

function fieldId(group, key) { return `set-${group}-${key}`; }

function buildSettings() {
  const wrap = qs('#settings-groups');
  clear(wrap);

  for (const g of SETTINGS_GROUPS) {
    const form = h('form', { class: 'card', id: `form-${g.id}`, 'aria-labelledby': `h-set-${g.id}` });
    form.append(h('header', { class: 'card-h' }, [
      h('h3', { id: `h-set-${g.id}`, text: g.title }),
      h('span', { class: 'dim mono', id: `dirty-${g.id}` }),
    ]));
    if (g.note) form.append(h('p', { class: 'hint', text: g.note }));
    if (g.link) {
      form.append(h('p', { class: 'hint' }, h('a', {
        href: g.link.href, target: '_blank', rel: 'noopener noreferrer', class: 'mono', text: g.link.text,
      })));
    }

    for (const f of g.fields) {
      const id = fieldId(g.id, f.k);
      const row = h('div', { class: `field field-${f.type}` });
      const labelKids = [
        f.label,
        ' ',
        h('span', { class: 'mono dim key', text: f.k }),
        f.restart ? h('span', { class: 'badge badge-warn', text: 'restart' }) : null,
      ];

      let input;
      if (f.type === 'bool') {
        input = h('input', { type: 'checkbox', id, dataset: { key: f.k, type: f.type } });
        row.append(h('label', { class: 'switch', for: id }, [input, h('span', null, labelKids)]));
      } else {
        if (f.type === 'textarea') input = h('textarea', { id, rows: f.k === 'motd' ? 4 : 5, dataset: { key: f.k, type: f.type }, spellcheck: 'false' });
        else if (f.type === 'select-int') {
          input = h('select', { id, dataset: { key: f.k, type: f.type } });
          for (const [v, text] of (f.options || [])) input.append(h('option', { value: String(v), text }));
        } else {
          input = h('input', {
            id, type: f.type === 'int' ? 'number' : f.type === 'password' ? 'password' : 'text',
            step: f.type === 'int' ? '1' : null, autocomplete: f.type === 'password' ? 'new-password' : 'off',
            spellcheck: 'false', dataset: { key: f.k, type: f.type },
          });
        }
        if (f.mono || f.type === 'textarea') input.classList.add('mono');
        row.append(h('label', { for: id }, labelKids), input);
      }
      if (f.hint) row.append(h('p', { class: 'hint', text: f.hint }));
      form.append(row);
    }

    const status = h('span', { class: 'dim', role: 'status', 'aria-live': 'polite', id: `status-${g.id}` });
    const save = h('button', { class: 'btn btn-primary', type: 'submit', text: 'Save' });
    const reset = h('button', { class: 'btn btn-ghost', type: 'button', text: 'Revert' });
    reset.addEventListener('click', () => fillSettings());
    form.append(h('div', { class: 'ctl-row' }, [save, reset, status]));

    form.addEventListener('submit', ev => { ev.preventDefault(); saveGroup(g, form, save, status); });
    wrap.append(form);

    if (g.password) wrap.append(buildPasswordCard());
  }
}

function buildPasswordCard() {
  const form = h('form', { class: 'card', id: 'form-panelpw', 'aria-labelledby': 'h-set-panelpw' });
  form.append(h('header', { class: 'card-h' }, h('h3', { id: 'h-set-panelpw', text: 'Panel password' })));
  form.append(h('p', { class: 'hint', text: 'Changes the password for this web panel only. Minimum 8 characters. Existing sessions stay logged in.' }));

  const a = h('input', { type: 'password', id: 'pw-new', autocomplete: 'new-password', minlength: '8', required: true, spellcheck: 'false' });
  const b = h('input', { type: 'password', id: 'pw-new2', autocomplete: 'new-password', minlength: '8', required: true, spellcheck: 'false' });
  form.append(h('div', { class: 'field' }, [h('label', { for: 'pw-new', text: 'New panel password' }), a]));
  form.append(h('div', { class: 'field' }, [h('label', { for: 'pw-new2', text: 'Repeat' }), b]));

  const status = h('span', { class: 'dim', role: 'status', 'aria-live': 'polite' });
  const save = h('button', { class: 'btn btn-primary', type: 'submit', text: 'Change password' });
  form.append(h('div', { class: 'ctl-row' }, [save, status]));
  form.append(h('p', { class: 'hint mono dim', id: 'pw-has' }));

  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    if (a.value.length < 8) { status.textContent = 'use at least 8 characters'; return; }
    if (a.value !== b.value) { status.textContent = 'the two entries do not match'; return; }
    save.disabled = true; status.textContent = 'saving…';
    try {
      await postJSON('/api/config', { config: { panel_password: a.value }, apply_live: true });
      a.value = ''; b.value = '';
      status.textContent = 'changed';
      toast('Panel password changed', 'ok', 5000);
      loadConfig().catch(() => {});
    } catch { status.textContent = ''; }
    finally { save.disabled = false; }
  });
  return form;
}

async function loadConfig() {
  try {
    const r = await getJSON('/api/config', { quiet: true });
    S.config = (r && r.config) ? r.config : {};
    fillSettings();
    syncInhibitToggle();
  } catch (err) {
    if (err.status !== 401) toast(`Could not load config: ${err.message}`, 'error');
  }
}

function fillSettings() {
  const c = S.config;
  if (!c) return;
  for (const g of SETTINGS_GROUPS) {
    for (const f of g.fields) {
      const el = qs(`#${fieldId(g.id, f.k)}`);
      if (!el || el === document.activeElement) continue;
      const v = c[f.k];
      if (f.type === 'bool') el.checked = v === true;
      else if (f.type === 'int' || f.type === 'select-int') el.value = (v === null || v === undefined) ? '' : String(int(v, 0));
      else el.value = (v === null || v === undefined) ? '' : String(v);
      el.dataset.orig = f.type === 'bool' ? String(el.checked) : el.value;
    }
  }
  const has = qs('#pw-has');
  if (has) has.textContent = c.has_panel_password === false
    ? 'No panel password is currently set.'
    : 'A panel password is set.';
}

function readField(f, el) {
  if (f.type === 'bool') return el.checked;
  const raw = String(el.value);
  if (f.type === 'int' || f.type === 'select-int') {
    if (raw.trim() === '') return undefined;   // leave untouched
    const n = Number(raw);
    return Number.isFinite(n) ? Math.trunc(n) : undefined;
  }
  return raw;
}

async function saveGroup(g, form, btn, status) {
  const payload = {};
  const changed = [];
  const restartKeys = [];
  for (const f of g.fields) {
    const el = qs(`#${fieldId(g.id, f.k)}`);
    if (!el) continue;
    const val = readField(f, el);
    if (val === undefined) continue;
    payload[f.k] = val;
    const now = f.type === 'bool' ? String(el.checked) : String(el.value);
    if (el.dataset.orig !== undefined && el.dataset.orig !== now) {
      changed.push(f.k);
      if (f.restart) restartKeys.push(f.k);
    }
  }
  if (!Object.keys(payload).length) { status.textContent = 'nothing to save'; return; }

  btn.disabled = true; status.textContent = 'saving…';
  try {
    const r = await postJSON('/api/config', { config: payload, apply_live: true });
    if (r && r.config) S.config = r.config;
    fillSettings();
    const live = Array.isArray(r.applied_live) ? r.applied_live : [];
    // The server reports which of the keys it actually stored need a restart. Trust that
    // over the local `restart:` flags, but union them so neither side can miss one.
    const serverNeeds = Array.isArray(r.needs_restart) ? r.needs_restart : [];
    const needs = Array.from(new Set([...restartKeys, ...serverNeeds]));
    status.textContent = needs.length
      ? `saved — restart required (${needs.join(', ')})`
      : (live.length ? `applied live: ${live.join(', ')}` : 'saved');
    toast(`${g.title} saved`, 'ok', 4000);
    if (needs.length) {
      toast(`Restart the server to apply: ${needs.join(', ')}`, 'warn', 12000);
    }
    if (changed.includes('panel_port') || changed.includes('panel_bind')) {
      toast('The panel itself moves after its service restarts — reconnect on the new address.', 'warn', 15000);
    }
  } catch { status.textContent = ''; }
  finally { btn.disabled = false; }
}

// ===========================================================================
// deck
// ===========================================================================
function renderDeckView() {
  const st = S.state || {};
  const d = st.deck || {};
  const b = d.brightness || {};
  const slider = qs('#dk-bright');
  if (!slider) return;

  const available = b.available === true;
  const writable = b.writable !== false;
  slider.disabled = !available || !writable || S.brightBusy;
  if (document.activeElement !== slider && !S.brightBusy && available) {
    slider.value = String(Math.round(num(b.percent, num(slider.value, 50))));
  }
  qs('#dk-bright-val').textContent = available ? `${Math.round(num(b.percent, num(slider.value, 0)))}%` : 'n/a';
  qs('#dk-bright-note').textContent = !available
    ? 'No backlight control exposed on this device.'
    : !writable
      ? 'The backlight device is read-only for the panel user — cannot change it from here.'
      : `raw ${int(b.raw, 0)} of ${int(b.max, 0)}`;

  const stats = qs('#dk-stats');
  clear(stats);
  const load = Array.isArray(d.loadavg) ? d.loadavg.map(x => num(x, 0).toFixed(2)).join('  ') : '—';
  const rows = [
    ['Load avg', load],
    ['Memory', d.mem && d.mem.total ? `${num(d.mem.used_percent, 0).toFixed(0)}% of ${fmtBytes(d.mem.total)}` : '—'],
    ['Disk', d.disk && d.disk.total ? `${fmtBytes(d.disk.free)} free / ${fmtBytes(d.disk.total)}` : '—'],
    ['Network', netSummary(d.net)],
    ['Deck uptime', d.uptime_s === undefined || d.uptime_s === null ? '—' : fmtDur(d.uptime_s)],
  ];
  for (const [k, v] of rows) { stats.append(h('dt', { text: k }), h('dd', { class: 'mono', text: v })); }
  renderTempChips(qs('#dk-temps'), d.temps);
}

function syncInhibitToggle(explicit) {
  const el = qs('#chk-inhibit');
  if (!el || document.activeElement === el) return;
  const val = explicit !== undefined ? explicit : dig(S.config, 'inhibit_sleep', null);
  if (val !== null) el.checked = val === true;
  const label = qs('#dk-inhibit-state');
  if (label) label.textContent = el.checked ? 'sleep blocked' : 'sleep allowed';
}

function wireDeck() {
  const slider = qs('#dk-bright');
  let pending = null, timer = null;

  const push = async () => {
    timer = null;
    if (pending === null) return;
    const percent = pending; pending = null;
    S.brightBusy = true;
    try {
      const r = await postJSON('/api/deck/brightness', { percent });
      const p = dig(r, 'brightness.percent', percent);
      qs('#dk-bright-val').textContent = `${Math.round(num(p, percent))}%`;
    } catch { /* toasted */ }
    finally {
      S.brightBusy = false;
      if (pending !== null && !timer) timer = setTimeout(push, 120);
    }
  };

  slider.addEventListener('input', () => {
    qs('#dk-bright-val').textContent = `${int(slider.value, 0)}%`;
    pending = Math.max(0, Math.min(100, int(slider.value, 0)));
    if (!timer) timer = setTimeout(push, 220);
  });
  slider.addEventListener('change', () => {
    pending = Math.max(0, Math.min(100, int(slider.value, 0)));
    if (!timer) timer = setTimeout(push, 60);
  });

  qs('#btn-blank').addEventListener('click', async ev => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      await postJSON('/api/deck/display', { on: false });
      toast('Deck screen blanked — the server keeps running.', 'ok', 6000);
    } catch { /* toasted */ }
    finally { btn.disabled = false; }
  });

  qs('#btn-wake').addEventListener('click', async ev => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try { await postJSON('/api/deck/display', { on: true }); toast('Deck screen on', 'ok', 3000); }
    catch { /* toasted */ }
    finally { btn.disabled = false; }
  });

  qs('#chk-inhibit').addEventListener('change', async ev => {
    const el = ev.currentTarget;
    const want = el.checked;
    el.disabled = true;
    try {
      const r = await postJSON('/api/deck/inhibit', { on: want });
      const now = dig(r, 'inhibited', want) === true;
      el.checked = now;
      if (S.config) S.config.inhibit_sleep = now;
      syncInhibitToggle(now);
      toast(now ? 'Sleep inhibited while hosting' : 'Sleep inhibit released — the Deck may suspend', 'ok', 5000);
    } catch { el.checked = !want; }
    finally { el.disabled = false; syncInhibitToggle(); }
  });

  getJSON('/api/deck', { quiet: true }).then(r => {
    if (r && r.deck) applyState({ ...(S.state || {}), deck: r.deck });
    if (r && r.inhibited !== undefined) syncInhibitToggle(r.inhibited === true);
  }).catch(() => {});
}

// ===========================================================================
// boot
// ===========================================================================
function wireTabs() {
  window.addEventListener('hashchange', applyRoute);
  if (!location.hash) history.replaceState(null, '', '#/dashboard');
}

// ===========================================================================
// command reference (Console tab) — data comes from /api/commands, which is
// generated from the build's own cvarlist, so nothing here is guesswork
// ===========================================================================

async function loadCommands() {
  if (S.commands) return S.commands;
  const r = await request('GET', '/api/commands', { quiet: true });
  S.commands = r;
  S.commandsFlat = [];
  for (const cat of (r.categories || [])) {
    for (const c of (cat.commands || [])) S.commandsFlat.push({ ...c, category: cat.title });
  }
  return r;
}

function renderCommandRef() {
  const box = qs('#cmdref');
  if (!box || !S.commands) return;
  const filter = (qs('#cmdref-filter').value || '').trim().toLowerCase();
  const hideCheat = qs('#cmdref-hidecheat').checked;
  clear(box);
  let shown = 0;

  for (const cat of (S.commands.categories || [])) {
    const entries = (cat.commands || []).filter(c => {
      if (hideCheat && c.cheat) return false;
      if (!filter) return true;
      return (c.cmd + ' ' + (c.args || '') + ' ' + (c.help || '')).toLowerCase().includes(filter);
    });
    if (!entries.length) continue;
    shown += entries.length;

    const rows = entries.map(c => {
      const btn = h('button', {
        class: 'cmdref-cmd mono' + (c.danger ? ' is-danger' : '') + (c.cheat ? ' is-cheat' : ''),
        type: 'button',
        title: 'Put this in the RCON box',
      }, [c.cmd]);
      // Insert, never execute: a reference that could fire changelevel on a mis-click
      // would be hostile.
      btn.addEventListener('click', () => {
        const input = qs('#rcon-input');
        input.value = c.args ? c.cmd + ' ' : c.cmd;
        input.focus();
        hideSuggestions();
      });
      return h('tr', null, [
        h('td', null, [btn]),
        h('td', { class: 'mono dim cmdref-args', text: c.args || '' }),
        h('td', { class: 'cmdref-help' }, [
          document.createTextNode(c.help || ''),
          c.cheat ? h('span', { class: 'badge badge-warn', text: 'sv_cheats' }) : null,
          c.danger ? h('span', { class: 'badge badge-bad', text: 'affects everyone' }) : null,
        ].filter(Boolean)),
      ]);
    });

    box.append(h('section', { class: 'cmdref-cat' }, [
      h('h4', { text: cat.title }),
      cat.hint ? h('p', { class: 'hint', text: cat.hint }) : null,
      h('table', { class: 'cmdref-table' }, [h('tbody', null, rows)]),
    ].filter(Boolean)));
  }

  if (!shown) box.append(h('p', { class: 'dim', text: 'Nothing matches that filter.' }));
  qs('#cmdref-count').textContent = `${shown} command${shown === 1 ? '' : 's'}`;

  const absent = qs('#cmdref-absent');
  if (absent && !absent.childElementCount) {
    for (const a of (S.commands.absent || [])) {
      absent.append(h('p', null, [
        h('code', { class: 'mono', text: a.cmd }),
        document.createTextNode(' — ' + a.why),
      ]));
    }
  }
}

function hideSuggestions() {
  const box = qs('#rcon-suggest');
  if (box) { box.hidden = true; clear(box); }
}

function renderSuggestions() {
  const box = qs('#rcon-suggest');
  const input = qs('#rcon-input');
  if (!box || !input || !S.commandsFlat) return;
  const typed = (input.value || '').trim().toLowerCase();
  const word = typed.split(/\s+/)[0];
  if (!word || typed.includes(' ')) return hideSuggestions();
  const hits = S.commandsFlat.filter(c => c.cmd.toLowerCase().startsWith(word)).slice(0, 8);
  if (!hits.length || (hits.length === 1 && hits[0].cmd.toLowerCase() === word)) return hideSuggestions();
  clear(box);
  for (const c of hits) {
    const row = h('button', { class: 'suggest-row', type: 'button', role: 'option' }, [
      h('span', { class: 'mono suggest-cmd', text: c.cmd }),
      h('span', { class: 'mono dim suggest-args', text: c.args || '' }),
      h('span', { class: 'suggest-help', text: c.help || '' }),
    ]);
    row.addEventListener('click', () => {
      input.value = c.args ? c.cmd + ' ' : c.cmd;
      input.focus();
      hideSuggestions();
    });
    box.append(row);
  }
  box.hidden = false;
}

function wireCommandRef() {
  qs('#cmdref-filter').addEventListener('input', renderCommandRef);
  qs('#cmdref-hidecheat').addEventListener('change', renderCommandRef);
  const input = qs('#rcon-input');
  input.addEventListener('input', renderSuggestions);
  input.addEventListener('blur', () => setTimeout(hideSuggestions, 150));
  input.addEventListener('keydown', ev => { if (ev.key === 'Escape') hideSuggestions(); });
}

// ===========================================================================
// activity history (Dashboard) — crashes, joins, breaker decisions
// ===========================================================================

const HIST_LABELS = {
  server_start: 'server started',
  server_crash: 'SERVER CRASHED',
  player_join: 'joined',
  player_leave: 'left',
  map_change: 'map changed',
  bots_changed: 'bots adjusted',
  breaker_tripped: 'CRASH LOOP DETECTED',
  breaker_reset: 'crash breaker reset',
};

async function loadHistory() {
  const hours = qs('#hist-hours') ? qs('#hist-hours').value : '24';
  const r = await request('GET', `/api/history?hours=${encodeURIComponent(hours)}&limit=200`, { quiet: true });
  S.eventHistory = r;
  renderHistory();
  return r;
}

function renderHistory() {
  const r = S.eventHistory;
  if (!r || !qs('#hs-crashes')) return;
  const s = r.summary || {};
  qs('#hs-crashes').textContent = String(int(s.crashes, 0));
  qs('#hs-starts').textContent = String(int(s.starts, 0));
  qs('#hs-joins').textContent = String(int(s.joins, 0));
  qs('#hs-unique').textContent = String(int(s.unique_players, 0));
  qs('#hs-crashes').classList.toggle('bad', int(s.crashes, 0) > 0);
  qs('#hist-window').textContent = `last ${s.hours || 24} h`;
  qs('#hs-path').textContent = 'Log file: ' + (r.log_path || '—') + ' (JSON per line, survives restarts)';

  // Time-on-server leaderboard (just for fun): merge total playtime with join counts.
  const pt = new Map((s.playtime || []).map(([n, sec]) => [n, num(sec, 0)]));
  const counts = new Map((s.players || []).map(([n, c]) => [n, num(c, 0)]));
  const roster = Array.from(new Set([...pt.keys(), ...counts.keys()]));
  roster.sort((a, b) => (pt.get(b) || 0) - (pt.get(a) || 0) || (counts.get(b) || 0) - (counts.get(a) || 0));

  const ptTotal = qs('#hs-playtime');
  if (ptTotal) {
    if (roster.length) {
      ptTotal.hidden = false;
      ptTotal.textContent = `Total time on server: ${fmtDur(int(s.playtime_total, 0))} `
        + `across ${roster.length} player${roster.length === 1 ? '' : 's'} (this window)`;
    } else { ptTotal.hidden = true; ptTotal.textContent = ''; }
  }

  const pbox = qs('#hs-players');
  clear(pbox);
  if (!roster.length) {
    pbox.append(h('span', { class: 'dim', text: 'No players yet in this window.' }));
  } else {
    for (const name of roster) {
      const secs = pt.get(name) || 0;
      const joins = counts.get(name) || 0;
      pbox.append(h('span', { class: 'chip' }, [
        h('span', { text: name }),
        h('span', { class: 'mono', text: '⏱ ' + fmtDur(secs) }),
        joins ? h('span', { class: 'mono dim', text: '×' + joins }) : null,
      ]));
    }
  }

  const log = qs('#hs-log');
  clear(log);
  const evs = (r.events || []).slice(0, 60);
  if (!evs.length) { log.append(h('div', { class: 'dim', text: 'Nothing logged yet.' })); return; }
  for (const e of evs) {
    const when = e.ts ? new Date(e.ts * 1000).toLocaleString() : '—';
    const bits = Object.entries(e)
      .filter(([k]) => !['ts', 'kind'].includes(k))
      .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`)
      .join('  ');
    log.append(h('div', { class: 'hist-line' + (e.kind === 'server_crash' || e.kind === 'breaker_tripped' ? ' bad' : '') }, [
      h('span', { class: 'dim hist-when', text: when }),
      h('span', { class: 'hist-kind', text: HIST_LABELS[e.kind] || e.kind }),
      h('span', { class: 'dim hist-detail', text: bits }),
    ]));
  }
}

// ===========================================================================
// visitors — every human who has played here, and where they came from
// ===========================================================================

async function loadVisitors() {
  const r = await request('GET', '/api/visitors', { quiet: true });
  S.visitors = r;
  renderVisitors();
  return r;
}

function renderVisitors() {
  const r = S.visitors;
  if (!r || !qs('#vis-players-tbody')) return;
  const rows = Array.isArray(r.players) ? r.players.slice() : [];
  const countries = Array.isArray(r.countries) ? r.countries : [];

  qs('#vis-summary').textContent = rows.length
    ? `${r.total_players} player${r.total_players === 1 ? '' : 's'} · `
      + `${countries.length} countr${countries.length === 1 ? 'y' : 'ies'} · ${fmtDur(int(r.total_seconds, 0))} total`
    : 'nobody yet';
  qs('#vis-store').textContent = 'Store: ' + (r.store || '—') + ' (owner-only; addresses never leave this machine)';

  // Nudge to build the offline table, rather than silently showing every country as unknown.
  const warn = qs('#vis-geoip-warn');
  const g = r.geoip || {};
  if (warn) {
    if (g.available === false) {
      warn.hidden = false;
      warn.textContent = g.hint || 'IP→country table missing — run scripts/update-geoip.sh on the server.';
    } else { warn.hidden = true; }
  }

  const empty = qs('#vis-empty');
  if (empty) empty.hidden = rows.length > 0;

  // --- by country
  const cbody = qs('#vis-countries-tbody');
  clear(cbody);
  const maxSecs = countries.reduce((m, c) => Math.max(m, int(c.seconds, 0)), 0) || 1;
  for (const c of countries) {
    const secs = int(c.seconds, 0);
    const bar = h('div', { class: 'bar bar-slim' }, h('i'));
    bar.firstChild.style.width = `${Math.max(2, Math.round((secs / maxSecs) * 100))}%`;
    cbody.append(h('tr', null, [
      h('td', null, [
        c.flag ? h('span', { class: 'flag', text: c.flag }) : null,
        h('span', { text: ' ' + (c.country_name || 'Unknown') }),
        c.country ? h('span', { class: 'mono dim', text: ' ' + c.country }) : null,
      ]),
      h('td', { class: 'col-num mono', text: String(int(c.players, 0)) }),
      h('td', { class: 'col-num mono dim', text: String(int(c.sessions, 0)) }),
      h('td', { class: 'col-num mono', text: fmtDur(secs) }),
      h('td', null, bar),
    ]));
  }

  // --- players
  const key = S.visSort.key, dir = S.visSort.dir;
  rows.sort((a, b) => {
    let av = a[key], bv = b[key];
    if (key === 'name' || key === 'country') {
      av = String(av || '').toLowerCase(); bv = String(bv || '').toLowerCase();
      return av < bv ? -dir : av > bv ? dir : 0;
    }
    return (num(bv, 0) - num(av, 0)) * dir;
  });

  const pbody = qs('#vis-players-tbody');
  clear(pbody);
  for (const p of rows) {
    const nameCell = [h('span', { class: 'm-name', text: p.name || '(unknown)' })];
    if (p.online) nameCell.push(h('span', { class: 'badge badge-live', text: 'online' }));
    if (p.aliases && p.aliases.length) {
      nameCell.push(h('span', { class: 'dim', title: 'Also seen as: ' + p.aliases.join(', '), text: ` +${p.aliases.length} alias${p.aliases.length === 1 ? '' : 'es'}` }));
    }
    const idCell = p.profile
      ? h('a', { href: p.profile, target: '_blank', rel: 'noopener noreferrer', class: 'mono dim', text: p.steamid })
      : h('span', { class: 'mono dim', title: p.legacy ? 'Visited before Steam id / address tracking, so no country for this one' : '', text: p.legacy ? 'pre-tracking' : (p.steamid || '') });
    pbody.append(h('tr', null, [
      h('td', null, [h('div', null, nameCell), h('div', null, idCell)]),
      h('td', null, [
        p.flag ? h('span', { class: 'flag', text: p.flag }) : null,
        h('span', { text: ' ' + (p.country_name || '—') }),
      ]),
      h('td', { class: 'mono dim', text: p.ip || '—' }),
      h('td', { class: 'col-num mono', text: String(int(p.sessions, 0)) }),
      h('td', { class: 'col-num mono', text: fmtDur(int(p.seconds, 0)) }),
      h('td', { class: 'col-num mono dim', text: p.last_seen ? fmtDate(p.last_seen) : '—' }),
    ]));
  }
}

function wireVisitors() {
  const btn = qs('#vis-refresh');
  if (btn) btn.addEventListener('click', () => {
    btn.disabled = true;
    loadVisitors()
      .catch(err => toast(`Could not load visitors: ${err.message}`, 'error'))
      .finally(() => { btn.disabled = false; });
  });
  for (const th of qsa('[data-vsort]')) {
    th.addEventListener('click', () => {
      const key = th.dataset.vsort;
      if (S.visSort.key === key) S.visSort.dir *= -1;
      else { S.visSort.key = key; S.visSort.dir = 1; }
      renderVisitors();
    });
  }
}

function wireHistory() {
  const sel = qs('#hist-hours');
  if (sel) sel.addEventListener('change', () => loadHistory().catch(() => {}));
  const btn = qs('#hist-refresh');
  if (btn) btn.addEventListener('click', () => {
    // Capture the element: ev.currentTarget is already null by the time an async
    // .finally() runs, so reading it there threw and left the button stuck disabled.
    btn.disabled = true;
    loadHistory()
      .catch(err => toast(`Could not load history: ${err.message}`, 'error'))
      .finally(() => { btn.disabled = false; });
  });
}


// ===========================================================================
// bots: engine picker + Botrix (primary) / hrcbot (any-map fallback)
// ===========================================================================

async function loadBots() {
  const r = await request('GET', '/api/bots', { quiet: true });
  S.bots = r;
  renderBots();
  return r;
}

function renderBots() {
  const b = S.bots;
  if (!b || !qs('#b-engine')) return;
  const engine = b.engine || 'botrix';

  for (const radio of qsa('input[name="botengine"]')) {
    if (document.activeElement !== radio) radio.checked = radio.value === engine;
  }
  const hrPane = qs('#b-hrcbot-pane'), bxPane = qs('#b-botrix-pane');
  if (hrPane) hrPane.hidden = engine !== 'hrcbot';
  if (bxPane) bxPane.hidden = engine !== 'botrix';

  const live = qs('#b-live');
  if (live) {
    const st = S.state || {};
    const bits = [`${int(b.live_bots, 0)} bots`, `${int(b.humans, 0)} humans`];
    if (st.map) bits.push(`map ${st.map}`);
    live.textContent = bits.join(' · ');
  }

  renderHrcbot(b);
  renderBotrix(b);
}

let _bxSelectsBuilt = false;

function renderBotrix(b) {
  const bx = b.botrix || {};
  const cfg = bx.config || {};
  if (!qs('#botrix-form')) return;

  // Populate the level/team selects once from the server's authoritative lists.
  if (!_bxSelectsBuilt && Array.isArray(bx.levels) && bx.levels.length) {
    const fill = (sel, opts) => {
      if (!sel) return;
      clear(sel);
      for (const o of opts) sel.append(h('option', { value: o, text: o }));
    };
    fill(qs('#bx-imin'), bx.levels);
    fill(qs('#bx-imax'), bx.levels);
    fill(qs('#bx-addlevel'), ['random', ...bx.levels]);
    fill(qs('#bx-team'), bx.teams || ['unassigned', 'combines', 'rebels']);
    _bxSelectsBuilt = true;
  }

  const missing = qs('#bx-missing');
  if (missing) missing.hidden = bx.installed === true;

  const state = qs('#bx-state');
  if (state) {
    const bits = [];
    if (!bx.installed) bits.push('not installed');
    else {
      const mode = b.engine_mode === '64';
      bits.push(bx.loaded === true ? 'loaded' : mode ? 'not loaded' : 'inactive (engine is 32-bit)');
      bits.push(`${int(bx.waypoint_count, 0)} waypoint maps`);
    }
    state.textContent = bits.join(' · ');
  }

  const restart = qs('#bx-restart');
  if (restart) {
    // Botrix needs the 64-bit engine; flag when config says Botrix but the engine isn't 64 yet.
    const pending = bx.installed && b.engine === 'botrix' && b.engine_mode !== '64';
    const notLoaded = bx.installed && b.engine === 'botrix' && b.engine_mode === '64' && bx.loaded === false;
    if (pending) { restart.hidden = false; restart.textContent = 'Botrix is selected but the engine is still 32-bit — restart the server to switch to 64-bit.'; }
    else if (notLoaded) { restart.hidden = false; restart.textContent = 'Engine is 64-bit but Botrix is not loaded yet — restart the server.'; }
    else { restart.hidden = true; restart.textContent = ''; }
  }

  const set = (sel, v) => { const el = qs(sel); if (el && document.activeElement !== el) el.value = v; };
  set('#bx-quota', String(int(cfg.quota, 6)));
  set('#bx-imin', cfg.intel_min || 'normal');
  set('#bx-imax', cfg.intel_max || 'pro');
  set('#bx-team', cfg.team || 'unassigned');

  // waypoint coverage
  const wp = (bx.waypoints || {}).maps || {};
  const names = Object.keys(wp).sort();
  const ready = names.filter(n => wp[n]);
  const cnt = qs('#bx-wpcount');
  if (cnt) cnt.textContent = names.length ? `${ready.length}/${names.length} installed maps have a graph` : '—';
  const list = qs('#bx-wplist');
  if (list) {
    clear(list);
    for (const n of names) {
      list.append(h('span', { class: 'chip ' + (wp[n] ? 'chip-good' : 'chip-bad') }, [
        h('span', { class: 'mono', text: n }),
        h('span', { class: 'dim', text: wp[n] ? 'graph' : 'auto on load' }),
      ]));
    }
  }
}

function wireBotrix() {
  const form = qs('#botrix-form');
  if (!form) return;
  const refresh = () => setTimeout(() => loadBots().catch(() => {}), 1200);

  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const btn = qs('#bx-save'); btn.disabled = true; qs('#bx-saved').textContent = 'applying…';
    try {
      const r = await postJSON('/api/bots/botrix', {
        botrix_quota: int(qs('#bx-quota').value, 6),
        botrix_intel_min: qs('#bx-imin').value,
        botrix_intel_max: qs('#bx-imax').value,
        botrix_team: qs('#bx-team').value,
      });
      S.bots = r; renderBots();
      const live = Array.isArray(r.applied_live) ? r.applied_live : [];
      qs('#bx-saved').textContent = live.length ? 'applied live' : 'saved';
      toast('Botrix settings applied', 'ok', 4000);
    } catch { qs('#bx-saved').textContent = ''; }
    finally { btn.disabled = false; }
  });

  qs('#bx-add').addEventListener('click', async () => {
    const btn = qs('#bx-add'); btn.disabled = true;
    try {
      const r = await postJSON('/api/bots/botrix/add', { level: qs('#bx-addlevel').value, count: 1 });
      S.bots = r; renderBots();
      const errs = (r.errors || []).join('; ');
      toast(r.added ? `Added a ${r.level} bot` : `Could not add: ${errs || 'unknown'}`, r.added ? 'ok' : 'warn', 4500);
    } catch { /* toast shown */ }
    finally { btn.disabled = false; refresh(); }
  });

  qs('#bx-kick').addEventListener('click', async () => {
    try { const r = await postJSON('/api/bots/botrix/kick', { count: 1 }); S.bots = r; renderBots(); toast('Kicked a bot', 'ok', 3000); }
    catch {} finally { refresh(); }
  });

  qs('#bx-drain').addEventListener('click', async () => {
    if (!confirm('Remove all Botrix bots?')) return;
    try { const r = await postJSON('/api/bots/botrix/drain', {}); S.bots = r; renderBots(); toast('All bots removed', 'ok', 3000); }
    catch {} finally { refresh(); }
  });

  qs('#bx-analyze').addEventListener('click', async () => {
    const btn = qs('#bx-analyze'); btn.disabled = true;
    try {
      const r = await postJSON('/api/bots/botrix/analyze', {});
      toast(r.ok ? 'Waypoint analysis started — it auto-saves when done (give it a minute).' : `Could not start: ${r.error || 'unknown'}`, r.ok ? 'ok' : 'warn', 7000);
    } catch {} finally { setTimeout(() => { btn.disabled = false; }, 3000); }
  });
}

function wireBotEngine() {
  for (const radio of qsa('input[name="botengine"]')) {
    radio.addEventListener('change', async () => {
      if (!radio.checked) return;
      try {
        await postJSON('/api/config', { config: { bot_engine: radio.value }, apply_live: true });
        await loadBots();
        const label = { botrix: 'Botrix', hrcbot: 'Hurricane Bot', off: 'no bots' }[radio.value] || radio.value;
        toast(`Bot engine set to ${label} — restart the server to apply.`, 'ok', 6000);
      } catch { /* toast already shown */ }
    });
  }
}


function renderHrcbot(b) {
  const hr = b.hrcbot || {};
  const cfg = b.config || {};
  if (!qs('#hrcbot-form')) return;

  const missing = qs('#hrc-missing');
  if (missing) missing.hidden = hr.installed === true;

  const state = qs('#hrc-state');
  if (state) {
    const bits = [];
    if (!hr.installed) bits.push('not installed');
    else {
      bits.push(hr.loaded === true ? 'loaded' : hr.loaded === false ? 'not loaded' : 'unknown');
      if (hr.autoload) bits.push('autoload on');
      bits.push(`${int(hr.names, 0)} names`);
    }
    state.textContent = bits.join(' · ');
  }

  const restart = qs('#hrc-restart');
  if (restart) {
    // Only claim a restart is pending when we can actually see the mismatch.
    const pending = hr.installed && hr.autoload === true && hr.loaded === false;
    restart.hidden = !pending;
    if (pending) restart.textContent = 'hrcbot is set to load but is not running yet — restart the server.';
  }

  const auto = qs('#hrc-autoload');
  if (auto && document.activeElement !== auto) auto.checked = hr.autoload === true;
  const freeze = qs('#hrc-freeze');
  if (freeze && document.activeElement !== freeze) freeze.checked = cfg.hrcbot_freeze_if_empty === true;
  const count = qs('#hrc-count');
  if (count && document.activeElement !== count) count.value = String(int(cfg.hrcbot_preferred_count, 4));
  const handicap = qs('#hrc-handicap');
  if (handicap && document.activeElement !== handicap) handicap.value = String(int(cfg.hrcbot_handicap, 5));

  const learned = hr.learned_maps || [];
  const lc = qs('#hrc-learned-count');
  if (lc) lc.textContent = `${learned.length} map${learned.length === 1 ? '' : 's'}`;
  const box = qs('#hrc-learned');
  if (box) {
    clear(box);
    if (!learned.length) {
      box.append(h('span', { class: 'dim', text: 'Nothing learned yet — it writes a file the first time it plays a map.' }));
    }
    for (const e of learned) {
      box.append(h('span', { class: 'chip chip-good' }, [
        h('span', { class: 'mono', text: String(e.map) }),
        h('span', { class: 'dim', text: fmtBytes(e.size) }),
      ]));
    }
  }
}

function wireHrcbot() {
  const form = qs('#hrcbot-form');
  if (!form) return;
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const btn = qs('#hrc-save');
    btn.disabled = true;
    qs('#hrc-saved').textContent = 'applying…';
    try {
      const r = await postJSON('/api/bots/hrcbot', {
        autoload: qs('#hrc-autoload').checked,
        hrcbot_preferred_count: int(qs('#hrc-count').value, 4),
        hrcbot_handicap: int(qs('#hrc-handicap').value, 5),
        hrcbot_freeze_if_empty: qs('#hrc-freeze').checked,
      });
      S.bots = r; renderBots();
      const needs = Array.isArray(r.needs_restart) ? r.needs_restart : [];
      qs('#hrc-saved').textContent = needs.length ? 'saved — restart required' : 'applied';
      toast(needs.length ? 'Saved. Restart the server to load or unload the plugin.' : 'hrcbot settings applied',
            needs.length ? 'warn' : 'ok', needs.length ? 8000 : 4000);
    } catch { qs('#hrc-saved').textContent = ''; }
    finally { btn.disabled = false; }
  });

  const add = qs('#hrc-add');
  if (add) add.addEventListener('click', async () => {
    add.disabled = true;
    try {
      const r = await postJSON('/api/bots/hrcbot/add', { count: 1 });
      S.bots = r; renderBots();
      toast(r.error ? `Could not add: ${r.error}` : 'Bot added (autobalance switched off)',
            r.error ? 'warn' : 'ok', 5000);
    } catch { /* toast shown */ }
    finally { add.disabled = false; }
  });

  const drain = qs('#hrc-drain');
  if (drain) drain.addEventListener('click', async () => {
    drain.disabled = true;
    try {
      const r = await postJSON('/api/bots/hrcbot/drain', {});
      S.bots = r; renderBots();
      toast('Bots removed', 'ok', 4000);
    } catch { /* toast shown */ }
    finally { drain.disabled = false; }
  });
}

function boot() {
  wireGate();
  wireTabs();
  wireDashboard();
  wireConsole();
  wireCommandRef();
  wireHistory();
  wireVisitors();
  wireMapsToolbar();
  wireCycle();
  wireUpload();
  wireBotEngine();
  wireHrcbot();
  wireBotrix();
  buildSettings();
  wireDeck();
  applyRoute();
  checkSession();
  // keep relative times honest without touching the network
  setInterval(() => { if (S.authed && S.state) { renderDashboard(); renderUploadsTick(); } }, 1000);
}

function renderUploadsTick() {
  if (S.uploads.some(u => u.state === 'uploading')) renderUploads();
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
else boot();

// exposed only for debugging from the browser console
window.__panel = { S, request, toast, esc };

})();