// The review inbox as a desktop app: it runs server.py, shows the inbox, and adds what a browser tab can't:
// a tray and dock badge, native notifications, a global hotkey, opening at login, and live agent terminals.
const { app, BrowserWindow, Tray, Menu, Notification, globalShortcut, ipcMain, shell, dialog, nativeImage } = require('electron');
const path = require('path');
const fs = require('fs');
const os = require('os');
const { spawn, execFileSync } = require('child_process');
const pty = require('node-pty');

const ROOT = app.isPackaged
  ? fs.readFileSync(path.join(process.resourcesPath, 'root.txt'), 'utf8').trim()
  : path.resolve(__dirname, '..');
const PORT = process.env.PR_REVIEW_PORT || '8765';
const ORIGIN = `http://127.0.0.1:${PORT}`;
// Pages link here to open the Agents window; the server has no such page.
const AGENTS_URL = `${ORIGIN}/agents`;
const INBOX_HOTKEY = 'CommandOrControl+Alt+R';
const AGENTS_HOTKEY = 'CommandOrControl+Alt+A';
// The server caches GitHub answers for 30 minutes; a fresh fetch this often keeps new requests and replies timely.
const FRESH_MS = 10 * 60 * 1000;
const WATCH_MS = 2 * 60 * 1000;
const WATCH_RUNNING_MS = 30 * 1000;
const SERVER_START_MS = 30 * 1000;

let env = process.env;
let server = null;
let quitting = false;
let inboxWindow = null;
let agentsWindow = null;
let watcherWindow = null;
let tray = null;
let latestRuns = [];
const terminals = new Map();

// Opened from Finder, the app gets launchd's short PATH; claude, grok, codex and gh live on the login shell's.
function loginShellEnv() {
  const marker = '__PR_REVIEW_ENV__';
  const out = execFileSync(process.env.SHELL || '/bin/zsh', ['-ilc', `printf ${marker}; env -0`], { encoding: 'utf8', timeout: 20000 });
  const pairs = out.slice(out.indexOf(marker) + marker.length).split('\0').filter(line => line.includes('='));
  return Object.fromEntries(pairs.map(line => [line.slice(0, line.indexOf('=')), line.slice(line.indexOf('=') + 1)]));
}

async function serverAnswers() {
  try {
    return (await fetch(`${ORIGIN}/favicon.svg`)).ok;
  } catch (error) {
    return false;
  }
}

async function startServer() {
  if (await serverAnswers()) {
    throw new Error(`Something already answers on ${ORIGIN}. Stop the inbox server you started by hand, then open the app again.`);
  }
  fs.mkdirSync(path.join(ROOT, 'state'), { recursive: true });
  const log = fs.openSync(path.join(ROOT, 'state', 'server.log'), 'a');
  server = spawn('python3', ['server.py'], { cwd: ROOT, env, stdio: ['ignore', log, log] });
  server.on('exit', code => {
    if (quitting) return;
    dialog.showErrorBox('PR Review', `The inbox server stopped (exit ${code}). See ${path.join(ROOT, 'state', 'server.log')}.`);
    quit();
  });
  const deadline = Date.now() + SERVER_START_MS;
  while (!(await serverAnswers())) {
    if (Date.now() > deadline) throw new Error(`The inbox server didn't answer within ${SERVER_START_MS / 1000}s. See state/server.log.`);
    await new Promise(resolve => setTimeout(resolve, 300));
  }
}

function keepLinksOutside(window) {
  window.webContents.setWindowOpenHandler(({ url }) => {
    if (url === AGENTS_URL) {
      showAgents();
    } else if (url.startsWith(ORIGIN)) {
      window.loadURL(url);
    } else {
      shell.openExternal(url);
    }
    return { action: 'deny' };
  });
  window.webContents.on('will-navigate', (event, url) => {
    if (url === AGENTS_URL) {
      event.preventDefault();
      showAgents();
    } else if (!url.startsWith(ORIGIN)) {
      event.preventDefault();
      shell.openExternal(url);
    }
  });
}

function hideOnClose(window) {
  window.on('close', event => {
    if (quitting) return;
    event.preventDefault();
    window.hide();
  });
}

