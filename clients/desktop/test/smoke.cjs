'use strict';

// node clients/desktop/test/smoke.cjs; PENSIEVE_DESKTOP_EXECUTABLE also accepts a packaged app binary.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { _electron } = require('../../../frontend/node_modules/playwright');

const desktop = path.resolve(__dirname, '..');
const packaged = process.env.PENSIEVE_DESKTOP_EXECUTABLE;
const executablePath = packaged || require('../node_modules/electron');
const date = '2026-10-21';
const body = '断网时在本机写下：今天选择散步，明天继续记录。';
const route = `pensieve://app/write?date=${date}`;
const storageKey = `pensieve-writing-v2:${date}`;

async function main() {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'pensieve-desktop-smoke-'));
  const userData = path.join(temp, 'user-data');
  await fs.mkdir(userData);
  // Only platform variables reach the child; real model credentials and remote configuration never do.
  const env = Object.fromEntries(['PATH', 'HOME', 'USER', 'TMPDIR', 'TMP', 'TEMP', 'SystemRoot', 'WINDIR',
    'COMSPEC', 'APPDATA', 'LOCALAPPDATA', 'DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'LANG', 'LC_ALL',
    'PENSIEVE_PYTHON', 'PENSIEVE_DESKTOP_BACKEND', 'PENSIEVE_RUST_SERVER_BIN']
    .filter(key => process.env[key]).map(key => [key, process.env[key]]));
  env.PENSIEVE_USER_DATA = userData;
  env.PENSIEVE_DISABLE_UPDATE_CHECK = '1';
  let app;
  let fixture;
  let modelFixture;
  let stderr = '';

  async function launch(expectedRoute) {
    app = await _electron.launch({ executablePath, args: packaged ? [] : [desktop], cwd: desktop,
      env, timeout: 45000, acceptDownloads: true, chromiumSandbox: true });
    app.process().stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-6000); });
    await app.context().addInitScript(() => {
      Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => false });
      window.dispatchEvent(new Event('offline'));
    });
    const page = await app.firstWindow();
    page.setDefaultTimeout(15000);
    await page.waitForURL(expectedRoute || /^pensieve:\/\/app\/write(?:\?.*)?$/);
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    await page.goto(route);
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    return page;
  }

  async function close() {
    if (!app) return;
    const closing = app;
    app = undefined;
    // A failed check can leave synthetic import drafts open; cleanup must not wait on a native prompt.
    for (const page of closing.windows()) page.on('dialog', dialog => { void dialog.dismiss().catch(() => {}); });
    const timer = setTimeout(() => closing.process().kill('SIGKILL'), 20000);
    try {
      await closing.evaluate(({ dialog }) => { dialog.showMessageBoxSync = () => 1; });
      await closing.close();
    } finally { clearTimeout(timer); }
  }

  async function assertSaved(page) {
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    assert.equal(await page.getByRole('textbox', { name: '日记正文' }).inputValue(), body);
    const saved = await page.evaluate(async ({ date, storageKey }) => {
      const response = await fetch('/api/diaries/ensure', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ diary_date: date }),
      });
      return { status: response.status, diary: await response.json(), origin: location.origin,
        local: JSON.parse(localStorage.getItem(storageKey)), marker: localStorage.getItem('pensieve-smoke-marker') };
    }, { date, storageKey });
    assert.equal(saved.status, 201);
    assert.equal(saved.diary.draft.body, body);
    assert.equal(saved.local.body, body);
    assert.equal(saved.local.baseBody, body);
    assert.equal(saved.origin, 'pensieve://app');
    assert.equal(saved.marker, 'stable workspace');
  }

  async function chooseData(mode, url) {
    const openingSetup = app.waitForEvent('window');
    await app.evaluate(({ Menu }) => {
      Menu.getApplicationMenu().items.find(item => item.label === '文件').submenu.items
        .find(item => item.label === '选择本机或服务器…').click();
    });
    const setup = await openingSetup;
    const openingMain = app.waitForEvent('window');
    if (mode === 'remote') await setup.getByRole('textbox', { name: '服务器地址' }).fill(url);
    await setup.getByRole('button', { name: mode === 'local' ? '打开本机数据' : '连接服务器' }).click();
    const page = await openingMain;
    page.setDefaultTimeout(15000);
    // Wait for React's initial redirect before the caller opens a dated entry.
    await page.waitForURL(mode === 'local' ? /^pensieve:\/\/app\/write(?:\?.*)?$/ : url);
    await page.waitForLoadState('load');
    if (mode === 'local') await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    return page;
  }

  async function menuCommand(label) {
    await app.evaluate(({ Menu }, label) => {
      Menu.getApplicationMenu().items.find(item => item.label === '文件').submenu.items
        .find(item => item.label === label).click();
    }, label);
  }

  async function modelSettings() {
    const opening = app.waitForEvent('window');
    await menuCommand('模型设置…');
    const settings = await opening;
    await settings.getByRole('button', { name: '测试连接' }).waitFor();
    await settings.waitForFunction(() => !document.getElementById('test').disabled);
    return settings;
  }

  async function assertNativeControls(page, local) {
    if (process.platform === 'darwin') {
      const position = await app.evaluate(({ BrowserWindow }, local) => {
        const win = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith(local ? 'pensieve:' : 'http:'));
        return win.getWindowButtonPosition();
      }, local);
      assert.deepEqual(position, local ? { x: 14, y: 15 } : null);
    }
    if (process.platform === 'win32') {
      assert.equal(await page.evaluate(() => navigator.windowControlsOverlay.visible), local);
    }
  }

  async function assertAurora(page) {
    const cdp = await page.context().newCDPSession(page);
    const media = (motion = 'no-preference', transparency = 'no-preference', colors = 'none', contrast = 'no-preference') =>
      cdp.send('Emulation.setEmulatedMedia', { features: [
        { name: 'prefers-reduced-motion', value: motion },
        { name: 'prefers-reduced-transparency', value: transparency },
        { name: 'forced-colors', value: colors },
        { name: 'prefers-contrast', value: contrast },
      ] });
    try {
      // Playwright otherwise masks real native blur events by forcing renderer focus.
      await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: false });
      await media();
      await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:')).focus());
      await page.waitForFunction(() => document.querySelector('.desktop-workspace').dataset.active === 'true');
      const normal = await page.evaluate(() => {
        const scene = document.querySelector('.desktop-workspace > .aurora-scene');
        return {
          hidden: scene.getAttribute('aria-hidden'),
          pointerEvents: [scene, ...scene.querySelectorAll('*')].map(element => getComputedStyle(element).pointerEvents),
          groups: [...scene.querySelectorAll('.aurora-ribbon-flow')].map(element => getComputedStyle(element).animationName),
          layers: [...scene.querySelectorAll('.aurora-ribbons, .aurora-dots')].map(element => {
            const style = getComputedStyle(element);
            return { name: style.animationName, duration: parseFloat(style.animationDuration), state: style.animationPlayState,
              frames: element.getAnimations().flatMap(animation => animation.effect.getKeyframes()) };
          }),
          drag: getComputedStyle(document.querySelector('.desktop-titlebar')).getPropertyValue('-webkit-app-region'),
          controls: [...document.querySelectorAll('.desktop-titlebar button')].map(element => getComputedStyle(element).getPropertyValue('-webkit-app-region')),
        };
      });
      assert.equal(normal.hidden, 'true');
      assert.ok(normal.pointerEvents.every(value => value === 'none'), 'Decoration must not intercept clicks');
      assert.ok(normal.groups.length > 0 && normal.groups.every(value => value === 'none'), 'SVG ribbon groups must stay static');
      assert.equal(normal.layers.length, 2);
      for (const layer of normal.layers) {
        assert.notEqual(layer.name, 'none');
        assert.ok(layer.duration >= 16, 'Ambient motion must remain slow');
        assert.equal(layer.state, 'running');
        assert.ok(layer.frames.some(frame => frame.transform && frame.transform !== 'none'));
        assert.ok(layer.frames.every(frame => Object.keys(frame).every(key => ['offset', 'computedOffset', 'easing', 'composite', 'transform'].includes(key))), 'Ambient animations must only transform layers');
      }
      assert.equal(normal.drag, 'drag');
      assert.ok(normal.controls.length > 0 && normal.controls.every(value => value === 'no-drag'));

      await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:')).blur());
      await page.waitForFunction(() => document.querySelector('.desktop-workspace').dataset.active === 'false');
      assert.deepEqual(await page.locator('.desktop-workspace :is(.aurora-ribbons, .aurora-dots)').evaluateAll(elements => elements.map(element => getComputedStyle(element).animationPlayState)), ['paused', 'paused']);
      await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:')).focus());
      await page.waitForFunction(() => document.querySelector('.desktop-workspace').dataset.active === 'true');
      assert.deepEqual(await page.locator('.desktop-workspace :is(.aurora-ribbons, .aurora-dots)').evaluateAll(elements => elements.map(element => getComputedStyle(element).animationPlayState)), ['running', 'running']);

      await app.evaluate(({ BrowserWindow }) => {
        const win = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:'));
        return new Promise(resolve => { win.once('minimize', () => resolve(win.isMinimized())); win.minimize(); });
      }).then(minimized => assert.equal(minimized, true));
      await page.waitForFunction(() => document.querySelector('.desktop-workspace').dataset.active === 'false');
      assert.deepEqual(await page.locator('.desktop-workspace :is(.aurora-ribbons, .aurora-dots)').evaluateAll(elements => elements.map(element => getComputedStyle(element).animationPlayState)), ['paused', 'paused']);
      await app.evaluate(({ BrowserWindow }) => {
        const win = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:'));
        win.restore(); win.focus();
      });
      await page.waitForFunction(() => !document.hidden && document.querySelector('.desktop-workspace').dataset.active === 'true');

      await media('reduce');
      assert.deepEqual(await page.locator('.desktop-workspace :is(.aurora-ribbons, .aurora-dots)').evaluateAll(elements => elements.map(element => getComputedStyle(element).animationName)), ['none', 'none']);
      await media('no-preference', 'reduce');
      assert.equal(await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).display), 'none');
      const opaque = await page.locator('.desktop-titlebar, .desktop-sidebar, .desktop-main, .floating-pod-surface').evaluateAll(elements => {
        const context = document.createElement('canvas').getContext('2d');
        return elements.map(element => {
          const style = getComputedStyle(element);
          context.clearRect(0, 0, 1, 1);
          context.fillStyle = style.backgroundColor;
          context.fillRect(0, 0, 1, 1);
          return { filter: style.backdropFilter, alpha: context.getImageData(0, 0, 1, 1).data[3] };
        });
      });
      assert.equal(opaque.length, 4);
      for (const surface of opaque) assert.deepEqual(surface, { filter: 'none', alpha: 255 });
      await media('no-preference', 'no-preference', 'none', 'more');
      assert.equal(await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).display), 'none');
      await media('no-preference', 'no-preference', 'active');
      assert.equal(await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).display), 'none');
    } finally {
      await cdp.send('Emulation.setEmulatedMedia', { features: [] });
      await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
      await cdp.detach();
    }
    console.log('PASS ambient layers, native focus pause, glass fallbacks and titlebar drag regions');
  }

  try {
    let page = await launch();
    await assertNativeControls(page, true);
    assert.deepEqual(await page.evaluate(async () => ({
      online: navigator.onLine, secure: isSecureContext, node: typeof window.require,
      bridge: typeof window.pensieveDesktop, authenticated: (await fetch('/api/me')).status,
    })), { online: false, secure: true, node: 'undefined', bridge: 'undefined', authenticated: 200 });
    assert.deepEqual(
      await page.evaluate(() => Object.keys(window.pensieveWorkspace).sort()),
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
    const initialIconPref = await page.evaluate(() => window.pensieveWorkspace.getIconPreference());
    assert.deepEqual(initialIconPref, { preference: 'dark', resolved: 'dark' });
    const initialUpdateState = await page.evaluate(() => window.pensieveWorkspace.getUpdateState());
    assert.equal(initialUpdateState.phase, 'idle');
    assert.equal(initialUpdateState.hotUpdated, false);
    await page.getByRole('button', { name: /检查更新/ }).waitFor();
    assert.deepEqual(await page.evaluate(() => fetch('/api/diaries').then(response => response.json())), { diaries: [] });
    await page.evaluate(() => localStorage.setItem('pensieve-smoke-marker', 'stable workspace'));
    await page.getByRole('textbox', { name: '日记正文' }).fill(body);
    await assertSaved(page);
    await menuCommand('搜索日记…');
    await page.getByRole('combobox', { name: '按日期或摘要搜索' }).fill('今天选择散步');
    await page.getByRole('option').filter({ hasText: date }).waitFor();
    await page.keyboard.press('Enter');
    await page.getByRole('dialog', { name: '快速打开日记' }).waitFor({ state: 'hidden' });
    await menuCommand('切换专注模式');
    await page.getByRole('button', { name: '退出专注模式' }).waitFor();
    await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Shift+f' : 'Control+Shift+f');
    await page.getByRole('button', { name: '进入专注模式' }).waitFor();
    console.log('PASS narrow bridge, empty first launch, native search, saved summary and focus shortcut');
    await page.reload();
    await assertSaved(page);
    assert.ok((await fs.stat(path.join(userData, 'local', 'pensieve.db'))).size > 0);
    console.log('PASS offline save, authenticated API, sandbox, reload and localStorage');
    await assertAurora(page);

    const editor = page.getByRole('textbox', { name: '日记正文' });
    await page.getByRole('region', { name: '最近记录' }).getByRole('link', { name: date, exact: true }).waitFor();
    await page.evaluate(() => { globalThis.pensieveSmokeEditor = document.querySelector('#diary-body'); });
    const pendingBody = `${body}\n尚未等待自动保存就切换布局。`;
    const focusedMedia = await page.context().newCDPSession(page);
    const normalMedia = [
      { name: 'prefers-reduced-motion', value: 'no-preference' },
      { name: 'prefers-reduced-transparency', value: 'no-preference' },
      { name: 'prefers-contrast', value: 'no-preference' },
      { name: 'forced-colors', value: 'none' },
    ];
    try {
      // The host may prefer opaque surfaces; verify normal and accessible modes separately.
      await focusedMedia.send('Emulation.setEmulatedMedia', { features: normalMedia });
      const normalBackground = await page.locator('.desktop-main').evaluate(element => getComputedStyle(element).backgroundImage);
      const normalSceneOpacity = await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).opacity);
      assert.notEqual(normalBackground, 'none', 'Normal media must display the ambient reading layer');
      await editor.fill(pendingBody);
      await page.getByRole('button', { name: '进入专注模式' }).click();
      await page.waitForFunction(() => document.querySelector('.desktop-workspace').dataset.focused === 'true');
      assert.equal(await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).opacity), normalSceneOpacity, 'Focus mode must preserve the ambient scene');
      assert.notEqual(await page.locator('.desktop-main').evaluate(element => getComputedStyle(element).backgroundImage), normalBackground, 'Focus mode must expose the scene around the centered document');
      assert.deepEqual(await page.locator('.desktop-workspace :is(.aurora-ribbons, .aurora-dots)').evaluateAll(elements => elements.map(element => getComputedStyle(element).animationPlayState)), ['paused', 'paused']);
      for (const [name, value] of [['prefers-reduced-transparency', 'reduce'], ['prefers-contrast', 'more'], ['forced-colors', 'active']]) {
        await focusedMedia.send('Emulation.setEmulatedMedia', { features: normalMedia.map(feature => feature.name === name ? { name, value } : feature) });
        assert.equal(await page.locator('.desktop-workspace > .aurora-scene').evaluate(element => getComputedStyle(element).display), 'none');
        assert.equal(await page.locator('.desktop-main').evaluate(element => getComputedStyle(element).backgroundImage), 'none', 'Accessibility settings must override the focus reading gradient');
      }
      await focusedMedia.send('Emulation.setEmulatedMedia', { features: normalMedia });
      assert.equal(await page.getByRole('complementary', { name: '工作区侧栏' }).count(), 0);
      assert.equal(await page.getByRole('complementary', { name: '写作辅助' }).count(), 0);
      assert.equal(await page.evaluate(() => globalThis.pensieveSmokeEditor === document.querySelector('#diary-body')), true);
      await editor.focus();
      await page.keyboard.press('Tab');
      assert.equal(await editor.inputValue(), pendingBody, 'Hidden assistance must not consume Tab');
      assert.equal(await editor.getAttribute('aria-describedby'), null);
      await page.getByRole('button', { name: '退出专注模式' }).click();
      assert.equal(await page.locator('.desktop-main').evaluate(element => getComputedStyle(element).backgroundImage), normalBackground);
    } finally {
      await focusedMedia.send('Emulation.setEmulatedMedia', { features: [] });
      await focusedMedia.detach();
    }
    await page.getByRole('complementary', { name: '工作区侧栏' }).waitFor();
    assert.equal(await page.evaluate(() => globalThis.pensieveSmokeEditor === document.querySelector('#diary-body')), true);
    // Verify the unified sidebar toggle button stays anchored in the titlebar across collapse and expand.
    await page.locator('.desktop-titlebar').getByRole('button', { name: '收起侧栏' }).click();
    await page.locator('.desktop-titlebar').getByRole('button', { name: '展开侧栏' }).click();
    await editor.fill(`${pendingBody}\n立即离开日期。`);
    assert.equal(await page.getByRole('navigation', { name: '主导航' }).getByRole('link', { name: '核对', exact: true }).count(), 0);
    await page.getByRole('link', { name: '资料库', exact: true }).click();
    await page.getByRole('region', { name: '最近记录' }).getByRole('link', { name: date, exact: true }).click();
    await page.waitForURL(route);
    await page.waitForFunction(value => document.querySelector('#diary-body')?.value === value, `${pendingBody}\n立即离开日期。`);
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    assert.equal(await editor.inputValue(), `${pendingBody}\n立即离开日期。`, 'Navigation must restore the pending local draft');
    await editor.fill(body);
    await assertSaved(page);
    console.log('PASS recent diary navigation, sidebar, focus mode, hidden Tab and pending draft preservation');

    // Verify single unified '最近记录' list, '+' creates mind-map board, and clicking '思考图谱' returns to last edited mind-map without creating a new one.
    const recentRegion = page.getByRole('region', { name: '最近记录' });
    assert.equal(await page.getByRole('region', { name: '最近日记' }).count(), 0);
    assert.equal(await page.getByRole('region', { name: '思考画板' }).count(), 0);
    await page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '新建思考画板', exact: true }).click();
    await page.waitForURL(/^pensieve:\/\/app\/write\?board=board-/);
    const createdBoardUrl = page.url();
    const boardTitleInput = page.getByRole('textbox', { name: '思考画板标题' });
    await boardTitleInput.waitFor();
    await boardTitleInput.fill('系统架构思考画板');
    await boardTitleInput.press('Enter');
    await page.getByRole('textbox', { name: '思考画板正文' }).fill('测试独立思考画板持久化。');
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    const boardLink = recentRegion.getByRole('link', { name: /系统架构思考画板/ });
    await boardLink.waitFor();
    // Navigate away to another tab and click 思考图谱: must restore last edited board without creating a second board.
    await page.getByRole('link', { name: '资料库', exact: true }).click();
    await page.waitForURL('pensieve://app/inbox');
    await page.getByRole('link', { name: '思考图谱', exact: true }).click();
    await page.waitForURL(createdBoardUrl);
    await page.waitForFunction(() => document.querySelector('#diary-body')?.value === '测试独立思考画板持久化。');
    const boardsAfterReturn = await page.evaluate(() => fetch('/api/thinking/boards').then(r => r.json()));
    assert.equal(boardsAfterReturn.boards.length, 1, 'Clicking 思考图谱 must not create a new board');
    // Viewing an older diary without editing must keep the last edited board as the 思考图谱 target.
    await recentRegion.getByRole('link', { name: date, exact: true }).click();
    await page.waitForURL(route);
    await page.waitForFunction(value => document.querySelector('#diary-body')?.value === value, body);
    await page.getByRole('link', { name: '思考图谱', exact: true }).click();
    await page.waitForURL(createdBoardUrl);
    await page.waitForFunction(() => document.querySelector('#diary-body')?.value === '测试独立思考画板持久化。');
    await page.getByRole('button', { name: '删除思考画板 系统架构思考画板' }).click({ force: true });
    await page.getByRole('button', { name: '确认删除思考画板 系统架构思考画板' }).click();
    await page.waitForURL(route);
    await page.waitForFunction(value => document.querySelector('#diary-body')?.value === value, body);
    console.log('PASS unified recent records, return to last edited mind-map, and independent board lifecycle');

    console.log('Checking event stream');
    const stream = await page.evaluate(async () => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      try {
        const response = await fetch('/api/events', { signal: controller.signal });
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let text = '';
        while (!text.includes('connected')) {
          const { done, value } = await reader.read();
          if (value) text += decoder.decode(value, { stream: true });
          if (done) break;
        }
        return { status: response.status, type: response.headers.get('content-type'), text };
      } finally { clearTimeout(timer); controller.abort(); }
    });
    assert.equal(stream.status, 200);
    assert.match(stream.type, /text\/event-stream/);
    assert.match(stream.text, /connected/);
    console.log('PASS event stream');

    await menuCommand('资料收件箱与导入');
    await page.waitForURL('pensieve://app/inbox');
    await page.getByRole('heading', { name: '资料库', exact: true }).waitFor();
    const importFolder = path.join(temp, 'import-notes');
    await fs.mkdir(path.join(importFolder, '.obsidian'), { recursive: true });
    const importedText = '# 原始笔记\r\n保留换行、空格和表情🙂  ';
    await fs.writeFile(path.join(importFolder, '原始笔记.md'), importedText, 'utf8');
    await fs.writeFile(path.join(importFolder, '重复.txt'), importedText, 'utf8');
    await fs.writeFile(path.join(importFolder, 'ignored.png'), 'not imported', 'utf8');
    await fs.writeFile(path.join(importFolder, '.obsidian', 'hidden.md'), 'not imported', 'utf8');
    await page.getByLabel('选择资料文件夹', { exact: true }).setInputFiles(importFolder);
    await page.getByRole('region', { name: '待导入资料' }).waitFor();
    await page.getByRole('button', { name: '预览资料', exact: true }).click();
    const preview = page.getByRole('region', { name: '资料导入预览' });
    await preview.getByText('共 2 条 · 新增 1 · 重复 1 · 无效 0', { exact: true }).waitFor();
    await preview.getByRole('button', { name: '确认收集（1 条）', exact: true }).click();
    await page.getByRole('status').filter({ hasText: /^已收集 1 条原文/ }).waitFor();
    const inbox = await page.evaluate(() => fetch('/api/inbox').then(response => response.json()));
    assert.equal(inbox.documents.length, 1);
    assert.equal(inbox.batches.length, 1);
    assert.ok(inbox.documents[0].source_path.startsWith('import-notes/'));
    assert.ok(inbox.documents[0].source_modified_at);
    const original = await page.evaluate(id => fetch(`/api/inbox/${id}`).then(response => response.json()), inbox.documents[0].id);
    assert.equal(original.document.content, importedText);
    if (process.env.PENSIEVE_IMPORT_SCREENSHOT) await page.screenshot({ path: process.env.PENSIEVE_IMPORT_SCREENSHOT });

    await page.getByRole('button', { name: '粘贴文本', exact: true }).click();
    const paste = page.getByRole('textbox', { name: '粘贴正文', exact: true });
    await page.getByRole('textbox', { name: '标题（可选，最多 300 字）', exact: true }).fill('取消退出后保留的资料');
    await paste.fill('这份临时文本尚未确认导入。');
    await menuCommand('思考图谱');
    await page.waitForURL(route);
    await menuCommand('资料收件箱与导入');
    await page.waitForURL('pensieve://app/inbox');
    assert.equal(await paste.inputValue(), '这份临时文本尚未确认导入。');
    await app.evaluate(({ dialog }) => {
      globalThis.pensieveSmokeOriginalDialog = dialog.showMessageBoxSync;
      globalThis.pensieveSmokeLeaveDialogs = 0;
      dialog.showMessageBoxSync = () => { globalThis.pensieveSmokeLeaveDialogs++; return 0; };
    });
    // Electron handles beforeunload natively; CDP can report its dialog after it already closed.
    const dismissNativeDialog = dialog => { void dialog.dismiss().catch(() => {}); };
    page.on('dialog', dismissNativeDialog);
    try {
      // Real app.quit must reach beforeunload and leave the private service usable after cancellation.
      await app.evaluate(({ app }) => app.quit());
      for (let attempt = 0; attempt < 50; attempt++) {
        if (await app.evaluate(() => globalThis.pensieveSmokeLeaveDialogs > 0)) break;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      assert.ok(await app.evaluate(() => globalThis.pensieveSmokeLeaveDialogs > 0));
      assert.equal(await paste.inputValue(), '这份临时文本尚未确认导入。');
      assert.equal(await page.evaluate(() => fetch('/api/health').then(response => response.ok)), true);
    } finally {
      page.off('dialog', dismissNativeDialog);
      await app.evaluate(({ dialog }) => { dialog.showMessageBoxSync = globalThis.pensieveSmokeOriginalDialog; });
    }
    await page.getByRole('button', { name: '加入待导入', exact: true }).click();
    await page.getByRole('button', { name: '预览资料', exact: true }).click();
    await preview.getByRole('button', { name: '确认收集（1 条）', exact: true }).click();
    await page.getByRole('status').filter({ hasText: /^已收集 1 条原文/ }).waitFor();
    const twoBatches = await page.evaluate(() => fetch('/api/inbox').then(response => response.json()));
    const pastedBatch = twoBatches.documents.find(document => document.source_kind === 'paste').batch_id;
    await page.getByText('批次记录 · 2', { exact: true }).click();
    await page.getByRole('button', { name: `撤销批次 ${pastedBatch}`, exact: true }).click();
    await page.getByRole('button', { name: '确认撤销收件箱原文', exact: true }).click();
    await page.getByRole('status').filter({ hasText: /^已撤销该批次/ }).waitFor();
    await page.keyboard.press('Escape');
    await page.locator('.ps-drawer-backdrop').waitFor({ state: 'detached' });
    const afterUndo = await page.evaluate(() => fetch('/api/inbox').then(response => response.json()));
    assert.equal(afterUndo.documents.length, 1);
    assert.equal(afterUndo.batches.filter(batch => batch.undone_at).length, 1);
    console.log('PASS folder import, original text, deduplication, menu navigation, cancelled quit and batch undo');

    const importFixtures = path.resolve(__dirname, '../../../tests/fixtures/imports');
    const formats = [
      { name: 'sample.csv', markers: ['CSV synthetic source', '逗号,保留', 'first line', 'second line'] },
      { name: 'sample.tsv', markers: ['TSV synthetic source', '制表符样例🙂'] },
      { name: 'sample.xlsx', markers: ['## 工作表：收集记录', 'XLSX first sheet', '## 工作表：Second sheet', 'XLSX second sheet', '=20+22'] },
      { name: 'sample.docx', markers: ['DOCX opening paragraph', 'DOCX table cell', 'DOCX closing paragraph'] },
      { name: 'sample.pdf', markers: ['## 第 1 页', 'PDF first page', '## 第 2 页', 'PDF second page'] },
    ];
    // Custom-protocol response bodies need not survive in Chromium's inspector cache.
    // Clone the real renderer response so packaged parsing and UI uploads are both exercised.
    await page.evaluate(() => {
      const originalFetch = window.fetch;
      globalThis.pensieveSmokeOriginalFetch = originalFetch;
      globalThis.pensieveSmokeExtractions = {};
      window.fetch = async (...args) => {
        const response = await originalFetch(...args);
        const url = new URL(response.url);
        const method = args[1]?.method || (args[0] instanceof Request ? args[0].method : 'GET');
        if (method === 'POST' && url.pathname.endsWith('/api/inbox/extract')) {
          const record = { status: response.status };
          try { record.text = await response.clone().text(); }
          catch (error) { record.error = String(error); }
          globalThis.pensieveSmokeExtractions[url.searchParams.get('filename')] = record;
        }
        return response;
      };
    });
    let extracted;
    try {
      await page.getByLabel('选择资料文件', { exact: true }).setInputFiles(formats.map(({ name }) => path.join(importFixtures, name)));
      await page.waitForFunction(names => names.every(name => globalThis.pensieveSmokeExtractions[name]),
        formats.map(({ name }) => name), { timeout: 45000 });
      extracted = await page.evaluate(() => globalThis.pensieveSmokeExtractions);
    } finally {
      await page.evaluate(() => {
        window.fetch = globalThis.pensieveSmokeOriginalFetch;
        delete globalThis.pensieveSmokeOriginalFetch;
        delete globalThis.pensieveSmokeExtractions;
      });
    }
    const extractedText = new Map();
    for (let index = 0; index < formats.length; index++) {
      const response = extracted[formats[index].name];
      assert.equal(response.status, 200, `Packaged extraction failed for ${formats[index].name}: ${response.text}`);
      assert.equal(response.error, undefined, `${formats[index].name}: ${response.error}`);
      const data = JSON.parse(response.text);
      assert.equal(typeof data.content, 'string');
      assert.ok(Array.isArray(data.warnings) && data.warnings.every(warning => typeof warning === 'string'));
      let previous = -1;
      for (const marker of formats[index].markers) {
        const position = data.content.indexOf(marker);
        assert.ok(position > previous, `${formats[index].name} lost or reordered ${marker}`);
        previous = position;
      }
      extractedText.set(formats[index].name, data.content);
    }
    await page.getByRole('status').filter({ hasText: /^已读取 5 个文件/ }).waitFor();
    assert.deepEqual(await page.evaluate(() => fetch('/api/inbox').then(response => response.json())), afterUndo,
      'Extracting files must not create a batch or write source documents');
    await page.getByRole('button', { name: '预览资料', exact: true }).click();
    await preview.getByText('共 5 条 · 新增 5 · 重复 0 · 无效 0', { exact: true }).waitFor();
    assert.deepEqual(await page.evaluate(() => fetch('/api/inbox').then(response => response.json())), afterUndo,
      'Previewing extracted files must not write source documents');
    await preview.getByRole('button', { name: '确认收集（5 条）', exact: true }).click();
    await page.getByRole('status').filter({ hasText: /^已收集 5 条原文/ }).waitFor();
    const withExtracted = await page.evaluate(() => fetch('/api/inbox').then(response => response.json()));
    assert.equal(withExtracted.documents.length, 6, 'Each extracted file must produce exactly one document');
    assert.equal(withExtracted.batches.length, 3);
    for (const { name } of formats) {
      const document = withExtracted.documents.find(item => item.source_path === name);
      assert.ok(document && document.source_kind === 'file' && document.source_modified_at, `Missing source metadata for ${name}`);
      const detail = await page.evaluate(id => fetch(`/api/inbox/${id}`).then(response => response.json()), document.id);
      assert.equal(detail.document.content, extractedText.get(name), `${name} changed between extraction and storage`);
    }
    console.log('PASS packaged CSV, TSV, XLSX, DOCX and PDF extraction, read-only preview and exact imported text');

    await page.getByRole('link', { name: '数据', exact: true }).click();
    await page.getByRole('tab', { name: '备份与恢复', exact: true }).click();
    const backupFile = path.join(temp, 'backup.json');
    await app.evaluate(({ session }, file) => {
      globalThis.pensieveSmokeDownloaded = new Promise(resolve => {
        session.fromPartition('persist:pensieve-local').once('will-download', (_event, item) => {
          globalThis.pensieveSmokeDownload = item;
          item.once('done', (_event, state) => resolve({ state, received: item.getReceivedBytes(), total: item.getTotalBytes() }));
          // Electron uses a native Save dialog; the test chooses its temporary destination.
          item.setSavePath(file);
        });
      });
    }, backupFile);
    const downloading = page.waitForEvent('download');
    await page.getByRole('link', { name: '下载完整备份' }).click();
    const download = await downloading;
    assert.equal(download.suggestedFilename(), 'pensieve-backup.json');
    console.log('Checking backup download');
    let downloadTimer;
    try {
      const completed = await Promise.race([app.evaluate(() => globalThis.pensieveSmokeDownloaded),
        new Promise((_, reject) => { downloadTimer = setTimeout(() => reject(new Error('Backup download did not finish in 15 seconds')), 15000); })]);
      assert.equal(completed.state, 'completed');
      assert.ok(completed.received > 0);
    } catch (error) {
      console.error('Download state', await app.evaluate(() => {
        const item = globalThis.pensieveSmokeDownload;
        return item && { state: item.getState(), received: item.getReceivedBytes(), total: item.getTotalBytes(), paused: item.isPaused() };
      }));
      throw error;
    } finally { clearTimeout(downloadTimer); }
    const backup = JSON.parse(await fs.readFile(backupFile, 'utf8'));
    assert.equal(backup.format, 'pensieve-personal-backup');
    assert.equal(backup.version, 19);
    assert.equal(backup.inbox_documents.find(document => document.id === inbox.documents[0].id).content, importedText);
    assert.equal(backup.import_batches.length, 3);
    assert.equal(backup.inbox_documents.length, 6);
    for (const [name, content] of extractedText) {
      assert.equal(backup.inbox_documents.find(document => document.source_path === name).content, content);
    }
    assert.ok(backup.diary_drafts.some(draft => draft.body === body));
    console.log('PASS streaming events and backup download');

    const disposableDate = '2026-10-20';
    await page.goto(`pensieve://app/write?date=${disposableDate}`);
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    await page.getByRole('textbox', { name: '日记正文' }).fill('只用于验证清除操作的临时日记。');
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    await page.getByRole('link', { name: '数据', exact: true }).click();
    await page.getByRole('tab', { name: /^日记归档/ }).click();
    await page.locator('main li').filter({ has: page.getByRole('link', { name: disposableDate, exact: true }) })
      .getByRole('button', { name: '清除这篇日记' }).click();
    await page.getByRole('button', { name: '确认永久清除' }).click();
    await page.getByRole('status').filter({ hasText: /^已永久清除/ }).waitFor();
    await page.getByRole('region', { name: '最近记录' }).getByRole('link', { name: disposableDate, exact: true }).waitFor({ state: 'detached' });

    // Direct sidebar diary archive -> unarchive -> withdraw -> purge lifecycle inside unified SidebarRecordRow.
    const sidebarDate = '2026-10-19';
    await page.goto(`pensieve://app/write?date=${sidebarDate}`);
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    await page.getByRole('textbox', { name: '日记正文' }).fill('用于验证侧栏直接归档与删除的日期日记。');
    await page.getByRole('status').filter({ hasText: /^已保存到本机$/ }).waitFor();
    const clickSidebarRowButton = async (region, rowName, buttonName) => {
      const row = region.locator('li.desktop-record-item').filter({ has: page.getByRole('link', { name: rowName, exact: true }) }).first();
      await row.waitFor();
      await row.hover();
      const btn = row.getByRole('button', { name: buttonName });
      await btn.waitFor({ state: 'visible' });
      // Wait for any in-flight archive/unarchive mutation (`disabled={busy}`) to settle before clicking.
      await page.waitForFunction(
        ({ label }) => {
          const el = document.querySelector(`button[aria-label="${label}"]`);
          return Boolean(el && !el.disabled);
        },
        { label: buttonName },
      );
      await btn.click();
    };
    const recentsRegion = page.getByRole('region', { name: '最近记录' });
    await recentsRegion.getByRole('link', { name: sidebarDate, exact: true }).waitFor();
    await clickSidebarRowButton(recentsRegion, sidebarDate, `归档日记 ${sidebarDate}`);
    await recentsRegion.getByRole('link', { name: sidebarDate, exact: true }).waitFor({ state: 'detached' });
    const archivedRegion = page.getByRole('region', { name: '已归档记录' });
    await archivedRegion.getByRole('button', { name: /^已归档/ }).click();
    await archivedRegion.getByRole('link', { name: sidebarDate, exact: true }).waitFor();
    await clickSidebarRowButton(archivedRegion, sidebarDate, `取消归档日记 ${sidebarDate}`);
    await recentsRegion.getByRole('link', { name: sidebarDate, exact: true }).waitFor();
    await clickSidebarRowButton(recentsRegion, sidebarDate, `清除日记 ${sidebarDate}`);
    await page.getByRole('dialog', { name: `处理日记 ${sidebarDate}？` }).getByRole('button', { name: '确认永久清除' }).click();
    await recentsRegion.getByRole('link', { name: sidebarDate, exact: true }).waitFor({ state: 'detached' });
    console.log('PASS deleted and archived diaries work directly from unified sidebar rows and MorePage');

    const requests = [];
    fixture = http.createServer((request, response) => {
      requests.push(request.url);
      if (request.url === '/pensieve/api/health') {
        response.writeHead(200, { 'Content-Type': 'application/json' }).end('{"ok":true}');
      } else if (request.url === '/pensieve/') {
        response.writeHead(200, { 'Content-Type': 'text/html' }).end('<!doctype html><h1>Remote fixture</h1>');
      } else response.writeHead(404).end();
    });
    await new Promise((resolve, reject) => { fixture.once('error', reject); fixture.listen(0, '127.0.0.1', resolve); });
    const remoteURL = `http://127.0.0.1:${fixture.address().port}/pensieve/`;
    page = await chooseData('remote', remoteURL);
    await page.getByRole('heading', { name: 'Remote fixture' }).waitFor();
    await assertNativeControls(page, false);
    assert.equal(await page.evaluate(() => typeof window.pensieveWorkspace), 'undefined');
    assert.deepEqual(requests.filter(url => url.includes('health')), ['/pensieve/api/health']);
    assert.equal(await page.evaluate(() => localStorage.getItem('pensieve-smoke-marker')), null);
    await page.evaluate(() => localStorage.setItem('pensieve-smoke-marker', 'remote workspace'));
    assert.equal(await app.evaluate(({ BrowserWindow, session }) => {
      const win = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('http:'));
      return win.webContents.session === session.fromPartition('persist:pensieve') &&
        win.webContents.session !== session.fromPartition('persist:pensieve-local');
    }), true);
    page = await chooseData('local');
    await assertNativeControls(page, true);
    await page.goto(route);
    await assertSaved(page);
    console.log('PASS settings IPC, remote subpath health check and isolated storage');
    for (const width of [620, 1180]) {
      const contentSize = await app.evaluate(({ BrowserWindow }, width) => {
        const win = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:'));
        win.setSize(width, width === 620 ? 480 : 800);
        return win.getContentSize();
      }, width);
      await page.waitForFunction(([width, height]) => window.innerWidth === width && window.innerHeight === height, contentSize);
      const box = await page.getByRole('textbox', { name: '日记正文' }).boundingBox();
      const viewport = await page.evaluate(() => document.documentElement.clientWidth);
      assert.ok(box && box.x >= 0 && box.x + box.width <= viewport, `Editor clipped at window width ${width}`);
      if (width === 620) {
        await page.getByRole('button', { name: '展开侧栏' }).click();
        const side = await page.getByRole('complementary', { name: '工作区侧栏' }).boundingBox();
        const compactEditor = await page.getByRole('textbox', { name: '日记正文' }).boundingBox();
        assert.ok(compactEditor.x >= side.x + side.width, 'Compact sidebar must not cover the editor');
        await page.getByRole('button', { name: '收起侧栏' }).click();
      }
    }
    console.log('PASS editor bounds at 620px and 1180px');
    const modelRequests = [];
    const connectionChecks = () => modelRequests.filter(
      item => item.url === '/v1/chat/completions'
        && Array.isArray(item.body?.messages)
        && item.body.messages.length === 1
        && item.body.messages[0]?.role === 'user'
        && item.body.messages[0]?.content === 'Reply with OK.',
    );
    modelFixture = http.createServer((request, response) => {
      let data = '';
      request.on('data', chunk => { data += chunk; });
      request.on('end', () => {
        modelRequests.push({
          url: request.url,
          authorization: request.headers.authorization,
          body: data ? JSON.parse(data) : null,
        });
        response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'OK' } }] }));
      });
    });
    await new Promise(resolve => modelFixture.listen(0, '127.0.0.1', resolve));
    const modelBase = `http://127.0.0.1:${modelFixture.address().port}/v1`;
    // Verify both visible entry points: top-bar icon button (works with sidebar collapsed) and sidebar footer button.
    await page.getByRole('button', { name: '模型设置', exact: true }).waitFor();
    await page.getByRole('button', { name: '展开侧栏' }).click();
    const [settings] = await Promise.all([
      app.waitForEvent('window'),
      page.getByRole('button', { name: /模型与 API Key/ }).click(),
    ]);
    await settings.waitForLoadState('domcontentloaded');
    await settings.getByRole('button', { name: '测试连接' }).waitFor();
    await settings.waitForFunction(() => !document.getElementById('test').disabled);
    assert.equal(await settings.title(), 'Pensieve · 模型设置');
    // Verify selecting a built-in provider preset auto-fills official endpoint + default model + recommendation chips.
    await settings.locator('#provider-preset').selectOption('deepseek');
    assert.equal(await settings.locator('#base-url').inputValue(), 'https://api.deepseek.com/v1');
    assert.equal(await settings.locator('#model').inputValue(), 'deepseek-chat');
    assert.ok((await settings.locator('#model-chips .model-chip').count()) >= 2);
    await settings.locator('#base-url').fill(modelBase);
    await settings.locator('#model').fill('smoke-model');
    await settings.locator('#api-key').fill('synthetic-smoke-key');
    await settings.getByRole('button', { name: '测试连接' }).click();
    await settings.getByRole('status').filter({ hasText: /^连接成功/ }).waitFor();
    const firstChecks = connectionChecks();
    assert.equal(firstChecks.length, 1);
    assert.equal(firstChecks[0].url, '/v1/chat/completions');
    assert.equal(firstChecks[0].authorization, 'Bearer synthetic-smoke-key');
    assert.deepEqual(firstChecks[0].body.messages, [{ role: 'user', content: 'Reply with OK.' }]);
    await settings.getByRole('button', { name: '保存设置' }).click();
    await settings.getByRole('status').filter({ hasText: /^设置已加密保存/ }).waitFor();
    const encryptedFile = await fs.readFile(path.join(userData, 'model-config.json'), 'utf8');
    assert.ok(!encryptedFile.includes('synthetic-smoke-key'));
    assert.ok(JSON.parse(encryptedFile).encryptedKey);
    assert.equal(await settings.locator('#api-key').inputValue(), '');
    assert.equal(await settings.evaluate(() => getComputedStyle(document.querySelector('main.popup-shell')).borderRadius), '0px');
    assert.deepEqual(await settings.evaluate(() => {
      const header = document.querySelector('.sheet-header');
      const titleWrap = document.querySelector('.sheet-title-wrap');
      const closeBtn = document.querySelector('#close-window');
      const region = el => getComputedStyle(el).webkitAppRegion || getComputedStyle(el).appRegion;
      const t = titleWrap.getBoundingClientRect();
      const b = closeBtn.getBoundingClientRect();
      const overlaps = !(b.right <= t.left || b.left >= t.right || b.bottom <= t.top || b.top >= t.bottom);
      return { header: region(header), title: region(titleWrap), close: region(closeBtn), overlaps };
    }), { header: 'none', title: 'drag', close: 'no-drag', overlaps: false });
    assert.equal(await app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows().find(w => !w.isDestroyed() && w.getTitle() === 'Pensieve · 模型设置');
      return Boolean(win && win.hasShadow());
    }), true);
    await settings.screenshot({ path: path.join(os.tmpdir(), 'pensieve-model-settings-smoke.png') });
    await Promise.all([
      settings.waitForEvent('close'),
      settings.getByRole('button', { name: '关闭', exact: true }).click({ noWaitAfter: true }).catch(err => {
        if (!/Target page, context or browser has been closed/i.test(String(err))) throw err;
      }),
    ]);
    const rememberedBounds = await app.evaluate(({ BrowserWindow }) => {
      // Page.close() may resolve before its BrowserWindow leaves the list.
      const win = BrowserWindow.getAllWindows().find(win => !win.isDestroyed()
        && !win.webContents.isDestroyed() && win.webContents.getURL().startsWith('pensieve:'));
      if (!win) throw new Error('The local workspace window is missing after closing settings');
      win.setSize(1000, 700);
      return win.getNormalBounds();
    });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.screenshot({ path: path.join(process.platform === 'darwin' ? '/private/tmp' : os.tmpdir(), 'pensieve-desktop-smoke.png'), fullPage: true });
    await close();
    page = await launch(route);
    await assertSaved(page);
    assert.deepEqual(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().find(win => win.webContents.getURL().startsWith('pensieve:')).getNormalBounds()), rememberedBounds);
    const reopenSettings = await modelSettings();
    assert.equal(await reopenSettings.locator('#base-url').inputValue(), modelBase);
    assert.equal(await reopenSettings.locator('#api-key').inputValue(), '');
    assert.match(await reopenSettings.locator('#api-key').getAttribute('placeholder'), /已有密钥/);
    await reopenSettings.getByRole('button', { name: '测试连接' }).click();
    await reopenSettings.getByRole('status').filter({ hasText: /^连接成功/ }).waitFor();
    // After restart, WritePage may also trigger a real-time thinking stream against the saved local endpoint.
    const secondChecks = connectionChecks();
    assert.equal(secondChecks.length, 2);
    assert.equal(secondChecks[1].authorization, 'Bearer synthetic-smoke-key');
    await reopenSettings.getByRole('button', { name: '清除已保存设置' }).click();
    await reopenSettings.getByRole('status').filter({ hasText: /^已清除保存的设置/ }).waitFor();
    await assert.rejects(fs.access(path.join(userData, 'model-config.json')));
    await Promise.all([
      reopenSettings.waitForEvent('close'),
      reopenSettings.getByRole('button', { name: '取消', exact: true }).click({ noWaitAfter: true }).catch(err => {
        if (!/Target page, context or browser has been closed/i.test(String(err))) throw err;
      }),
    ]);
    console.log('PASS OS encrypted model settings, synthetic connection test, clear, window/diary restore and restart');
  } catch (error) {
    console.error('Smoke assertion failed before cleanup:', error);
    if (stderr) console.error(stderr);
    throw error;
  } finally {
    try { await close(); } finally {
      if (fixture) { fixture.closeAllConnections(); await new Promise(resolve => fixture.close(resolve)); }
      if (modelFixture) { modelFixture.closeAllConnections(); await new Promise(resolve => modelFixture.close(resolve)); }
      await fs.rm(temp, { recursive: true, force: true });
    }
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
