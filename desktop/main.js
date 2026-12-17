// The review inbox as a desktop app: it runs server.py, shows the inbox, and adds what a browser tab can't:
// a tray and dock badge, native notifications, a global hotkey, opening at login, and live agent terminals.
const { app, BaseWindow, BrowserWindow, WebContentsView, Tray, Menu, Notification, globalShortcut, ipcMain, shell, dialog, nativeImage } = require('electron');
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
const INBOX_HOTKEY = 'CommandOrControl+Alt+R';
const AGENTS_HOTKEY = 'CommandOrControl+Alt+A';
// The server caches GitHub answers for 30 minutes; a fresh fetch this often keeps new requests and replies timely.
const FRESH_MS = 10 * 60 * 1000;
const WATCH_MS = 2 * 60 * 1000;
const WATCH_RUNNING_MS = 30 * 1000;
const SERVER_START_MS = 30 * 1000;
const TAB_BAR_HEIGHT = 38;
const TAB_PAGES = ['/past', '/settings', '/notifications'];

let env = process.env;
let server = null;
let quitting = false;
let mainWindow = null;
let tabBar = null;
const tabs = [];
let activeTabId = null;
let nextTabId = 1;
// Review pages with a run going, from the latest look at the inbox, for the tab bar's running dot.
let runningPages = new Set();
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

// One window: a tab bar on top and a tab per page. The inbox is the first tab and can't be closed; review
// pages, run logs, Past reviews and Settings open in tabs beside it, and links to the inbox's own pages go back to its tab.
function isTabPage(url) {
  const { pathname } = new URL(url);
  return pathname.startsWith('/review/') || pathname.startsWith('/runs/') || TAB_PAGES.includes(pathname);
}

function openPage(url) {
  if (!url.startsWith(ORIGIN)) return shell.openExternal(url);
  if (new URL(url).pathname === '/agents') return showAgents();
  if (isTabPage(url)) return showTab(url);
  showInbox(url);
}

function keepLinksOutside(tab) {
  const contents = tab.view.webContents;
  contents.setWindowOpenHandler(({ url }) => {
    openPage(url);
    return { action: 'deny' };
  });
  contents.on('will-navigate', (event, url) => {
    if (url.startsWith(ORIGIN) && tab.pinned !== isTabPage(url)) return;
    event.preventDefault();
    openPage(url);
  });
}

function createMainWindow() {
  mainWindow = new BaseWindow({
    width: 1280, height: 900, title: 'PR Review', backgroundColor: '#111418',
    titleBarStyle: 'hidden', trafficLightPosition: { x: 14, y: 13 },
  });
  tabBar = new WebContentsView({ webPreferences: { preload: path.join(__dirname, 'tabs-preload.js') } });
  tabBar.setBackgroundColor('#0d1014');
  tabBar.webContents.on('did-finish-load', sendTabs);
  tabBar.webContents.loadFile(path.join(__dirname, 'tabbar.html'));
  mainWindow.contentView.addChildView(tabBar);
  mainWindow.on('resize', layout);
  mainWindow.on('enter-full-screen', () => tabBar.webContents.send('fullscreen', true));
  mainWindow.on('leave-full-screen', () => tabBar.webContents.send('fullscreen', false));
  hideOnClose(mainWindow);
  addTab(ORIGIN, true);
}

function addTab(url, pinned, agents = false) {
  // The agents page talks to its terminals through a preload; web pages get none.
  const view = new WebContentsView(agents ? {
    webPreferences: { preload: path.join(__dirname, 'agents-preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: false },
  } : {});
  view.setBackgroundColor('#111418');
  const tab = { id: nextTabId++, view, pinned, agents, title: '' };
  keepLinksOutside(tab);
  view.webContents.on('page-title-updated', (event, title) => {
    tab.title = title;
    if (tab.id === activeTabId) mainWindow.setTitle(tabLabel(tab));
    sendTabs();
  });
  view.webContents.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown' || !input.control || input.key !== 'Tab') return;
    event.preventDefault();
    cycleTab(input.shift ? -1 : 1);
  });
  mainWindow.contentView.addChildView(view);
  tabs.push(tab);
  if (agents) view.webContents.loadFile(path.join(__dirname, 'agents.html'));
  else view.webContents.loadURL(url);
  selectTab(tab.id);
  return tab;
}

