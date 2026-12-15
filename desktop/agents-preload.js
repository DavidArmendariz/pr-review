// The agents window's only way to reach the main process: list runs, open terminals, and talk to them.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('desktop', {
  runs: () => ipcRenderer.invoke('runs'),
  attach: (runId, cols, rows) => ipcRenderer.invoke('attach', runId, cols, rows),
  shell: (cols, rows) => ipcRenderer.invoke('shell', cols, rows),
  write: (id, data) => ipcRenderer.send('terminal-write', id, data),
  resize: (id, cols, rows) => ipcRenderer.send('terminal-resize', id, cols, rows),
  kill: id => ipcRenderer.send('terminal-kill', id),
  onData: callback => ipcRenderer.on('terminal-data', (event, id, data) => callback(id, data)),
  onExit: callback => ipcRenderer.on('terminal-exit', (event, id, code) => callback(id, code)),
});