function showInbox(url) {
  if (!inboxWindow) {
    inboxWindow = new BrowserWindow({ width: 1280, height: 900, title: 'PR Review', backgroundColor: '#111418' });
    keepLinksOutside(inboxWindow);
    hideOnClose(inboxWindow);
    inboxWindow.loadURL(url || ORIGIN);
  } else if (url) {
    inboxWindow.loadURL(url);
  }
  inboxWindow.show();
  inboxWindow.focus();
}

function toggleInbox() {
  if (inboxWindow && inboxWindow.isVisible() && inboxWindow.isFocused()) {
    inboxWindow.hide();
  } else {
    showInbox();
  }
}

function showAgents() {
  if (!agentsWindow) {
    agentsWindow = new BrowserWindow({
      width: 1400, height: 900, title: 'PR Review · Agents', backgroundColor: '#111418',
      webPreferences: { preload: path.join(__dirname, 'agents-preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: false },
    });
    hideOnClose(agentsWindow);
    agentsWindow.loadFile(path.join(__dirname, 'agents.html'));
  }
  agentsWindow.show();
  agentsWindow.focus();
}

// The badge is the inbox page's own count (waiting on me plus unread replies), read from its title, so the
// page stays the one place that knows which replies I've seen. A hidden copy of the page keeps it current.
function startWatcher() {
  watcherWindow = new BrowserWindow({ show: false, webPreferences: { backgroundThrottling: false } });
  watcherWindow.webContents.on('page-title-updated', (event, title) => {
    if (!title.endsWith('Review Inbox')) return;
    const match = title.match(/^\((\d+)\)/);
    setBadge(match ? Number(match[1]) : 0);
  });
  watcherWindow.loadURL(ORIGIN);
}

function setBadge(count) {
  app.setBadgeCount(count);
  if (tray) tray.setTitle(count ? `PR ${count}` : 'PR');
}

// Notifications come from what changed between two looks at the inbox; the first look only sets the baseline.
let previous = null;
let lastFresh = 0;

function snapshot(body) {
  const accounts = body.accounts || [];
  const prs = accounts.flatMap(a => a.prs);
  const mine = accounts.flatMap(a => a.mine);
  return {
    byKey: new Map(prs.concat(mine).map(pr => [pr.key, pr])),
    waiting: new Set(prs.filter(p => !p.done && !p.isDraft && (p.reason === 'you' || p.reason === 'assigned')).map(p => p.key)),
    generating: new Set(prs.filter(p => p.generating).map(p => p.key)),
    replies: new Map(prs.concat(mine).flatMap(pr => (pr.replies || []).map(r => [r.url, { ...r, pr }]))),
    attention: new Set(mine.flatMap(pr => (pr.attention || []).map(item => `${pr.key}\u0000${item}`))),
  };
}

function notify(title, body, url) {
  const notification = new Notification({ title, body });
  notification.on('click', () => showInbox(url));
  notification.show();
}

function compare(before, now) {
  for (const key of now.waiting) {
    if (!before.waiting.has(key)) {
      const pr = now.byKey.get(key);
      notify('Review requested', `${pr.title} · ${pr.repository.name}#${pr.number}`, ORIGIN);
    }
  }
  for (const key of before.generating) {
    const pr = now.byKey.get(key);
    if (now.generating.has(key) || !pr) continue;
    notify('Review ready', `${pr.title} · ${pr.repository.name}#${pr.number}`, pr.reviewUrl ? `${ORIGIN}${pr.reviewUrl}` : ORIGIN);
  }
  for (const [url, reply] of now.replies) {
    if (!before.replies.has(url)) notify(`${reply.who} on ${reply.pr.repository.name}#${reply.pr.number}`, reply.text, `${ORIGIN}/notifications`);
  }
  for (const item of now.attention) {
    if (before.attention.has(item)) continue;
    const [key, what] = item.split('\u0000');
    const pr = now.byKey.get(key);
    notify(`Your PR needs you: ${what}`, `${pr.title} · ${pr.repository.name}#${pr.number}`, ORIGIN);
  }
}

async function watch() {
  let delay = WATCH_MS;
  try {
    const fresh = Date.now() - lastFresh >= FRESH_MS;
    const response = await fetch(`${ORIGIN}/api/prs${fresh ? '?fresh=1' : ''}`);
    const body = await response.json();
    if (!response.ok) throw new Error(body.error);
    if (fresh) lastFresh = Date.now();
    const now = snapshot(body);
    if (previous) compare(previous, now);
    previous = now;
    if (now.generating.size) delay = WATCH_RUNNING_MS;
    if (fresh && watcherWindow) watcherWindow.reload();
  } catch (error) {
    console.error(error);
  }
  setTimeout(watch, delay);
}

function buildMenus() {
  const openAtLogin = app.getLoginItemSettings().openAtLogin;
  const items = [
    { label: 'Open inbox', accelerator: INBOX_HOTKEY, click: () => showInbox() },
    { label: 'Agents', accelerator: AGENTS_HOTKEY, click: showAgents },
    { type: 'separator' },
    { label: 'Open at login', type: 'checkbox', checked: openAtLogin, enabled: app.isPackaged, click: item => { app.setLoginItemSettings({ openAtLogin: item.checked }); buildMenus(); } },
    { type: 'separator' },
    { label: 'Quit PR Review', accelerator: 'CommandOrControl+Q', click: quit },
  ];
  tray.setContextMenu(Menu.buildFromTemplate(items));
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: app.name, submenu: [{ role: 'about' }, { type: 'separator' }, items[3], { type: 'separator' }, { role: 'hide' }, { role: 'hideOthers' }, { type: 'separator' }, items[5]] },
    { role: 'editMenu' },
    { label: 'View', submenu: [{ role: 'reload' }, { role: 'toggleDevTools' }, { type: 'separator' }, { role: 'resetZoom' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { role: 'togglefullscreen' }] },
    { label: 'Window', submenu: [items[0], items[1], { type: 'separator' }, { role: 'minimize' }, { role: 'close' }] },
  ]));
}

