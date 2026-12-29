'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { test } = require('node:test');
const vm = require('node:vm');

const mainFile = path.join(__dirname, '../main.js');
const plain = value => JSON.parse(JSON.stringify(value));
const tick = () => new Promise(resolve => setImmediate(resolve));
const cancelable = () => ({ defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } });

function harness(platform = 'win32', options = {}) {
  const windows = [];
  const handlers = new Map();
  const listeners = new Map();
  const calls = { load: 0, save: [], test: [], removed: [], writes: [], revealed: [], relaunch: 0, quit: 0,
    dialogs: [], timeline: [], stops: 0, captureStops: 0, captureEnv: null, exited: 0, reloads: 0, serviceAlive: false };
  const config = { baseUrl: 'https://models.example/v1', model: 'test-model', apiKey: 'private-test-key', source: 'saved' };
  let menu;
  let choice = options.choice ?? 0;
  let nativeQuitting = false;
  let resolveReady;
  const ready = new Promise(resolve => { resolveReady = resolve; });
  const nativeApp = Object.assign(new EventEmitter(), {
    requestSingleInstanceLock: () => !!options.lifecycle,
    whenReady: () => ready,
    getPath: () => '/test/user-data',
    relaunch() { calls.relaunch++; },
    quit() {
      calls.quit++;
      if (!options.lifecycle) return;
      // Model Electron's documented lifecycle, independently of the production listeners.
      const before = cancelable();
      calls.timeline.push('before-quit');
      this.emit('before-quit', before);
      if (before.defaultPrevented) return;
      nativeQuitting = true;
      try { for (const window of BrowserWindow.getAllWindows()) window.close(); }
      finally { nativeQuitting = false; }
      if (BrowserWindow.getAllWindows().length) return;
      const will = cancelable();
      calls.timeline.push('will-quit');
      this.emit('will-quit', will);
      if (!will.defaultPrevented) {
        calls.timeline.push('quit');
        calls.exited++;
        this.emit('quit');
      }
    },
  });
  class BrowserWindow extends EventEmitter {
    constructor(settings) {
      super();
      this.options = settings;
      this.destroyed = false;
      this.minimized = false;
      this.maximized = false;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: '' }, sent: [], setWindowOpenHandler() {},
        send(channel, value) { this.sent.push([channel, value]); },
        getURL() { return this.mainFrame.url; },
        reload: () => { if (this.allowUnload()) calls.reloads++; },
      });
      this.normalBounds = { x: settings.x, y: settings.y, width: settings.width, height: settings.height };
      this.overlays = [];
      this.icons = [];
      windows.push(this);
    }
    async loadURL(url) { this.webContents.mainFrame.url = url; await options.onLoad?.(this, api); }
    async loadFile(file, options = {}) {
      const url = new URL(pathToFileURL(file));
      for (const [key, value] of Object.entries(options.query || {})) url.searchParams.set(key, value);
      this.webContents.mainFrame.url = url.href;
    }
    show() {}
    focus() {}
    setMenuBarVisibility() {}
    allowUnload() {
      if (!this.beforeUnloadBlocked) return true;
      const event = cancelable();
      this.webContents.emit('will-prevent-unload', event);
      return event.defaultPrevented;
    }
    close() {
      if (this.destroyed) return;
      const event = cancelable();
      this.emit('close', event);
      if (event.defaultPrevented || !this.allowUnload()) return;
      calls.timeline.push(`close-approved:${windows.indexOf(this)}`);
      if (this.delayClose) this.completeClose = () => this.destroy();
      else this.destroy();
    }
    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      calls.timeline.push(`closed:${windows.indexOf(this)}`);
      this.emit('closed');
      if (!nativeQuitting && BrowserWindow.getAllWindows().length === 0) nativeApp.emit('window-all-closed');
    }
    isDestroyed() { return this.destroyed; }
    isMinimized() { return this.minimized; }
    isMaximized() { return this.maximized; }
    maximize() { this.maximized = true; }
    getNormalBounds() { return this.normalBounds; }
    setTitleBarOverlay(value) { this.overlays.push(plain(value)); }
    setIcon(value) { this.icons.push(value); }
    static getAllWindows() { return windows.filter(win => !win.destroyed); }
    static fromWebContents(contents) { return windows.find(win => win.webContents === contents); }
  }
  const model = {
    validateModelConfig: require('../model-settings').validateModelConfig,
    loadModelConfig: async () => { calls.load++; return config; },
    saveModelConfig: async (_file, value) => { calls.save.push(plain(value)); },
    testModelConnection: async value => { calls.test.push(plain(value)); await options.testModel?.(); },
  };
  const fileSystem = {
    readFileSync() { const error = new Error('missing'); error.code = 'ENOENT'; throw error; },
    mkdirSync() {}, renameSync() {},
    writeFileSync(file, value) { calls.writes.push({ file, value }); },
    promises: { rm: async file => { calls.removed.push(file); } },
  };
  const electron = {
    BrowserWindow,
    app: nativeApp,
    session: {
      fromPartition: () => ({ setPermissionRequestHandler() {}, setPermissionCheckHandler() {}, protocol: { handle() {} } }),
      defaultSession: { setPermissionRequestHandler() {}, setPermissionCheckHandler() {} },
    },
    protocol: { registerSchemesAsPrivileged() {} },
    ipcMain: { handle: (name, fn) => handlers.set(name, fn), on: (name, fn) => listeners.set(name, fn) },
    screen: { getAllDisplays: () => options.displays || [{ workArea: { x: 0, y: 24, width: 1920, height: 1056 } }] },
    Menu: { buildFromTemplate: value => value, setApplicationMenu: value => { menu = value; } },
    safeStorage: { isAsyncEncryptionAvailable: async () => true, encryptStringAsync: async () => Buffer.from('encrypted'), decryptStringAsync: async () => ({ result: config.apiKey }) },
    shell: { showItemInFolder: file => { calls.revealed.push(file); }, openPath: async () => '', openExternal: async () => {} },
    dialog: { showErrorBox() {}, showMessageBoxSync(window, settings) {
      calls.dialogs.push({ window, ...plain(settings) });
      return choice;
    } },
  };
  const api = vm.runInNewContext(`${fs.readFileSync(mainFile, 'utf8')}\n({ createMainWindow, createModelWindow, createSetupWindow, buildMenu, rememberDiary, rememberWindow, setState: value => { workspaceState = value; }, getState: () => workspaceState, currentWindow: () => mainWindow, currentURL: () => activeURL });`, {
    __dirname: path.dirname(mainFile), process: { env: {}, platform }, URL, console,
    setTimeout: () => 1, clearTimeout() {},
    require: name => name === 'electron' ? electron : name === 'node:fs' ? fileSystem : name === './model-settings' ? model : name === './capture-bridge'
      ? { startCaptureBridge: async () => ({
        url: 'http://127.0.0.1:45678',
        port: 45678,
        token: 'stub-capture-token',
        stop: async () => { calls.captureStops++; },
      }) }
      : name === './local-service'
      ? { startLocalService: async (opts = {}) => {
        calls.serviceAlive = true;
        calls.captureEnv = opts.captureEnv || null;
        return { stop: async () => {
          calls.stops++; calls.timeline.push('stop');
          await options.stopService?.();
          calls.serviceAlive = false; calls.timeline.push('stop-complete');
        } };
      } }
      : name.startsWith('.') ? require(path.resolve(path.dirname(mainFile), name)) : require(name),
  }, { filename: mainFile });
  const event = win => ({ sender: win.webContents, senderFrame: win.webContents.mainFrame });
  return { ...api, windows, handlers, listeners, calls, event, config, nativeApp,
    choose: value => { choice = value; }, ready: async () => { resolveReady(); await tick(); }, get menu() { return menu; } };
}

