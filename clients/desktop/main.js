'use strict';

const { app, BrowserWindow, Menu, shell, session, ipcMain, protocol, dialog, screen, safeStorage, nativeTheme } = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { normalizeServerUrl, sameAppURL } = require('./policy');
const { startLocalService, proxyLocalRequest } = require('./local-service');
const { startCaptureBridge } = require('./capture-bridge');
const { validateModelConfig, loadModelConfig, saveModelConfig, testModelConnection } = require('./model-settings');
const { restoreWindowBounds, normalizeLastDiaryPath } = require('./workspace-state');
const {
  DEFAULT_RELEASE_PAGE,
  UPDATE_MIRROR_CONFIG_NAME,
  isOfflineEnv,
  loadUpdateMirrorConfig,
  compareVersions,
  checkForUpdates,
} = require('./update-checker');
const {
  CURRENT_SHELL_ABI,
  resolveActiveResources,
  downloadAndStageHotUpdate,
  rollbackActiveHotUpdate,
  pruneUnusedHotUpdates,
} = require('./hot-update');

const APP_VERSION = typeof app.getVersion === 'function' ? app.getVersion() : require('./package.json').version;

const SMOKE = process.env.PENSIEVE_SMOKE === '1';
const LOCAL_URL = 'pensieve://app/';
const SETUP_FILE = path.join(__dirname, 'first-run.html');
const SETUP_URL = pathToFileURL(SETUP_FILE).href;
const MODEL_FILE = path.join(__dirname, 'model-settings.html');
const MODEL_URL = pathToFileURL(MODEL_FILE).href;
function resolveDesktopIconFile(filename) {
  if (typeof process.resourcesPath === 'string' && process.resourcesPath) {
    const packagedCandidate = path.join(process.resourcesPath, 'icons', filename);
    if (typeof fs.existsSync === 'function' && fs.existsSync(packagedCandidate)) return packagedCandidate;
  }
  return path.join(__dirname, 'build', filename);
}

const ALLOWED_ICON_PREFERENCES = new Set(['auto', 'dark', 'light']);
let dockIconApplied = false;

function normalizeIconPreference(value) {
  return ALLOWED_ICON_PREFERENCES.has(value) ? value : 'dark';
}

function resolveIconTone(preference = workspaceState.iconPreference) {
  const normalized = normalizeIconPreference(preference);
  if (normalized === 'light' || normalized === 'dark') return normalized;
  if (workspaceState.themeMode === 'system') {
    return Boolean(nativeTheme && nativeTheme.shouldUseDarkColors) ? 'dark' : 'light';
  }
  if (workspaceState.theme === 'light') return 'light';
  if (workspaceState.theme === 'dark') return 'dark';
  return Boolean(nativeTheme && nativeTheme.shouldUseDarkColors) ? 'dark' : 'light';
}

function resolveDesktopIconVariant(kind, tone = resolveIconTone()) {
  const suffix = tone === 'light' ? '-light' : '';
  if (kind === 'dock') return resolveDesktopIconFile(`icon${suffix}.png`);
  if (kind === 'static') {
    return resolveDesktopIconFile(process.platform === 'darwin' ? `icon${suffix}.icns` : `icon${suffix}.ico`);
  }
  return resolveDesktopIconFile(process.platform === 'win32' ? `icon${suffix}.ico` : `icon${suffix}.png`);
}

function getPublicIconPreference() {
  const preference = normalizeIconPreference(workspaceState.iconPreference);
  return { preference, resolved: resolveIconTone(preference) };
}

function applyDesktopIcon() {
  const state = getPublicIconPreference();
  if (process.platform === 'darwin') {
    if (
      app.dock &&
      typeof app.dock.setIcon === 'function' &&
      (!app.isPackaged || state.resolved === 'light' || dockIconApplied)
    ) {
      try {
        app.dock.setIcon(resolveDesktopIconVariant('dock', state.resolved));
        dockIconApplied = true;
      } catch { /* Dock icon updates must not prevent startup or window operations. */ }
    }
    return state;
  }
  const winIcon = resolveDesktopIconVariant('window', state.resolved);
  for (const win of BrowserWindow.getAllWindows()) {
    if (win && !win.isDestroyed() && typeof win.setIcon === 'function') {
      try { win.setIcon(winIcon); } catch { /* Ignore unsupported window icon updates. */ }
    }
  }
  return state;
}

function broadcastIconPreference() {
  if (!mainWindow || mainWindow.isDestroyed() || activeURL !== LOCAL_URL) return;
  mainWindow.webContents.send('pensieve:icon-preference', getPublicIconPreference());
}

function updateIconPreference(next, { notifyRenderer = false } = {}) {
  if (!ALLOWED_ICON_PREFERENCES.has(next)) return null;
  workspaceState.iconPreference = next;
  saveWorkspaceState(true);
  const state = applyDesktopIcon();
  buildMenu();
  if (notifyRenderer) broadcastIconPreference();
  return state;
}

function revealStaticIconAsset(tone) {
  if (tone !== 'dark' && tone !== 'light') return { ok: false, error: '无效的图标风格' };
  const file = resolveDesktopIconVariant('static', tone);
  if (typeof fs.existsSync === 'function' && !fs.existsSync(file)) {
    return { ok: false, error: '未找到对应的静态图标文件' };
  }
  if (shell && typeof shell.showItemInFolder === 'function') {
    shell.showItemInFolder(file);
    return { ok: true };
  }
  return { ok: false, error: '当前环境不支持打开图标所在目录' };
}
if (process.env.PENSIEVE_USER_DATA) app.setPath('userData', path.resolve(process.env.PENSIEVE_USER_DATA));
protocol.registerSchemesAsPrivileged([{ scheme: 'pensieve', privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true, stream: true } }]);