function tabLabel(tab) {
  if (tab.pinned) return 'Inbox';
  return tab.title || new URL(tab.view.webContents.getURL() || ORIGIN).pathname.split('/').pop() || 'Loading…';
}

function activeTab() {
  return tabs.find(tab => tab.id === activeTabId);
}

function layout() {
  const [width, height] = mainWindow.getContentSize();
  tabBar.setBounds({ x: 0, y: 0, width, height: TAB_BAR_HEIGHT });
  for (const tab of tabs) {
    tab.view.setBounds({ x: 0, y: TAB_BAR_HEIGHT, width, height: height - TAB_BAR_HEIGHT });
    tab.view.setVisible(tab.id === activeTabId);
  }
}

function selectTab(id) {
  const tab = tabs.find(t => t.id === id);
  if (!tab) return;
  activeTabId = id;
  layout();
  tab.view.webContents.focus();
  mainWindow.setTitle(tabLabel(tab));
  sendTabs();
}

function closeTab(id) {
  const index = tabs.findIndex(t => t.id === id);
  const tab = tabs[index];
  if (!tab || tab.pinned) return;
  tabs.splice(index, 1);
  for (const [termId, term] of terminals) {
    if (term.owner === tab.view.webContents.id) {
      term.kill();
      terminals.delete(termId);
    }
  }
  mainWindow.contentView.removeChildView(tab.view);
  tab.view.webContents.close();
  if (id === activeTabId) {
    selectTab(tabs[Math.min(index, tabs.length - 1)].id);
  } else {
    sendTabs();
  }
}

function cycleTab(step) {
  const index = tabs.findIndex(t => t.id === activeTabId);
  selectTab(tabs[(index + step + tabs.length) % tabs.length].id);
}

function sendTabs() {
  if (!tabBar) return;
  tabBar.webContents.send('bell', bellCount);
  tabBar.webContents.send('tabs', tabs.map(tab => {
    const url = tab.view.webContents.getURL();
    return {
      id: tab.id, pinned: tab.pinned, active: tab.id === activeTabId,
      label: tabLabel(tab), title: tab.title,
      running: !!url && runningPages.has(new URL(url).pathname),
    };
  }));
}

ipcMain.on('tab-select', (event, id) => selectTab(id));
ipcMain.on('tab-close', (event, id) => closeTab(id));
ipcMain.on('tab-agents', () => showAgents());
ipcMain.on('tab-open', (event, page) => { if (TAB_PAGES.includes(page)) showTab(`${ORIGIN}${page}`); });

function hideOnClose(window) {
  window.on('close', event => {
    if (quitting) return;
    event.preventDefault();
    window.hide();
  });
}

function showWindow() {
  if (!mainWindow) createMainWindow();
  mainWindow.show();
  mainWindow.focus();
  activeTab().view.webContents.focus();
}

function showInbox(url) {
  if (!mainWindow) createMainWindow();
  if (url) tabs[0].view.webContents.loadURL(url);
  selectTab(tabs[0].id);
  showWindow();
}

function showTab(url) {
  if (!mainWindow) createMainWindow();
  const page = url.split('#')[0];
  const open = tabs.find(tab => !tab.pinned && !tab.agents && tab.view.webContents.getURL().split('#')[0] === page);
  if (open) {
    selectTab(open.id);
  } else {
    addTab(url, false);
  }
  showWindow();
}

function toggleWindow() {
  if (mainWindow && mainWindow.isVisible() && mainWindow.isFocused()) {
    mainWindow.hide();
  } else {
    showWindow();
  }
}

// Menu commands act on the tab in front.
function focusedContents() {
  return mainWindow && mainWindow.isFocused() ? activeTab().view.webContents : null;
}

function closeFocused() {
  if (!mainWindow || !mainWindow.isFocused()) return;
  const tab = activeTab();
  tab.pinned ? mainWindow.hide() : closeTab(tab.id);
}

function showAgents() {
  if (!mainWindow) createMainWindow();
  const open = tabs.find(tab => tab.agents);
  if (open) selectTab(open.id);
  else addTab(null, false, true);
  showWindow();
}