test('only bundled workspaces receive native controls and the narrow workspace preload', async () => {
  for (const platform of ['darwin', 'win32', 'linux']) {
    const app = harness(platform);
    await app.createMainWindow('pensieve://app/');
    const local = app.windows[0].options;
    assert.equal(local.titleBarStyle, platform === 'linux' ? undefined : 'hidden');
    if (platform === 'darwin') assert.deepEqual(plain(local.trafficLightPosition), { x: 14, y: 15 });
    if (platform === 'win32') assert.deepEqual(plain(local.titleBarOverlay), { height: 44, color: '#f4f4f3', symbolColor: '#303432' });
    assert.equal(local.webPreferences.contextIsolation, true);
    assert.equal(local.webPreferences.nodeIntegration, false);
    assert.equal(local.webPreferences.sandbox, true);
    assert.equal(path.basename(local.webPreferences.preload), 'workspace-preload.js');
    await app.createMainWindow('https://example.com/pensieve/');
    const remote = app.windows[1].options;
    for (const key of ['titleBarStyle', 'titleBarOverlay', 'trafficLightPosition']) assert.equal(remote[key], undefined);
    assert.equal(remote.webPreferences.preload, undefined);
    assert.notEqual(remote.webPreferences.partition, local.webPreferences.partition);
  }
});