let mainWindow;
let setupWindow;
let modelWindow;
let localService;
let localStarting;
let captureBridge;
let activeURL;
let quitting = false;
let relaunchRequested = false;
let connecting = false;
let starting = false;
let modelBusy = false;
let workspaceState = {};
let stateTimer;
let updateTimer;
let updateCheckBusy = false;
let updateApplyBusy = false;
let serviceSwitching = false;
let serviceSwitchPromise = null;
let pendingUpdateResult = null;
let lastUpdateSummary = null;
const localWindows = new WeakSet();

function modelConfigPath() { return path.join(app.getPath('userData'), 'model-config.json'); }
function workspaceStatePath() { return path.join(app.getPath('userData'), 'desktop-state.json'); }

function saveWorkspaceState(immediate = false) {
  clearTimeout(stateTimer);
  const write = () => {
    try {
      const file = workspaceStatePath();
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(`${file}.tmp`, JSON.stringify(workspaceState), { mode: 0o600 });
      fs.renameSync(`${file}.tmp`, file);
    } catch { /* Layout preferences must not prevent writing or quitting. */ }
  };
  if (immediate) write(); else stateTimer = setTimeout(write, 300);
}

function rememberWindow(win) {
  if (win !== mainWindow || win.isDestroyed() || win.isMinimized()) return;
  workspaceState.bounds = win.getNormalBounds();
  workspaceState.maximized = win.isMaximized();
  saveWorkspaceState();
}

function rememberDiary(raw) {
  try {
    const url = new URL(raw);
    if (!sameAppURL(raw, LOCAL_URL) || url.pathname !== '/write') return;
    const board = url.searchParams.get('board');
    const location = board
      ? normalizeLastDiaryPath(`write?board=${board}`)
      : normalizeLastDiaryPath(`write?date=${url.searchParams.get('date') || new Date().toLocaleDateString('sv-SE')}`);
    if (location) { workspaceState.lastDiary = location; saveWorkspaceState(); }
  } catch { /* Only bundled dated diary or board locations are persisted. */ }
}

function trustedWindow(event, win, url) {
  return win && !win.isDestroyed() && event.sender === win.webContents &&
    event.senderFrame === event.sender.mainFrame && event.senderFrame.url.split('?')[0] === url;
}

function createModelWindow() {
  if (modelWindow && !modelWindow.isDestroyed()) { modelWindow.focus(); return; }
  const dark = workspaceState.theme === 'dark';
  const hasParent = Boolean(mainWindow && !mainWindow.isDestroyed());
  const parentBounds = hasParent
    ? (typeof mainWindow.getBounds === 'function' ? mainWindow.getBounds() : mainWindow.getNormalBounds?.())
    : null;
  const displays = screen.getAllDisplays();
  const workAreas = Array.isArray(displays) ? displays.map(d => d && d.workArea).filter(Boolean) : [];
  const area = (parentBounds && workAreas.find(a =>
    parentBounds.x < a.x + a.width && parentBounds.x + parentBounds.width > a.x &&
    parentBounds.y < a.y + a.height && parentBounds.y + parentBounds.height > a.y
  )) || workAreas[0];
  const width = area ? Math.min(580, Math.max(480, area.width - 32)) : 580;
  const height = area ? Math.min(760, Math.max(520, area.height - 32)) : 760;
  const anchor = parentBounds && [parentBounds.x, parentBounds.y, parentBounds.width, parentBounds.height].every(Number.isFinite)
    ? parentBounds
    : area;
  const marginX = area && area.width >= width + 16 ? 8 : 0;
  const marginY = area && area.height >= height + 16 ? 8 : 0;
  const position = anchor
    ? {
        x: area
          ? Math.max(area.x + marginX, Math.min(Math.round(anchor.x + (anchor.width - width) / 2), area.x + area.width - width - marginX))
          : Math.round(anchor.x + (anchor.width - width) / 2),
        y: area
          ? Math.max(area.y + marginY, Math.min(Math.round(anchor.y + (anchor.height - height) / 2), area.y + area.height - height - marginY))
          : Math.round(anchor.y + (anchor.height - height) / 2),
      }
    : {};
  modelWindow = new BrowserWindow({
    width,
    height,
    minWidth: Math.min(500, width),
    minHeight: Math.min(560, height),
    ...position,
    title: 'Pensieve · 模型设置',
    ...(process.platform !== 'darwin' ? { icon: resolveDesktopIconVariant('window') } : {}),
    frame: false,
    roundedCorners: false,
    hasShadow: true,
    acceptFirstMouse: true,
    ...(hasParent ? { parent: mainWindow } : {}),
    backgroundColor: dark ? '#1f2221' : '#ffffff',
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  modelWindow.setMenuBarVisibility(false);
  modelWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  modelWindow.webContents.on('will-navigate', event => event.preventDefault());
  modelWindow.on('closed', () => { modelWindow = null; });
  void modelWindow.loadFile(MODEL_FILE, { query: { theme: dark ? 'dark' : 'light', platform: process.platform } });
}

function configPath() {
  return process.env.PENSIEVE_CONFIG_PATH || path.join(app.getPath('userData'), 'pensieve-config.json');
}

function loadConfig() {
  try {
    const value = JSON.parse(fs.readFileSync(configPath(), 'utf8'));
    return { mode: value.mode === 'local' ? 'local' : value.serverUrl ? 'remote' : 'local', serverUrl: value.serverUrl ? normalizeServerUrl(value.serverUrl) : '' };
  } catch { return { mode: 'local', serverUrl: '' }; }
}

function saveConfig(config) {
  const file = configPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(`${file}.tmp`, JSON.stringify(config, null, 2), { mode: 0o600 });
  fs.renameSync(`${file}.tmp`, file);
}

function denyPermissions(ses) {
  ses.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  ses.setPermissionCheckHandler(() => false);
}

async function openExternal(raw) {
  try {
    const url = new URL(raw);
    if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) await shell.openExternal(url.href);
  } catch { /* 非网页链接和系统拒绝均不再导航。 */ }
}

function restrictNavigation(win, base) {
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (sameAppURL(url, base)) void win.loadURL(url).catch(() => {});
    else void openExternal(url);
    return { action: 'deny' };
  });
  for (const eventName of ['will-navigate', 'will-redirect']) {
    win.webContents.on(eventName, (event, url) => {
      if (sameAppURL(url, base)) return;
      event.preventDefault();
      void openExternal(url);
    });
  }
  win.webContents.on('will-attach-webview', event => event.preventDefault());
}

