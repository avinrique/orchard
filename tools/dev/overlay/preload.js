const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('dev', {
  context: () => ipcRenderer.invoke('dev:context'),
  toggleService: (name, current) => ipcRenderer.invoke('dev:toggle-service', name, current),
  run: (cmd) => ipcRenderer.invoke('dev:run', cmd),
  close: () => ipcRenderer.send('window:close'),
  quit: () => ipcRenderer.send('window:quit'),
  onGhostChanged: (cb) => ipcRenderer.on('ghost-changed', (_e, v) => cb(v)),
  onVisibility: (cb) => ipcRenderer.on('visibility', (_e, v) => cb(v)),
});