test('window size, maximized state and the last diary are restored without leaving the app', async () => {
  const app = harness('win32', { displays: [{ workArea: { x: -1920, y: 0, width: 1920, height: 1080 } }] });
  app.setState({ bounds: { x: -1800, y: 50, width: 1000, height: 700 }, maximized: true, lastDiary: 'write?date=2024-02-29', theme: 'dark' });
  await app.createMainWindow('pensieve://app/');
  const win = app.windows[0];
  assert.deepEqual(plain(win.normalBounds), { x: -1800, y: 50, width: 1000, height: 700 });
  assert.equal(win.maximized, true);
  assert.equal(win.webContents.getURL(), 'pensieve://app/write?date=2024-02-29');
  assert.equal(win.options.titleBarOverlay.color, '#282b29');
  win.normalBounds = { x: -1700, y: 80, width: 1100, height: 750 };
  win.emit('resize');
  assert.deepEqual(plain(app.getState().bounds), win.normalBounds);
  win.minimized = true;
  win.normalBounds = { x: 0, y: 0, width: 0, height: 0 };
  win.emit('resize');
  assert.equal(app.getState().bounds.width, 1100, 'Minimizing must not erase normal bounds');

  const invalid = harness();
  invalid.setState({ lastDiary: 'https://evil.example/write?date=2026-10-20' });
  await invalid.createMainWindow('pensieve://app/');
  assert.equal(invalid.windows[0].webContents.getURL(), 'pensieve://app/');
});

test('only the local workspace main frame can update Windows theme or receive menu commands', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  const win = app.windows[0];
  const theme = app.listeners.get('pensieve:theme');
  theme(app.event(win), 'dark');
  assert.deepEqual(win.overlays.at(-1), { height: 44, color: '#282b29', symbolColor: '#e4e6e3' });
  theme(app.event(win), 'light');
  assert.equal(app.getState().theme, 'light');
  const before = win.overlays.length;
  theme(app.event(win), 'system');
  theme({ sender: win.webContents, senderFrame: { url: 'pensieve://app/write' } }, 'dark');
  win.webContents.mainFrame.url = 'https://example.com/';
  theme(app.event(win), 'dark');
  win.webContents.mainFrame.url = 'pensieve://app/';
  app.createSetupWindow();
  theme(app.event(app.windows[1]), 'dark');
  assert.equal(win.overlays.length, before);
  app.buildMenu();
  const file = app.menu.find(item => item.label === '文件');
  file.submenu.find(item => item.label === '搜索日记…').click();
  file.submenu.find(item => item.label === '切换专注模式').click();
  assert.deepEqual(win.webContents.sent, [['pensieve:command', 'search'], ['pensieve:command', 'focus']]);
  await app.createMainWindow('https://example.com/');
  const remote = app.windows.at(-1);
  theme(app.event(remote), 'dark');
  file.submenu.find(item => item.label === '搜索日记…').click();
  assert.deepEqual(remote.webContents.sent, []);
  assert.deepEqual(remote.overlays, []);
});

test('first-load theme and diary navigation are remembered before loadURL resolves', async () => {
  const app = harness('win32', { onLoad: win => {
    app.listeners.get('pensieve:theme')(app.event(win), 'dark');
    win.webContents.mainFrame.url = 'pensieve://app/write?date=2026-10-21';
    win.webContents.emit('did-navigate-in-page', {}, win.webContents.getURL(), true);
  } });
  await app.createMainWindow('pensieve://app/');
  assert.equal(app.getState().theme, 'dark');
  assert.equal(app.windows[0].overlays.at(-1).color, '#282b29');
  assert.equal(app.getState().lastDiary, 'write?date=2026-10-21');
  app.windows[0].webContents.emit('did-navigate-in-page', {}, 'pensieve://app/write?date=2026-10-22', false);
  assert.equal(app.getState().lastDiary, 'write?date=2026-10-21', 'Subframes cannot change the restored diary');
  app.windows[0].webContents.emit('did-navigate-in-page', {}, 'pensieve://app/write?board=board-1234567890ab', true);
  assert.equal(app.getState().lastDiary, 'write?board=board-1234567890ab');
});

test('closing the previous workspace cannot overwrite the new window state', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  app.windows[0].normalBounds = { x: 10, y: 24, width: 700, height: 500 };
  const saved = { x: 200, y: 100, width: 1200, height: 800 };
  app.setState({ bounds: saved });
  await app.createMainWindow('https://example.com/');
  assert.deepEqual(plain(app.getState().bounds), saved);
  const current = app.windows.at(-1);
  current.normalBounds = { x: 220, y: 120, width: 1100, height: 700 };
  current.close();
  assert.deepEqual(plain(app.getState().bounds), current.normalBounds);
  assert.ok(app.calls.writes.some(write => write.file.endsWith('desktop-state.json.tmp')));
});