function createSetupWindow(error = '') {
  if (setupWindow && !setupWindow.isDestroyed()) { setupWindow.focus(); return; }
  const dark =
    workspaceState.theme === 'dark' ||
    (workspaceState.theme !== 'light' && Boolean(nativeTheme && nativeTheme.shouldUseDarkColors));
  setupWindow = new BrowserWindow({
    width: 520, height: 610, minWidth: 440, minHeight: 540,
    title: 'Pensieve · 数据位置', backgroundColor: dark ? '#1d201f' : '#f7f8f6',
    ...(process.platform !== 'darwin' ? { icon: resolveDesktopIconVariant('window') } : {}),
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  setupWindow.setMenuBarVisibility(false);
  setupWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  setupWindow.webContents.on('will-navigate', event => event.preventDefault());
  setupWindow.on('closed', () => { setupWindow = null; });
  void setupWindow.loadFile(SETUP_FILE, { query: { error } });
}

function bundledResourcesRoot() {
  return app.isPackaged && process.resourcesPath ? process.resourcesPath : path.resolve(__dirname, '../..');
}

function currentResourceResolution() {
  return resolveActiveResources({
    userDataDir: app.getPath('userData'),
    bundledResources: bundledResourcesRoot(),
    isPackaged: Boolean(app.isPackaged),
    shellVersion: APP_VERSION,
    shellAbi: CURRENT_SHELL_ABI,
    platform: process.platform,
  });
}

async function getLocalService() {
  if (localService) return localService;
  if (!localStarting) {
    localStarting = (async () => {
      let modelEnv;
      try {
        const config = await loadModelConfig(modelConfigPath(), safeStorage);
        modelEnv = {
          PENSIEVE_LLM_BASE_URL: config.baseUrl,
          PENSIEVE_LLM_API_KEY: config.apiKey,
          PENSIEVE_LLM_MODEL: config.model,
          PENSIEVE_DECISION_BASE_URL: config.decisionBaseUrl || '',
          PENSIEVE_DECISION_MODEL: config.decisionBaseUrl ? (config.decisionModel || 'Qwen/Qwen3-0.6B') : '',
          PENSIEVE_DECISION_API_KEY: config.decisionBaseUrl ? (config.decisionApiKey || '') : '',
          PENSIEVE_DEEP_LLM_BASE_URL: config.deepBaseUrl || '',
          PENSIEVE_DEEP_LLM_MODEL: config.deepBaseUrl ? (config.deepModel || '') : '',
          PENSIEVE_DEEP_LLM_API_KEY: config.deepBaseUrl ? (config.deepApiKey || '') : '',
        };
      } catch {
        // A locked credential store must leave local writing available.
        modelEnv = {
          PENSIEVE_LLM_BASE_URL: '', PENSIEVE_LLM_API_KEY: '', PENSIEVE_LLM_MODEL: '',
          LLM_BASE_URL: '', LLM_API_KEY: '', LLM_MODEL: '',
          PENSIEVE_DECISION_BASE_URL: '', PENSIEVE_DECISION_MODEL: '', PENSIEVE_DECISION_API_KEY: '',
          PENSIEVE_DEEP_LLM_BASE_URL: '', PENSIEVE_DEEP_LLM_MODEL: '', PENSIEVE_DEEP_LLM_API_KEY: '',
        };
      }
      const onServiceExit = () => {
        localService = null;
        if (!quitting && !serviceSwitching) {
          dialog.showErrorBox('本地服务已停止', '本地草稿仍保存在此设备。请退出并重新打开应用。');
        }
      };
      if (!captureBridge) {
        captureBridge = await startCaptureBridge({
          getMainWindow: () => mainWindow,
          getTheme: () => (workspaceState.theme === 'dark' ? 'dark' : 'light'),
          BrowserWindowCtor: BrowserWindow,
        });
      }
      const captureEnv = {
        PENSIEVE_DESKTOP_CAPTURE_URL: captureBridge.url,
        PENSIEVE_DESKTOP_CAPTURE_TOKEN: captureBridge.token,
      };
      const resolved = currentResourceResolution();
      if (!resolved.hotUpdated) {
        return startLocalService({ app, modelEnv, captureEnv, onExit: onServiceExit });
      }
      try {
        return await startLocalService({ app, modelEnv, captureEnv, resourcePaths: resolved.paths, onExit: onServiceExit });
      } catch (hotError) {
        if (serviceSwitching) throw hotError;
        // 启动自愈：热更新资源若启动失败，自动回滚至内置资源，保证本地日记可正常打开
        rollbackActiveHotUpdate(app.getPath('userData'), null);
        return startLocalService({ app, modelEnv, captureEnv, onExit: onServiceExit });
      }
    })().then(service => { localService = service; return service; }).finally(() => { localStarting = null; });
  }
  return localStarting;
}

function closeWorkspace(win) {
  if (!win || win.isDestroyed()) return Promise.resolve(true);
  const contents = win.webContents;
  return new Promise(resolve => {
    const finish = closed => {
      win.removeListener('closed', onClosed);
      contents.removeListener('will-prevent-unload', onPreventUnload);
      resolve(closed);
    };
    const onClosed = () => finish(true);
    // The confirmation handler was registered first and has already made its decision.
    const onPreventUnload = event => { if (!event.defaultPrevented) finish(false); };
    win.once('closed', onClosed);
    contents.on('will-prevent-unload', onPreventUnload);
    win.close();
  });
}

async function createMainWindow(url, commit = () => {}) {
  const local = url === LOCAL_URL;
  if (local) await getLocalService();
  const previous = mainWindow;
  const bounds = restoreWindowBounds(workspaceState.bounds, screen.getAllDisplays());
  const maximized = workspaceState.maximized === true;
  const dark = workspaceState.theme === 'dark';
  const win = new BrowserWindow({
    ...bounds, minWidth: Math.min(620, bounds.width), minHeight: Math.min(480, bounds.height), show: false,
    title: local ? 'Pensieve · 本机数据' : 'Pensieve · 服务器数据', backgroundColor: local ? (dark ? '#282b29' : '#f4f4f3') : '#f5f7fa',
    ...(process.platform !== 'darwin' ? { icon: resolveDesktopIconVariant('window') } : {}),
    // Only the bundled workspace reserves space for native window controls.
    ...(local && process.platform === 'darwin' ? { titleBarStyle: 'hidden', trafficLightPosition: { x: 14, y: 15 } } : {}),
    ...(local && process.platform === 'win32' ? { titleBarStyle: 'hidden', titleBarOverlay: { height: 44, color: dark ? '#282b29' : '#f4f4f3', symbolColor: dark ? '#e4e6e3' : '#303432' } } : {}),
    autoHideMenuBar: process.platform === 'win32',
    webPreferences: { partition: local ? 'persist:pensieve-local' : 'persist:pensieve', contextIsolation: true, nodeIntegration: false, sandbox: true,
      ...(local ? { preload: path.join(__dirname, 'workspace-preload.js') } : {}) },
  });
  if (local) localWindows.add(win);
  restrictNavigation(win, url);
  win.webContents.on('will-prevent-unload', event => {
    const leave = dialog.showMessageBoxSync(win, {
      type: 'question', title: '离开 Pensieve？', message: '尚有未确认的内容，离开后将丢失。',
      buttons: ['继续留在应用', '放弃未确认内容并离开'], defaultId: 0, cancelId: 0, noLink: true,
    });
    if (leave === 1) event.preventDefault();
    else relaunchRequested = false;
  });
  win.on('page-title-updated', event => event.preventDefault());
  win.on('closed', () => { if (mainWindow === win) mainWindow = null; });
  try {
    const lastDiary = local && normalizeLastDiaryPath(workspaceState.lastDiary);
    await win.loadURL(lastDiary ? new URL(lastDiary, LOCAL_URL).href : url);
    if (!await closeWorkspace(previous)) throw new Error('已取消切换，未确认内容仍保留在当前窗口。');
    commit();
    mainWindow = win;
    activeURL = url;
    if (local) rememberDiary(win.webContents.getURL());
    if (maximized) win.maximize();
    win.show();
    rememberWindow(win);
    if (setupWindow && !setupWindow.isDestroyed()) setupWindow.close();
    for (const event of ['resize', 'move', 'maximize', 'unmaximize']) win.on(event, () => rememberWindow(win));
    win.on('close', () => { rememberWindow(win); saveWorkspaceState(true); });
    if (local) {
      win.webContents.on('did-navigate', (_event, location) => rememberDiary(location));
      win.webContents.on('did-navigate-in-page', (_event, location, isMainFrame) => {
        if (isMainFrame) rememberDiary(location);
      });
    }
    win.webContents.on('did-fail-load', (_event, code, _description, _url, isMainFrame) => {
      if (isMainFrame && code !== -3 && !quitting) createSetupWindow('页面加载失败，请检查连接或切换到本机数据。');
    });
    if (SMOKE) {
      const ok = await win.webContents.executeJavaScript("fetch(new URL('api/health', location.href)).then(r => r.ok)");
      if (!ok) throw new Error('API smoke failed');
      console.log(`PENSIEVE_SMOKE_OK ${url}`);
      app.quit();
    }
  } catch (error) {
    win.destroy();
    throw error;
  }
}

async function checkHealth(serverUrl) {
  const response = await fetch(new URL('api/health', serverUrl), { signal: AbortSignal.timeout(8000), redirect: 'error' });
  if (!response.ok || (await response.json()).ok !== true) throw new Error('无法连接 Pensieve 服务器，请检查地址与网络');
}

function parentForDialog() {
  return mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
}

function trustedLocalWorkspace(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  return Boolean(
    win && !win.isDestroyed() && localWindows.has(win) &&
    event.senderFrame === event.sender.mainFrame && sameAppURL(event.senderFrame.url, LOCAL_URL),
  );
}

function getPublicUpdateState() {
  const active = currentResourceResolution();
  const base = {
    phase: 'idle',
    currentVersion: active.version,
    shellVersion: APP_VERSION,
    hotUpdated: active.hotUpdated,
  };
  if (!lastUpdateSummary) return base;
  if (
    lastUpdateSummary.latestVersion &&
    lastUpdateSummary.phase !== 'applied' &&
    lastUpdateSummary.phase !== 'downloading' &&
    lastUpdateSummary.phase !== 'applying' &&
    compareVersions(active.version, lastUpdateSummary.latestVersion) >= 0
  ) {
    return { ...base, phase: 'up-to-date', latestVersion: active.version, message: '当前已是最新版本' };
  }
  return { ...base, ...lastUpdateSummary };
}

function broadcastUpdateState() {
  const snapshot = getPublicUpdateState();
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed() && localWindows.has(win) && sameAppURL(win.webContents.getURL(), LOCAL_URL)) {
      win.webContents.send('pensieve:update-state', snapshot);
    }
  }
  return snapshot;
}

