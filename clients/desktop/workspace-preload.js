'use strict';
const { contextBridge, ipcRenderer } = require('electron');

const ALLOWED_PHASES = new Set([
  'idle', 'checking', 'up-to-date', 'available', 'downloading', 'applying', 'applied', 'offline', 'error',
]);

function sanitizeUpdateState(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const phase = ALLOWED_PHASES.has(raw.phase) ? raw.phase : 'idle';
  const clean = {
    phase,
    currentVersion: typeof raw.currentVersion === 'string' ? raw.currentVersion : '',
    shellVersion: typeof raw.shellVersion === 'string' ? raw.shellVersion : '',
    hotUpdated: raw.hotUpdated === true,
  };
  if (typeof raw.latestVersion === 'string' && raw.latestVersion) clean.latestVersion = raw.latestVersion;
  if (raw.updateMode === 'hot' || raw.updateMode === 'installer') clean.updateMode = raw.updateMode;
  if (typeof raw.progressPercent === 'number' && Number.isFinite(raw.progressPercent)) {
    clean.progressPercent = Math.max(0, Math.min(100, Math.round(raw.progressPercent)));
  }
  if (typeof raw.downloadedBytes === 'number' && Number.isFinite(raw.downloadedBytes)) clean.downloadedBytes = raw.downloadedBytes;
  if (typeof raw.totalBytes === 'number' && Number.isFinite(raw.totalBytes)) clean.totalBytes = raw.totalBytes;
  if (typeof raw.notes === 'string' && raw.notes) clean.notes = raw.notes;
  if (typeof raw.message === 'string' && raw.message) clean.message = raw.message;
  return clean;
}

contextBridge.exposeInMainWorld('pensieveWorkspace', {
  setTheme: theme => ipcRenderer.send('pensieve:theme', theme),
  openModelSettings: () => ipcRenderer.send('pensieve:open-model-settings'),
  getUpdateState: () => ipcRenderer.invoke('pensieve:get-update-state').then(sanitizeUpdateState),
  checkForUpdates: () => ipcRenderer.invoke('pensieve:check-updates').then(sanitizeUpdateState),
  applyUpdate: () => ipcRenderer.invoke('pensieve:apply-update').then(res => ({
    ok: Boolean(res && res.ok),
    mode: res && (res.mode === 'hot' || res.mode === 'installer') ? res.mode : undefined,
    error: res && typeof res.error === 'string' ? res.error : undefined,
    state: sanitizeUpdateState(res && res.state),
  })),
  onUpdateState: callback => {
    const listener = (_event, raw) => {
      const clean = sanitizeUpdateState(raw);
      if (clean) callback(clean);
    };
    ipcRenderer.on('pensieve:update-state', listener);
    return () => ipcRenderer.removeListener('pensieve:update-state', listener);
  },
  onCommand: callback => {
    const listener = (_event, command) => {
      if (['search', 'focus', 'navigate:write', 'navigate:answer', 'navigate:more', 'navigate:inbox'].includes(command)) callback(command);
    };
    ipcRenderer.on('pensieve:command', listener);
    return () => ipcRenderer.removeListener('pensieve:command', listener);
  },
});