test('model settings IPC trusts only its current main frame and never returns the key', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  const workspace = app.windows[0];
  app.createSetupWindow();
  const setup = app.windows[1];
  app.createModelWindow();
  const model = app.windows[2];
  await app.createMainWindow('https://example.com/');
  const remote = app.windows.at(-1);
  const forgedFrame = { url: model.webContents.getURL() };
  const rejected = [app.event(workspace), app.event(setup), app.event(remote),
    { sender: { mainFrame: forgedFrame }, senderFrame: forgedFrame },
    { sender: model.webContents, senderFrame: { url: model.webContents.getURL() } },
    { sender: model.webContents, senderFrame: null }];
  const initial = { load: app.calls.load, save: app.calls.save.length, test: app.calls.test.length, removed: app.calls.removed.length, relaunch: app.calls.relaunch };
  for (const event of rejected) {
    for (const action of ['get', 'save', 'test', 'clear', 'close']) {
      const channel = action === 'close' ? 'pensieve:close-model-settings' : `pensieve:${action}-model-config`;
      const result = await app.handlers.get(channel)(event, app.config);
      assert.equal(result.ok, false);
      assert.match(result.error, /不受信任/);
    }
    app.handlers.get('pensieve:restart')(event);
  }
  assert.equal(model.isDestroyed(), false);
  assert.deepEqual({ load: app.calls.load, save: app.calls.save.length, test: app.calls.test.length, removed: app.calls.removed.length, relaunch: app.calls.relaunch }, initial);
  const result = await app.handlers.get('pensieve:get-model-config')(app.event(model));
  assert.deepEqual(plain(result), { ok: true, baseUrl: app.config.baseUrl, model: app.config.model, hasKey: true, source: 'saved' });
  assert.equal(JSON.stringify(result).includes(app.config.apiKey), false);
  for (const action of ['save', 'test', 'clear']) assert.equal((await app.handlers.get(`pensieve:${action}-model-config`)(app.event(model), app.config)).ok, true);
  assert.equal(app.calls.save.length, 1);
  assert.equal(app.calls.test.length, 1);
  assert.equal(app.calls.removed.length, 1);
  const quitBeforeRestart = app.calls.quit;
  app.handlers.get('pensieve:restart')(app.event(model));
  assert.equal(app.calls.quit, quitBeforeRestart + 1);
  assert.equal(app.calls.relaunch, 0, 'Restart is scheduled only after windows allow quitting');
  model.webContents.mainFrame.url = 'https://example.com/model-settings.html';
  assert.equal((await app.handlers.get('pensieve:get-model-config')(app.event(model))).ok, false);
  assert.equal((await app.handlers.get('pensieve:close-model-settings')(app.event(model))).ok, false);
  model.destroy();
  assert.equal((await app.handlers.get('pensieve:get-model-config')(app.event(model))).ok, false);

  app.createModelWindow();
  const reopenModel = app.windows.at(-1);
  assert.equal(reopenModel.isDestroyed(), false);
  assert.deepEqual(plain(await app.handlers.get('pensieve:close-model-settings')(app.event(reopenModel))), { ok: true });
  assert.equal(reopenModel.isDestroyed(), true);
});

test('a pending model operation blocks concurrent mutation and restart', async () => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const app = harness('win32', { testModel: () => pending });
  app.createModelWindow();
  const event = app.event(app.windows[0]);
  const first = app.handlers.get('pensieve:test-model-config')(event, app.config);
  const second = await app.handlers.get('pensieve:save-model-config')(event, app.config);
  assert.equal(second.ok, false);
  assert.match(second.error, /正在进行/);
  app.handlers.get('pensieve:restart')(event);
  assert.equal(app.calls.relaunch, 0);
  release();
  assert.equal((await first).ok, true);
  assert.equal((await app.handlers.get('pensieve:save-model-config')(event, app.config)).ok, true);
});