function setUpdateSummary(next) {
  lastUpdateSummary = next;
  return broadcastUpdateState();
}

async function performApplyUpdate() {
  if (updateApplyBusy || quitting) {
    return { ok: false, error: '更新操作正在进行，请稍候', state: getPublicUpdateState() };
  }
  if (!pendingUpdateResult || pendingUpdateResult.status !== 'available') {
    await runUpdateCheck({ interactive: true, source: 'renderer' });
  }
  if (!pendingUpdateResult || pendingUpdateResult.status !== 'available') {
    return { ok: true, state: getPublicUpdateState() };
  }

  const targetResult = pendingUpdateResult;
  if (targetResult.updateMode !== 'hot' || !targetResult.hotUpdate) {
    await openExternal(targetResult.downloadUrl || targetResult.releaseUrl || DEFAULT_RELEASE_PAGE);
    return { ok: true, mode: 'installer', state: getPublicUpdateState() };
  }

  updateApplyBusy = true;
  const { manifest, bundle } = targetResult.hotUpdate;
  const previousResolution = currentResourceResolution();
  let lastProgressBroadcastAt = 0;
  let lastPercent = -1;

  try {
    setUpdateSummary({
      phase: 'downloading',
      latestVersion: targetResult.latestVersion,
      updateMode: 'hot',
      progressPercent: 0,
      downloadedBytes: 0,
      totalBytes: bundle.size,
      notes: targetResult.notes,
      message: `正在下载 v${targetResult.latestVersion} 热更新资源包…`,
    });

    await downloadAndStageHotUpdate({
      manifest,
      bundle,
      userDataDir: app.getPath('userData'),
      currentActiveRecord: previousResolution.activeRecord,
      shellVersion: APP_VERSION,
      platform: process.platform,
      onProgress: ({ downloadedBytes, totalBytes, percent }) => {
        const now = Date.now();
        if (percent === 100 || percent - lastPercent >= 2 || now - lastProgressBroadcastAt >= 120) {
          lastPercent = percent;
          lastProgressBroadcastAt = now;
          setUpdateSummary({
            phase: 'downloading',
            latestVersion: targetResult.latestVersion,
            updateMode: 'hot',
            progressPercent: percent,
            downloadedBytes,
            totalBytes,
            notes: targetResult.notes,
            message: `正在下载热更新 ${percent}%…`,
          });
        }
      },
    });

    if (quitting) return { ok: false, error: '应用正在退出', state: getPublicUpdateState() };

    setUpdateSummary({
      phase: 'applying',
      latestVersion: targetResult.latestVersion,
      updateMode: 'hot',
      progressPercent: 100,
      totalBytes: bundle.size,
      notes: targetResult.notes,
      message: `正在切换至 v${targetResult.latestVersion} 服务…`,
    });

    serviceSwitching = true;
    serviceSwitchPromise = (async () => {
      const oldService = localService || (localStarting ? await localStarting.catch(() => null) : null);
      localService = null;
      try {
        if (oldService) await oldService.stop();
        await getLocalService();
      } catch (switchError) {
        rollbackActiveHotUpdate(app.getPath('userData'), previousResolution.activeRecord);
        await getLocalService().catch(() => {});
        throw new Error(
          `新版本服务启动失败，已自动回退至 v${previousResolution.version}（${switchError && switchError.message ? switchError.message : '握手异常'}）`,
        );
      } finally {
        serviceSwitching = false;
      }
    })();

    try {
      await serviceSwitchPromise;
    } finally {
      serviceSwitchPromise = null;
    }

    pendingUpdateResult = null;
    void pruneUnusedHotUpdates(app.getPath('userData'));
    const nextState = setUpdateSummary({
      phase: 'applied',
      latestVersion: manifest.version,
      updateMode: 'hot',
      progressPercent: 100,
      message: `已更新至 v${manifest.version}`,
    });

    if (mainWindow && !mainWindow.isDestroyed() && activeURL === LOCAL_URL) {
      mainWindow.webContents.reload();
    }
    return { ok: true, mode: 'hot', state: nextState };
  } catch (error) {
    const errMsg = error && error.message ? error.message : '热更新失败';
    const failState = setUpdateSummary({
      phase: 'error',
      latestVersion: targetResult.latestVersion,
      updateMode: 'hot',
      notes: targetResult.notes,
      message: errMsg,
    });
    return { ok: false, error: errMsg, state: failState };
  } finally {
    updateApplyBusy = false;
  }
}

