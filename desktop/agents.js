// Tiles a live terminal for every running review and explainer: Claude runs attached with `claude attach`,
// Grok and Codex runs following their log. New runs open on their own; closed ones can be reopened.
const POLL_MS = 5000;
const grid = document.getElementById('grid');
const empty = document.getElementById('empty');
const tiles = new Map();
const byTerminal = new Map();
const early = new Map();
const dismissed = new Set();
let running = [];

window.desktop.onData((id, data) => {
  const tile = byTerminal.get(id);
  if (tile) tile.term.write(data);
  else early.set(id, (early.get(id) || '') + data);
});
window.desktop.onExit((id, code) => {
  const tile = byTerminal.get(id);
  if (!tile) return;
  tile.term.write(`\r\n\x1b[90m[ended${code ? `, exit ${code}` : ''}]\x1b[0m\r\n`);
  setState(tile, code ? 'failed' : 'done', code ? `ended, exit ${code}` : 'ended');
});

function setState(tile, cls, text) {
  tile.el.classList.remove('done', 'failed');
  if (cls) tile.el.classList.add(cls);
  tile.el.querySelector('.state').textContent = text;
}

function makeTile(key, name) {
  const el = document.createElement('section');
  el.className = 'tile';
  el.innerHTML = '<div class="bar"><span class="name"></span><span class="state"></span><button type="button" title="Close this terminal">Close</button></div><div class="term"></div>';
  el.querySelector('.name').textContent = name;
  el.querySelector('.name').title = name;
  grid.append(el);
  const term = new Terminal({ fontSize: 12.5, fontFamily: 'Menlo, monospace', cursorBlink: true, scrollback: 10000,
    theme: { background: '#0b0d10', foreground: '#e6e9ee' } });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(el.querySelector('.term'));
  fit.fit();
  const tile = { key, el, term, fit, id: null };
  tiles.set(key, tile);
  term.onData(data => { if (tile.id) window.desktop.write(tile.id, data); });
  new ResizeObserver(() => {
    fit.fit();
    if (tile.id) window.desktop.resize(tile.id, term.cols, term.rows);
  }).observe(el.querySelector('.term'));
  el.querySelector('button').addEventListener('click', () => closeTile(tile));
  empty.hidden = true;
  return tile;
}

function bind(tile, id) {
  tile.id = id;
  byTerminal.set(id, tile);
  // The first fit usually lands before attach returns, when there was no id to resize.
  tile.fit.fit();
  window.desktop.resize(id, tile.term.cols, tile.term.rows);
  if (early.has(id)) {
    tile.term.write(early.get(id));
    early.delete(id);
  }
}

function closeTile(tile) {
  if (tile.id) window.desktop.kill(tile.id);
  tile.el.remove();
  tiles.delete(tile.key);
  if (running.some(run => run.id === tile.key)) dismissed.add(tile.key);
  empty.hidden = tiles.size > 0;
  renderClosed();
}

async function openRun(run) {
  dismissed.delete(run.id);
  const tile = makeTile(run.id, `${run.label} · ${run.engine}`);
  setState(tile, '', run.engine === 'claude' ? 'attached' : 'following the log');
  try {
    bind(tile, await window.desktop.attach(run.id, tile.term.cols, tile.term.rows));
  } catch (error) {
    console.error(error);
    tile.term.write(`\x1b[31m${error.message}\x1b[0m\r\n`);
    setState(tile, 'failed', 'could not open');
  }
  renderClosed();
}

async function openShell() {
  const tile = makeTile(`shell-${Date.now()}`, 'Shell');
  setState(tile, '', 'login shell');
  try {
    bind(tile, await window.desktop.shell(tile.term.cols, tile.term.rows));
  } catch (error) {
    console.error(error);
    tile.term.write(`\x1b[31m${error.message}\x1b[0m\r\n`);
  }
}

function renderClosed() {
  const holder = document.getElementById('closed');
  holder.replaceChildren(...running.filter(run => dismissed.has(run.id)).map(run => {
    const button = document.createElement('button');
    button.className = 'chip';
    button.textContent = `Reopen ${run.label}`;
    button.addEventListener('click', () => openRun(run));
    return button;
  }));
}

async function poll() {
  try {
    running = await window.desktop.runs();
    const ids = new Set(running.map(run => run.id));
    for (const run of running) {
      if (!tiles.has(run.id) && !dismissed.has(run.id)) await openRun(run);
    }
    for (const tile of tiles.values()) {
      if (!tile.key.startsWith('shell-') && !ids.has(tile.key) && !tile.el.classList.contains('failed')) setState(tile, 'done', 'finished');
    }
    for (const id of [...dismissed]) if (!ids.has(id)) dismissed.delete(id);
    document.getElementById('summary').textContent = running.length
      ? `${running.length} running` : 'Nothing running right now.';
    renderClosed();
  } catch (error) {
    console.error(error);
    document.getElementById('summary').textContent = `Couldn't list runs: ${error.message}`;
  }
  setTimeout(poll, POLL_MS);
}

document.getElementById('shell').addEventListener('click', openShell);
poll();