test('workspace preload exposes no model or generic IPC access and filters commands and update states', async () => {
  let bridge;
  const ipc = new EventEmitter();
  const sends = [];
  const invokes = [];
  ipc.send = (...args) => sends.push(args);
  ipc.invoke = async (channel, ...args) => {
    invokes.push([channel, ...args]);
    if (channel === 'pensieve:apply-update') {
      return {
        ok: true,
        mode: 'hot',
        internalPath: '/secret/path',
        state: { phase: 'applied', currentVersion: '0.2.5', shellVersion: '0.2.4', hotUpdated: true, secret: 'stripped' },
      };
    }
    if (channel === 'pensieve:get-icon-preference' || channel === 'pensieve:set-icon-preference') {
      return { preference: 'light', resolved: 'light', secret: 'stripped' };
    }
    if (channel === 'pensieve:reveal-icon-asset') {
      return { ok: true, internalPath: '/secret/icon-light.icns' };
    }
    return {
      phase: 'available',
      currentVersion: '0.2.4',
      shellVersion: '0.2.4',
      hotUpdated: false,
      latestVersion: '0.2.5',
      updateMode: 'hot',
      progressPercent: 140,
      internalPath: '/secret/path',
    };
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../workspace-preload.js'), 'utf8'), {
    require: name => {
      assert.equal(name, 'electron');
      return { contextBridge: { exposeInMainWorld: (name, value) => { assert.equal(name, 'pensieveWorkspace'); bridge = value; } }, ipcRenderer: ipc };
    },
  });
  assert.deepEqual(
    Object.keys(bridge).sort(),
    [
      'applyUpdate',
      'checkForUpdates',
      'getIconPreference',
      'getUpdateState',
      'onCommand',
      'onIconPreference',
      'onUpdateState',
      'openModelSettings',
      'revealIconAsset',
      'setIconPreference',
      'setTheme',
    ],
  );
  bridge.setTheme('dark');
  bridge.openModelSettings('ignored-arg');
  assert.deepEqual(sends, [['pensieve:theme', 'dark'], ['pensieve:open-model-settings']]);

  const st = await bridge.getUpdateState('ignored');
  assert.deepEqual(plain(st), {
    phase: 'available',
    currentVersion: '0.2.4',
    shellVersion: '0.2.4',
    hotUpdated: false,
    latestVersion: '0.2.5',
    updateMode: 'hot',
    progressPercent: 100,
  });
  const applied = plain(await bridge.applyUpdate('ignored'));
  assert.equal(applied.ok, true);
  assert.equal(applied.mode, 'hot');
  assert.equal('internalPath' in applied, false);
  assert.equal('secret' in applied.state, false);
  assert.deepEqual(invokes, [['pensieve:get-update-state'], ['pensieve:apply-update']]);

  assert.deepEqual(plain(await bridge.getIconPreference()), { preference: 'light', resolved: 'light' });
  assert.equal(await bridge.setIconPreference('invalid-value'), null);
  assert.deepEqual(plain(await bridge.setIconPreference('light')), { preference: 'light', resolved: 'light' });
  assert.equal((await bridge.revealIconAsset('../etc/passwd')).ok, false);
  const revealedIcon = plain(await bridge.revealIconAsset('light'));
  assert.equal(revealedIcon.ok, true);
  assert.equal('internalPath' in revealedIcon, false);
  const iconEvents = [];
  const offIcon = bridge.onIconPreference(val => iconEvents.push(val));
  ipc.emit('pensieve:icon-preference', { sender: 'hidden' }, { preference: 'auto', resolved: 'dark', extra: true });
  ipc.emit('pensieve:icon-preference', { sender: 'hidden' }, { preference: 'bad', resolved: 'dark' });
  assert.deepEqual(plain(iconEvents), [{ preference: 'auto', resolved: 'dark' }]);
  offIcon();
  assert.equal(ipc.listenerCount('pensieve:icon-preference'), 0);

  const updateEvents = [];
  const offUpdate = bridge.onUpdateState(val => updateEvents.push(val));
  ipc.emit('pensieve:update-state', { sender: 'hidden' }, { phase: 'unknown-phase', currentVersion: '0.2.4', shellVersion: '0.2.4', hotUpdated: false, extra: 123 });
  ipc.emit('pensieve:update-state', { sender: 'hidden' }, null);
  assert.deepEqual(plain(updateEvents), [{ phase: 'idle', currentVersion: '0.2.4', shellVersion: '0.2.4', hotUpdated: false }]);
  offUpdate();
  assert.equal(ipc.listenerCount('pensieve:update-state'), 0);

  const commands = [];
  const unsubscribe = bridge.onCommand(command => commands.push(command));
  const allowed = ['search', 'focus', 'navigate:write', 'navigate:answer', 'navigate:more', 'navigate:inbox'];
  for (const command of [...allowed, 'navigate:/inbox', 'navigate:https://evil.example/', 'get-model-config', { apiKey: 'ignored' }, null]) ipc.emit('pensieve:command', { sender: 'hidden' }, command);
  assert.deepEqual(commands, allowed);
  unsubscribe();
  ipc.emit('pensieve:command', {}, 'search');
  assert.equal(ipc.listenerCount('pensieve:command'), 0);
  assert.deepEqual(commands, allowed);
});