function updateMirrorConfigPath() {
  if (app.isPackaged && typeof process.resourcesPath === 'string' && process.resourcesPath) {
    return path.join(process.resourcesPath, UPDATE_MIRROR_CONFIG_NAME);
  }
  return path.join(__dirname, 'resources', UPDATE_MIRROR_CONFIG_NAME);
}

function defaultReleasePageUrl() {
  const cfg = loadUpdateMirrorConfig({ env: process.env, configPath: updateMirrorConfigPath() });
  return cfg.releasePageUrl || DEFAULT_RELEASE_PAGE;
}

async function runUpdateCheck({ interactive = false, source = 'menu' } = {}) {
  if (updateCheckBusy || updateApplyBusy || quitting) return getPublicUpdateState();
  if (!interactive && (SMOKE || process.env.PENSIEVE_DISABLE_UPDATE_CHECK === '1' || isOfflineEnv(process.env))) {
    return getPublicUpdateState();
  }
  updateCheckBusy = true;
  const showNativeDialogs = source !== 'renderer';
  try {
    const active = currentResourceResolution();
    setUpdateSummary({ phase: 'checking', message: '正在检查新版本…' });
    const result = await checkForUpdates({
      currentVersion: active.version,
      shellVersion: APP_VERSION,
      shellAbi: CURRENT_SHELL_ABI,
      effectiveBackendVersion: active.backendVersion,
      platform: process.platform,
      arch: process.arch || 'x64',
      env: process.env,
      mirrorConfigPath: updateMirrorConfigPath(),
    });
    if (quitting) return getPublicUpdateState();
    const owner = parentForDialog();
    if (result.status === 'offline') {
      pendingUpdateResult = null;
      setUpdateSummary({ phase: 'offline', message: '当前处于离线模式' });
      if (interactive && showNativeDialogs && typeof dialog.showMessageBox === 'function') {
        await dialog.showMessageBox(owner, {
          type: 'info',
          title: 'Pensieve · 检查更新',
          message: '当前处于离线模式',
          detail: '已设置 PENSIEVE_OFFLINE=1，系统已跳过在线检查更新。如需检查新版，请先关闭离线模式。',
          buttons: ['知道了'],
        });
      }
      return getPublicUpdateState();
    }
    if (result.status === 'up-to-date') {
      pendingUpdateResult = null;
      setUpdateSummary({
        phase: 'up-to-date',
        latestVersion: result.latestVersion,
        message: `当前已是最新版本（v${result.currentVersion}）`,
      });
      if (interactive && showNativeDialogs && typeof dialog.showMessageBox === 'function') {
        await dialog.showMessageBox(owner, {
          type: 'info',
          title: 'Pensieve · 检查更新',
          message: `当前已是最新版本（v${result.currentVersion}）`,
          detail: '无需更新。你也可以随时在 GitHub Releases 查看完整历史版本。',
          buttons: ['好的'],
        });
      }
      return getPublicUpdateState();
    }
    if (result.status === 'available') {
      pendingUpdateResult = result;
      const isHot = result.updateMode === 'hot' && Boolean(result.hotUpdate);
      setUpdateSummary({
        phase: 'available',
        latestVersion: result.latestVersion,
        updateMode: isHot ? 'hot' : 'installer',
        totalBytes: isHot ? result.hotUpdate.bundle.size : undefined,
        notes: result.notes,
        message: isHot
          ? `发现新版本 v${result.latestVersion}，可直接在页面一键热更新`
          : `发现新版本 v${result.latestVersion}，需下载安装包升级`,
      });

      // 本地工作区的启动自动检查直接在页面顶栏和侧栏呈现非打断更新按钮；菜单点击或远程模式才弹原生框
      if (!interactive && activeURL === LOCAL_URL) return getPublicUpdateState();
      if (!interactive && workspaceState.skippedUpdateVersion === result.latestVersion) return getPublicUpdateState();
      if (!showNativeDialogs || typeof dialog.showMessageBox !== 'function') return getPublicUpdateState();

      const assetLine = isHot
        ? `支持免重装直接热更新（资源包：${result.hotUpdate.bundle.assetName}），点击「立即热更新」将在应用内自动下载校验并无缝切换，本地日记与加密密钥全部保留。`
        : result.assetName
          ? `已匹配当前系统安装包：${result.assetName}\n下载完成后直接覆盖安装即可，本地日记与加密模型设置会自动保留。`
          : '点击下载将打开 GitHub Releases 页面选择对应系统安装包。';
      const detail = result.notes ? `${assetLine}\n\n更新摘要：\n${result.notes}` : assetLine;
      const primaryButton = isHot ? '立即热更新（免重装）' : '下载新版安装包';
      const buttons = interactive
        ? [primaryButton, '查看发布说明', '稍后提醒']
        : [primaryButton, '查看发布说明', '稍后提醒', '跳过此版本'];
      const { response } = await dialog.showMessageBox(owner, {
        type: 'info',
        title: 'Pensieve · 发现新版本',
        message: `发现新版本 v${result.latestVersion}（当前 v${result.currentVersion}）`,
        detail,
        buttons,
        defaultId: 0,
        cancelId: 2,
        noLink: true,
      });
      if (response === 0) {
        if (isHot) await performApplyUpdate();
        else await openExternal(result.downloadUrl || result.releaseUrl);
      } else if (response === 1) {
        await openExternal(result.releaseUrl);
      } else if (!interactive && response === 3) {
        workspaceState.skippedUpdateVersion = result.latestVersion;
        saveWorkspaceState(true);
      }
    }
  } catch (error) {
    const errMsg = error && error.message ? error.message : '网络请求失败';
    setUpdateSummary({ phase: 'error', message: errMsg });
    if (interactive && showNativeDialogs && !quitting && typeof dialog.showMessageBox === 'function') {
      const fallbackPage = defaultReleasePageUrl();
      const { response } = await dialog.showMessageBox(parentForDialog(), {
        type: 'warning',
        title: 'Pensieve · 检查更新失败',
        message: '暂时无法连接更新服务器',
        detail: `${errMsg}。请检查网络后重试，或直接打开发布页下载最新安装包。`,
        buttons: ['打开发布页', '关闭'],
        defaultId: 1,
        cancelId: 1,
        noLink: true,
      });
      if (response === 0) await openExternal(fallbackPage);
    }
  } finally {
    updateCheckBusy = false;
  }
  return getPublicUpdateState();
}