// The badge is the inbox page's own count (waiting on me plus unread replies), read from its title, so the
// page stays the one place that knows which replies I've seen. A hidden copy of the page keeps it current.
function startWatcher() {
  watcherWindow = new BrowserWindow({ show: false, webPreferences: { backgroundThrottling: false } });
  watcherWindow.webContents.on('page-title-updated', (event, title) => {
    if (!title.endsWith('Review Inbox')) return;
    const match = title.match(/^\((\d+)\)/);
    setBadge(match ? Number(match[1]) : 0);
    refreshBell().catch(console.error);
  });
  watcherWindow.loadURL(ORIGIN);
}

// The tab bar's bell shows the inbox page's own unread-replies count, which it keeps on its root element.
let bellCount = 0;
async function refreshBell() {
  const count = Number(await watcherWindow.webContents.executeJavaScript('document.documentElement.dataset.unread || 0')) || 0;
  if (count === bellCount) return;
  bellCount = count;
  sendTabs();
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
    waiting: new Set(prs.filter(p => !p.done && !p.isDraft && !p.youApproved && (p.reason === 'you' || p.reason === 'assigned')).map(p => p.key)),
    generating: new Set(prs.filter(p => p.generating).map(p => p.key)),
    replies: new Map(prs.concat(mine).flatMap(pr => (pr.replies || []).map(r => [r.url, { ...r, pr }]))),
    attention: new Set(mine.flatMap(pr => (pr.attention || []).map(item => `${pr.key}\u0000${item}`))),
  };
}

function notify(title, body, url) {
  const notification = new Notification({ title, body });
  notification.on('click', () => openPage(url));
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
    await refreshBell();
    runningPages = new Set([...now.generating].map(key => now.byKey.get(key).reviewUrl).filter(Boolean));
    sendTabs();
    if (now.generating.size) delay = WATCH_RUNNING_MS;
    if (fresh && watcherWindow) watcherWindow.reload();
  } catch (error) {
    console.error(error);
  }
  setTimeout(watch, delay);
}

function zoom(step) {
  const contents = focusedContents();
  if (contents) contents.setZoomLevel(contents.getZoomLevel() + step);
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
    { label: 'View', submenu: [
      { label: 'Reload', accelerator: 'CommandOrControl+R', click: () => focusedContents()?.reload() },
      { label: 'Toggle Developer Tools', accelerator: 'Alt+CommandOrControl+I', click: () => focusedContents()?.toggleDevTools() },
      { type: 'separator' },
      { label: 'Actual Size', accelerator: 'CommandOrControl+0', click: () => focusedContents()?.setZoomLevel(0) },
      { label: 'Zoom In', accelerator: 'CommandOrControl+Plus', click: () => zoom(0.5) },
      { label: 'Zoom Out', accelerator: 'CommandOrControl+-', click: () => zoom(-0.5) },
      { type: 'separator' },
      { role: 'togglefullscreen' },
    ] },
    { label: 'Tab', submenu: [
      { label: 'Close Tab', accelerator: 'CommandOrControl+W', click: closeFocused },
      { label: 'Next Tab', accelerator: 'CommandOrControl+Shift+]', click: () => cycleTab(1) },
      { label: 'Previous Tab', accelerator: 'CommandOrControl+Shift+[', click: () => cycleTab(-1) },
      { type: 'separator' },
      ...Array.from({ length: 9 }, (_, i) => ({
        label: i === 8 ? 'Last Tab' : `Tab ${i + 1}`, accelerator: `CommandOrControl+${i + 1}`,
        click: () => { const tab = i === 8 ? tabs[tabs.length - 1] : tabs[i]; if (tab) selectTab(tab.id); },
      })),
    ] },
    { label: 'Window', submenu: [items[0], items[1], { type: 'separator' }, { role: 'minimize' }] },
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
  term.owner = sender.id;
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
app.on('activate', () => showWindow());

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => showWindow());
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
    globalShortcut.register(INBOX_HOTKEY, toggleWindow);
    globalShortcut.register(AGENTS_HOTKEY, showAgents);
    startWatcher();
    showWindow();
    watch();
  });
}