test('hot-update IPC handlers trust only the local workspace main frame', async () => {
  const app = harness('darwin');
  await app.createMainWindow('pensieve://app/');
  const local = app.currentWindow();
  const state = await app.handlers.get('pensieve:get-update-state')(app.event(local));
  assert.equal(state.phase, 'idle');
  assert.equal(state.hotUpdated, false);

  // Subframe in local window and remote workspace window must be rejected.
  assert.equal(await app.handlers.get('pensieve:get-update-state')({ sender: local.webContents, senderFrame: { url: 'pensieve://app/' } }), null);
  await app.createMainWindow('https://example.com/pensieve/');
  const remote = app.currentWindow();
  assert.equal(await app.handlers.get('pensieve:get-update-state')(app.event(remote)), null);
  assert.equal(await app.handlers.get('pensieve:check-updates')(app.event(remote)), null);
  const denied = await app.handlers.get('pensieve:apply-update')(app.event(remote));
  assert.equal(denied.ok, false);
  assert.match(denied.error, /不受信任/);
});

test('pensieve:open-model-settings opens model window only for trusted local main frame', async () => {
  const app = harness('darwin');
  await app.createMainWindow('pensieve://app/');
  const local = app.currentWindow();
  await app.createMainWindow('https://example.com/pensieve/');
  const remote = app.currentWindow();
  const openModel = app.listeners.get('pensieve:open-model-settings');
  assert.equal(typeof openModel, 'function');

  // Remote window and untrusted subframe must be rejected.
  openModel(app.event(remote));
  openModel({ sender: local.webContents, senderFrame: { url: 'pensieve://app/' } });
  assert.equal(app.windows.filter(win => win.options.title === 'Pensieve · 模型设置').length, 0);

  // Trusted local main frame opens the dedicated model settings window.
  await app.createMainWindow('pensieve://app/');
  const activeLocal = app.currentWindow();
  openModel(app.event(activeLocal));
  const modelWin = app.windows.find(win => win.options.title === 'Pensieve · 模型设置');
  assert.ok(modelWin);
  assert.equal(modelWin.options.frame, false);
  assert.equal(modelWin.options.roundedCorners, false);
  assert.equal(modelWin.options.hasShadow, true);
  assert.equal(modelWin.options.modal, undefined);
  assert.equal(modelWin.options.vibrancy, undefined);
  assert.equal(modelWin.options.titleBarStyle, undefined);
  assert.equal(modelWin.options.webPreferences.contextIsolation, true);
  assert.equal(modelWin.options.webPreferences.nodeIntegration, false);
  assert.equal(modelWin.options.webPreferences.sandbox, true);
});

test('native local navigation preserves the renderer while remote navigation keeps using its server', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  const local = app.currentWindow();
  app.buildMenu();
  const file = app.menu.find(item => item.label === '文件');
  for (const label of ['思考图谱', '核对', '备份与数据管理', '资料收件箱与导入']) file.submenu.find(item => item.label === label).click();
  assert.deepEqual(local.webContents.sent, ['write', 'answer', 'more', 'inbox'].map(route => ['pensieve:command', `navigate:${route}`]));
  assert.equal(local.webContents.getURL(), 'pensieve://app/', 'Menu commands must not reload the local page');
  await app.createMainWindow('https://example.com/pensieve/');
  const remote = app.currentWindow();
  file.submenu.find(item => item.label === '资料收件箱与导入').click();
  assert.equal(remote.webContents.getURL(), 'https://example.com/pensieve/inbox');
  assert.deepEqual(remote.webContents.sent, []);
});

test('blocked refresh and close default to staying and require an explicit leave decision', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  const window = app.currentWindow();
  window.beforeUnloadBlocked = true;
  window.webContents.reload();
  window.close();
  assert.equal(app.calls.reloads, 0);
  assert.equal(window.isDestroyed(), false);
  assert.equal(app.calls.stops, 0);
  for (const prompt of app.calls.dialogs) {
    assert.equal(prompt.window, window);
    assert.equal(prompt.defaultId, 0);
    assert.equal(prompt.cancelId, 0);
    assert.deepEqual(prompt.buttons, ['继续留在应用', '放弃未确认内容并离开']);
  }
  app.choose(1);
  window.webContents.reload();
  assert.equal(app.calls.reloads, 1);
  window.close();
  assert.equal(window.isDestroyed(), true);
});