function scheduleStartupUpdateCheck() {
  if (SMOKE || process.env.PENSIEVE_DISABLE_UPDATE_CHECK === '1' || isOfflineEnv(process.env)) return;
  clearTimeout(updateTimer);
  updateTimer = setTimeout(() => { void runUpdateCheck({ interactive: false, source: 'startup' }); }, 6000);
}

function buildMenu() {
  const navigate = route => {
    if (!mainWindow || mainWindow.isDestroyed() || !activeURL) return;
    if (activeURL === LOCAL_URL) command(`navigate:${route}`);
    else void mainWindow.loadURL(new URL(route, activeURL).href).catch(() => createSetupWindow('页面加载失败，请检查连接。'));
  };
  const command = value => {
    if (mainWindow && !mainWindow.isDestroyed() && activeURL === LOCAL_URL) mainWindow.webContents.send('pensieve:command', value);
  };
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(process.platform === 'darwin' ? [{ role: 'appMenu' }] : []),
    { label: '文件', submenu: [
      { label: '思考图谱', accelerator: 'CmdOrCtrl+1', click: () => navigate('write') },
      { label: '核对', accelerator: 'CmdOrCtrl+2', click: () => navigate('answer') },
      { label: '备份与数据管理', accelerator: 'CmdOrCtrl+3', click: () => navigate('more') },
      { label: '资料收件箱与导入', accelerator: 'CmdOrCtrl+4', click: () => navigate('inbox') },
      { label: '搜索日记…', accelerator: 'CmdOrCtrl+K', click: () => command('search') },
      { label: '切换专注模式', accelerator: 'CmdOrCtrl+Shift+F', click: () => command('focus') },
      { type: 'separator' },
      { label: '模型设置…', accelerator: 'CmdOrCtrl+,', click: createModelWindow },
      {
        label: '应用图标',
        submenu: [
          {
            label: '深色 · 曜石青玉',
            type: 'radio',
            checked: normalizeIconPreference(workspaceState.iconPreference) === 'dark',
            click: () => updateIconPreference('dark', { notifyRenderer: true }),
          },
          {
            label: '浅色 · 暖亚麻墨玉',
            type: 'radio',
            checked: normalizeIconPreference(workspaceState.iconPreference) === 'light',
            click: () => updateIconPreference('light', { notifyRenderer: true }),
          },
          {
            label: '跟随界面主题',
            type: 'radio',
            checked: normalizeIconPreference(workspaceState.iconPreference) === 'auto',
            click: () => updateIconPreference('auto', { notifyRenderer: true }),
          },
          { type: 'separator' },
          {
            label: process.platform === 'darwin' ? '在访达中显示浅色图标 (.icns)…' : '在文件夹中显示浅色图标 (.ico)…',
            click: () => {
              const res = revealStaticIconAsset('light');
              if (!res.ok && res.error) dialog.showErrorBox('无法打开图标文件', res.error);
            },
          },
          {
            label: process.platform === 'darwin' ? '在访达中显示深色图标 (.icns)…' : '在文件夹中显示深色图标 (.ico)…',
            click: () => {
              const res = revealStaticIconAsset('dark');
              if (!res.ok && res.error) dialog.showErrorBox('无法打开图标文件', res.error);
            },
          },
        ],
      },
      { label: '选择本机或服务器…', accelerator: 'CmdOrCtrl+U', click: () => createSetupWindow() },
      { label: '检查更新…', click: () => void runUpdateCheck({ interactive: true }) },
      { label: '打开本机数据文件夹', click: async () => {
        const folder = path.join(app.getPath('userData'), 'local');
        fs.mkdirSync(folder, { recursive: true, mode: 0o700 });
        const error = await shell.openPath(folder);
        if (error) dialog.showErrorBox('无法打开数据文件夹', error);
      } },
      ...(process.platform === 'darwin' ? [] : [{ role: 'quit' }]),
    ] },
    { role: 'editMenu' }, { role: 'viewMenu' }, { role: 'windowMenu' },
  ]));
}

