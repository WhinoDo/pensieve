'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('pensieveWorkspace', {
  setTheme: theme => ipcRenderer.send('pensieve:theme', theme),
  openModelSettings: () => ipcRenderer.send('pensieve:open-model-settings'),
  onCommand: callback => {
    const listener = (_event, command) => {
      if (['search', 'focus', 'navigate:write', 'navigate:answer', 'navigate:more', 'navigate:inbox'].includes(command)) callback(command);
    };
    ipcRenderer.on('pensieve:command', listener);
    return () => ipcRenderer.removeListener('pensieve:command', listener);
  },
});