test('cancelled workspace replacement preserves the active window and configuration until close completes', async () => {
  const app = harness();
  await app.createMainWindow('pensieve://app/');
  const previous = app.currentWindow();
  previous.beforeUnloadBlocked = true;
  let commits = 0;
  await assert.rejects(app.createMainWindow('https://example.com/', () => { commits++; }), /已取消切换/);
  assert.equal(commits, 0);
  assert.equal(previous.isDestroyed(), false);
  assert.equal(app.windows[1].isDestroyed(), true);
  assert.equal(app.currentWindow(), previous);
  assert.equal(app.currentURL(), 'pensieve://app/');
  assert.equal(previous.webContents.listenerCount('will-prevent-unload'), 1, 'Cancelled switch must remove its temporary listener');
  app.choose(1);
  previous.delayClose = true;
  const switching = app.createMainWindow('https://example.com/', () => { commits++; });
  await tick();
  assert.equal(commits, 0, 'Approving unload is not the same as the old window having closed');
  assert.equal(app.currentWindow(), previous);
  previous.completeClose();
  await switching;
  assert.equal(commits, 1);
  assert.equal(app.currentWindow(), app.windows[2]);
  assert.equal(app.currentURL(), 'https://example.com/');
  assert.equal(app.calls.stops, 0);
});

test('cancelled quit keeps the service alive; confirmed quit closes windows before stopping it', async () => {
  let releaseStop;
  const stopping = new Promise(resolve => { releaseStop = resolve; });
  const app = harness('win32', { lifecycle: true, stopService: () => stopping });
  await app.ready();
  const window = app.currentWindow();
  assert.ok(window && app.calls.serviceAlive);
  window.beforeUnloadBlocked = true;
  app.nativeApp.quit();
  assert.equal(window.isDestroyed(), false);
  assert.equal(app.calls.stops, 0);
  assert.equal(app.calls.serviceAlive, true);
  assert.equal(app.calls.exited, 0);
  assert.equal(app.calls.timeline.includes('will-quit'), false);

  app.choose(1);
  app.nativeApp.quit();
  assert.equal(window.isDestroyed(), true);
  assert.equal(app.calls.stops, 1);
  assert.ok(app.calls.timeline.indexOf('closed:0') < app.calls.timeline.indexOf('stop'));
  assert.equal(app.calls.exited, 0);
  app.nativeApp.emit('activate');
  app.nativeApp.quit(); // Another quit during asynchronous cleanup cannot skip it.
  assert.equal(app.windows.length, 1);
  assert.equal(app.calls.stops, 1);
  assert.equal(app.calls.exited, 0);
  releaseStop();
  await tick();
  assert.equal(app.calls.serviceAlive, false);
  assert.equal(app.calls.exited, 1);
  assert.ok(app.calls.timeline.indexOf('stop-complete') < app.calls.timeline.indexOf('quit'));
});

test('closing the last Windows workspace stops the backend only after leave is approved', async () => {
  const app = harness('win32', { lifecycle: true });
  await app.ready();
  const window = app.currentWindow();
  window.beforeUnloadBlocked = true;
  window.close();
  assert.equal(app.calls.stops, 0);
  assert.equal(app.calls.exited, 0);
  app.choose(1);
  window.close();
  await tick();
  assert.equal(app.calls.stops, 1);
  assert.equal(app.calls.exited, 1);
  assert.ok(app.calls.timeline.indexOf('closed:0') < app.calls.timeline.indexOf('stop'));
});

test('cancelling a model-settings restart does not schedule a later relaunch', async () => {
  const app = harness('win32', { lifecycle: true });
  await app.ready();
  const workspace = app.currentWindow();
  workspace.beforeUnloadBlocked = true;
  app.createModelWindow();
  app.handlers.get('pensieve:restart')(app.event(app.windows[1]));
  assert.equal(workspace.isDestroyed(), false);
  assert.equal(app.calls.relaunch, 0);
  assert.equal(app.calls.stops, 0);
  app.choose(1);
  app.nativeApp.quit();
  await tick();
  assert.equal(app.calls.exited, 1);
  assert.equal(app.calls.relaunch, 0);

  const accepted = harness('win32', { lifecycle: true, choice: 1 });
  await accepted.ready();
  accepted.currentWindow().beforeUnloadBlocked = true;
  accepted.createModelWindow();
  accepted.handlers.get('pensieve:restart')(accepted.event(accepted.windows[1]));
  await tick();
  assert.equal(accepted.calls.stops, 1);
  assert.equal(accepted.calls.relaunch, 1);
  assert.equal(accepted.calls.exited, 1);
});

