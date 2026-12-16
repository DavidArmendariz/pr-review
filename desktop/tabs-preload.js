// The tab bar's only way to reach the main process: it gets the tab list and asks to select or close a tab.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('tabs', {
  select: id => ipcRenderer.send('tab-select', id),
  close: id => ipcRenderer.send('tab-close', id),
  agents: () => ipcRenderer.send('tab-agents'),
  open: path => ipcRenderer.send('tab-open', path),
  onTabs: callback => ipcRenderer.on('tabs', (event, list) => callback(list)),
  onBell: callback => ipcRenderer.on('bell', (event, count) => callback(count)),
  onFullscreen: callback => ipcRenderer.on('fullscreen', (event, on) => callback(on)),
});