function trustedSetup(event) {
  return trustedWindow(event, setupWindow, SETUP_URL);
}

ipcMain.on('pensieve:theme', (event, theme, mode) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (!win || win.isDestroyed() || !localWindows.has(win) ||
      event.senderFrame !== event.sender.mainFrame || !sameAppURL(event.senderFrame.url, LOCAL_URL) || !['light', 'dark'].includes(theme)) return;
  workspaceState.theme = theme;
  workspaceState.themeMode = ['light', 'dark', 'system'].includes(mode) ? mode : theme;
  saveWorkspaceState();
  if (normalizeIconPreference(workspaceState.iconPreference) === 'auto') {
    applyDesktopIcon();
  }
  if (process.platform === 'win32') win.setTitleBarOverlay({
    height: 44, color: theme === 'dark' ? '#282b29' : '#f4f4f3', symbolColor: theme === 'dark' ? '#e4e6e3' : '#303432',
  });
});

ipcMain.handle('pensieve:get-icon-preference', event => {
  if (!trustedLocalWorkspace(event)) return null;
  return getPublicIconPreference();
});

ipcMain.handle('pensieve:set-icon-preference', (event, preference) => {
  if (!trustedLocalWorkspace(event)) return null;
  return updateIconPreference(preference, { notifyRenderer: false });
});

ipcMain.handle('pensieve:reveal-icon-asset', (event, tone) => {
  if (!trustedLocalWorkspace(event)) return { ok: false, error: '图标操作来源不受信任' };
  return revealStaticIconAsset(tone);
});

ipcMain.on('pensieve:open-model-settings', event => {
  if (!trustedLocalWorkspace(event)) return;
  createModelWindow();
});

ipcMain.handle('pensieve:get-update-state', event => {
  if (!trustedLocalWorkspace(event)) return null;
  return getPublicUpdateState();
});

ipcMain.handle('pensieve:check-updates', async event => {
  if (!trustedLocalWorkspace(event)) return null;
  return runUpdateCheck({ interactive: true, source: 'renderer' });
});

ipcMain.handle('pensieve:apply-update', async event => {
  if (!trustedLocalWorkspace(event)) return { ok: false, error: '更新请求来源不受信任' };
  return performApplyUpdate();
});