test('desktop windows attach platform icons and macOS dev mode sets Dock icon safely', async () => {
  const winApp = harness('win32');
  await winApp.createMainWindow('pensieve://app/');
  winApp.createSetupWindow();
  winApp.createModelWindow();
  for (const win of winApp.windows) {
    assert.equal(path.basename(win.options.icon), 'icon.ico');
  }

  const linuxApp = harness('linux');
  await linuxApp.createMainWindow('pensieve://app/');
  assert.equal(path.basename(linuxApp.windows[0].options.icon), 'icon.png');

  const macApp = harness('darwin', { lifecycle: true });
  let dockIcon = null;
  macApp.nativeApp.dock = { setIcon(file) { dockIcon = file; } };
  await macApp.ready();
  assert.equal(macApp.windows[0].options.icon, undefined);
  assert.equal(path.basename(dockIcon), 'icon.png');
});

test('desktop icon preference switches Dock/window icons, follows theme in auto mode, and rejects untrusted frames', async () => {
  // 1) macOS: IPC switch, auto theme tracking, menu broadcast, static .icns reveal, untrusted rejection
  const mac = harness('darwin', { lifecycle: true });
  const dockIcons = [];
  mac.nativeApp.dock = { setIcon(file) { dockIcons.push(path.basename(file)); } };
  await mac.ready();
  const macWin = mac.currentWindow();
  assert.deepEqual(dockIcons, ['icon.png']);

  const setPref = mac.handlers.get('pensieve:set-icon-preference');
  const getPref = mac.handlers.get('pensieve:get-icon-preference');
  const reveal = mac.handlers.get('pensieve:reveal-icon-asset');
  const onTheme = mac.listeners.get('pensieve:theme');

  assert.deepEqual(plain(await getPref(mac.event(macWin))), { preference: 'dark', resolved: 'dark' });
  assert.deepEqual(plain(await setPref(mac.event(macWin), 'light')), { preference: 'light', resolved: 'light' });
  assert.equal(mac.getState().iconPreference, 'light');
  assert.equal(dockIcons.at(-1), 'icon-light.png');

  // Auto mode tracks UI theme changes
  assert.deepEqual(plain(await setPref(mac.event(macWin), 'auto')), { preference: 'auto', resolved: 'light' });
  onTheme(mac.event(macWin), 'dark');
  assert.equal(dockIcons.at(-1), 'icon.png');
  onTheme(mac.event(macWin), 'light');
  assert.equal(dockIcons.at(-1), 'icon-light.png');

  // Native menu radio switches icon and notifies renderer
  const fileMenu = mac.menu.find(item => item.label === '文件');
  const iconMenu = fileMenu.submenu.find(item => item.label === '应用图标');
  iconMenu.submenu.find(item => item.label === '深色 · 曜石青玉').click();
  assert.equal(dockIcons.at(-1), 'icon.png');
  assert.deepEqual(plain(macWin.webContents.sent.at(-1)), ['pensieve:icon-preference', { preference: 'dark', resolved: 'dark' }]);

  // Reveal static .icns asset
  const revealed = await reveal(mac.event(macWin), 'light');
  assert.equal(revealed.ok, true);
  assert.equal(path.basename(mac.calls.revealed.at(-1)), 'icon-light.icns');

  // Untrusted subframe / remote window must be rejected
  assert.equal(await setPref({ sender: macWin.webContents, senderFrame: { url: 'pensieve://app/' } }, 'light'), null);
  await mac.createMainWindow('https://example.com/pensieve/');
  const remoteWin = mac.currentWindow();
  assert.equal(await getPref(mac.event(remoteWin)), null);
  assert.equal(await setPref(mac.event(remoteWin), 'light'), null);
  assert.equal((await reveal(mac.event(remoteWin), 'light')).ok, false);

  // 2) Windows: open windows receive setIcon() immediately and newly opened windows inherit active .ico
  const winApp = harness('win32');
  await winApp.createMainWindow('pensieve://app/');
  const mainWin = winApp.currentWindow();
  assert.equal(path.basename(mainWin.options.icon), 'icon.ico');
  const res = await winApp.handlers.get('pensieve:set-icon-preference')(winApp.event(mainWin), 'light');
  assert.deepEqual(plain(res), { preference: 'light', resolved: 'light' });
  assert.equal(path.basename(mainWin.icons.at(-1)), 'icon-light.ico');
  winApp.createModelWindow();
  assert.equal(path.basename(winApp.windows.at(-1).options.icon), 'icon-light.ico');
  const winReveal = await winApp.handlers.get('pensieve:reveal-icon-asset')(winApp.event(mainWin), 'light');
  assert.equal(winReveal.ok, true);
  assert.equal(path.basename(winApp.calls.revealed.at(-1)), 'icon-light.ico');
});
