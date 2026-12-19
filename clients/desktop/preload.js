'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('pensieveDesktop', {
  connect: (serverUrl) => ipcRenderer.invoke('pensieve:connect', serverUrl),
  getConfig: () => ipcRenderer.invoke('pensieve:get-config'),
  getModelConfig: () => ipcRenderer.invoke('pensieve:get-model-config'),
  saveModelConfig: value => ipcRenderer.invoke('pensieve:save-model-config', value),
  testModelConfig: value => ipcRenderer.invoke('pensieve:test-model-config', value),
  clearModelConfig: () => ipcRenderer.invoke('pensieve:clear-model-config'),
  closeModelSettings: () => ipcRenderer.invoke('pensieve:close-model-settings'),
  restart: () => ipcRenderer.invoke('pensieve:restart'),
});