// Agent terminals: the agents window asks for a run by id (or a shell); commands only ever come from the
// server's /api/runs answer, never from the page.
ipcMain.handle('runs', async () => {
  const response = await fetch(`${ORIGIN}/api/runs`);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error);
  latestRuns = body.runs;
  return latestRuns;
});

function openTerminal(sender, command, extraEnv, cols, rows) {
  const id = `t${terminals.size + 1}-${Date.now()}`;
  const term = pty.spawn(command[0], command.slice(1), { name: 'xterm-256color', cols, rows, cwd: os.homedir(), env: { ...env, ...extraEnv } });
  terminals.set(id, term);
  term.onData(data => { if (!sender.isDestroyed()) sender.send('terminal-data', id, data); });
  term.onExit(({ exitCode }) => {
    terminals.delete(id);
    if (!sender.isDestroyed()) sender.send('terminal-exit', id, exitCode);
  });
  return id;
}

ipcMain.handle('attach', (event, runId, cols, rows) => {
  const run = latestRuns.find(r => r.id === runId);
  if (!run) throw new Error(`no running review ${runId}`);
  return openTerminal(event.sender, run.command, run.env, cols, rows);
});
ipcMain.handle('shell', (event, cols, rows) => openTerminal(event.sender, [env.SHELL || '/bin/zsh', '-l'], {}, cols, rows));
ipcMain.on('terminal-write', (event, id, data) => terminals.get(id)?.write(data));
ipcMain.on('terminal-resize', (event, id, cols, rows) => terminals.get(id)?.resize(cols, rows));
ipcMain.on('terminal-kill', (event, id) => terminals.get(id)?.kill());

function quit() {
  quitting = true;
  app.quit();
}

app.on('before-quit', () => {
  quitting = true;
  for (const term of terminals.values()) term.kill();
  if (server && server.exitCode === null) server.kill('SIGTERM');
});
app.on('will-quit', () => globalShortcut.unregisterAll());
app.on('activate', () => showInbox());

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => showInbox());
  app.whenReady().then(async () => {
    try {
      if (app.isPackaged) env = { ...process.env, ...loginShellEnv() };
      await startServer();
    } catch (error) {
      dialog.showErrorBox('PR Review', error.message);
      quit();
      return;
    }
    tray = new Tray(nativeImage.createEmpty());
    tray.setTitle('PR');
    tray.setToolTip('PR Review');
    buildMenus();
    globalShortcut.register(INBOX_HOTKEY, toggleInbox);
    globalShortcut.register(AGENTS_HOTKEY, showAgents);
    startWatcher();
    showInbox();
    watch();
  });
}