ipcMain.handle('pensieve:get-model-config', async event => {
  if (!trustedWindow(event, modelWindow, MODEL_URL)) return { ok: false, error: '设置请求来源不受信任' };
  try {
    const config = await loadModelConfig(modelConfigPath(), safeStorage);
    return {
      ok: true,
      baseUrl: config.baseUrl,
      model: config.model,
      hasKey: !!config.apiKey,
      ...(config.decisionBaseUrl
        ? {
            decisionBaseUrl: config.decisionBaseUrl,
            decisionModel: config.decisionModel || 'Qwen/Qwen3-0.6B',
            hasDecisionKey: !!config.decisionApiKey,
          }
        : {}),
      ...(config.deepBaseUrl
        ? { deepBaseUrl: config.deepBaseUrl, deepModel: config.deepModel, hasDeepKey: !!config.deepApiKey }
        : {}),
      source: config.source,
    };
  } catch (error) { return { ok: false, error: error.message }; }
});
for (const action of ['save', 'test', 'clear']) ipcMain.handle(`pensieve:${action}-model-config`, async (event, value) => {
  if (!trustedWindow(event, modelWindow, MODEL_URL)) return { ok: false, error: '设置请求来源不受信任' };
  if (modelBusy) return { ok: false, error: '模型设置操作正在进行，请稍候' };
  modelBusy = true;
  try {
    if (action === 'clear') await fs.promises.rm(modelConfigPath(), { force: true });
    else {
      let previous = {};
      try { previous = await loadModelConfig(modelConfigPath(), safeStorage); } catch { /* A newly entered key can replace an unreadable one. */ }
      const config = validateModelConfig(value, previous);
      if (action === 'save') await saveModelConfig(modelConfigPath(), config, safeStorage);
      else await testModelConnection(config);
    }
    return { ok: true };
  } catch (error) {
    return { ok: false, error: error.code ? '设置未能保存，请检查本机数据目录的访问权限' : error.message };
  } finally { modelBusy = false; }
});
ipcMain.handle('pensieve:close-model-settings', event => {
  if (!trustedWindow(event, modelWindow, MODEL_URL)) return { ok: false, error: '设置请求来源不受信任' };
  modelWindow.close();
  return { ok: true };
});
ipcMain.handle('pensieve:restart', event => {
  if (!trustedWindow(event, modelWindow, MODEL_URL) || modelBusy) return;
  relaunchRequested = true;
  app.quit();
});

ipcMain.handle('pensieve:get-config', event => trustedSetup(event) ? loadConfig() : {});
ipcMain.handle('pensieve:connect', async (event, selection) => {
  if (!trustedSetup(event)) return { ok: false, error: '连接请求来源不受信任' };
  if (connecting) return { ok: false, error: '正在打开，请稍候' };
  connecting = true;
  try {
    if (!selection || !['local', 'remote'].includes(selection.mode)) throw new Error('请选择数据位置');
    const config = loadConfig();
    config.mode = selection.mode;
    if (selection.mode === 'remote') {
      config.serverUrl = normalizeServerUrl(selection.serverUrl);
      await checkHealth(config.serverUrl);
    }
    await createMainWindow(config.mode === 'local' ? LOCAL_URL : config.serverUrl, () => saveConfig(config));
    return { ok: true };
  } catch (error) {
    return { ok: false, error: error.message.startsWith('ERR_') ? '连接失败，请检查地址与网络后重试' : error.message };
  } finally { connecting = false; }
});

async function start() {
  if (starting) return;
  starting = true;
  try {
    const config = loadConfig();
    const url = process.env.PENSIEVE_SERVER_URL ? normalizeServerUrl(process.env.PENSIEVE_SERVER_URL) : config.mode === 'remote' ? config.serverUrl : LOCAL_URL;
    await createMainWindow(url);
  } catch (error) {
    if (SMOKE) { console.error(`PENSIEVE_SMOKE_FAIL ${error.message}`); process.exitCode = 1; app.quit(); }
    else createSetupWindow('启动失败，请重试本机数据，或检查服务器地址。');
  } finally { starting = false; }
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance', () => {
    const win = mainWindow || setupWindow;
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
  });
  app.whenReady().then(() => {
    try {
      const saved = JSON.parse(fs.readFileSync(workspaceStatePath(), 'utf8'));
      if (saved && typeof saved === 'object' && !Array.isArray(saved)) workspaceState = saved;
    } catch { /* New or damaged layout preferences use visible defaults. */ }
    applyDesktopIcon();
    if (nativeTheme && typeof nativeTheme.on === 'function') {
      nativeTheme.on('updated', () => {
        if (normalizeIconPreference(workspaceState.iconPreference) === 'auto') {
          applyDesktopIcon();
          broadcastIconPreference();
        }
      });
    }
    for (const partition of ['persist:pensieve', 'persist:pensieve-local']) denyPermissions(session.fromPartition(partition));
    denyPermissions(session.defaultSession);
    session.fromPartition('persist:pensieve-local').protocol.handle('pensieve', async request => {
      if (serviceSwitchPromise) await serviceSwitchPromise.catch(() => {});
      const service = localService || (localStarting ? await localStarting.catch(() => null) : null);
      if (!service) return new Response('本地服务未启动', { status: 503 });
      return proxyLocalRequest(request, service);
    });
    buildMenu();
    void pruneUnusedHotUpdates(app.getPath('userData'));
    scheduleStartupUpdateCheck();
    return start();
  }).catch(error => { dialog.showErrorBox('无法启动 Pensieve', error.message); app.quit(); });
  app.on('window-all-closed', () => { if (process.platform !== 'darwin' && !starting && !connecting) app.quit(); });
  app.on('activate', () => { if (!quitting && BrowserWindow.getAllWindows().length === 0) void start(); });
  app.on('before-quit', () => { clearTimeout(updateTimer); saveWorkspaceState(true); });
  app.on('will-quit', event => {
    if (!localService && !localStarting && !captureBridge) {
      if (relaunchRequested) { relaunchRequested = false; app.relaunch(); }
      return;
    }
    event.preventDefault();
    if (quitting) return;
    quitting = true;
    void (async () => {
      try {
        const service = localService || (localStarting ? await localStarting.catch(() => null) : null);
        if (service) await service.stop();
        if (captureBridge) await captureBridge.stop();
      } finally {
        localService = null;
        localStarting = null;
        captureBridge = null;
        app.quit();
      }
    })();
  });
}
