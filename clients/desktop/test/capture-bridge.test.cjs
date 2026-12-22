'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const {
  safeRouteFromUrl,
  validateSafeSvgMarkup,
  startCaptureBridge,
} = require('../capture-bridge');

function makeFakeImage({ width = 1200, height = 800, pngBytes = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), jpegBytes = Buffer.from([255, 216, 255, 217]), empty = false } = {}) {
  const image = {
    isEmpty: () => empty,
    getSize: () => ({ width, height }),
    resize: ({ width: nextW }) => {
      const nextH = Math.max(1, Math.round((height * nextW) / Math.max(1, width)));
      return makeFakeImage({ width: nextW, height: nextH, pngBytes, jpegBytes, empty });
    },
    toPNG: () => pngBytes,
    toJPEG: () => jpegBytes,
  };
  return image;
}

function makeFakeWindow({
  destroyed = false,
  minimized = false,
  visible = true,
  maximized = false,
  url = 'pensieve://app/write?board=board-123&token=secret',
  capturePage = async () => makeFakeImage(),
} = {}) {
  return {
    isDestroyed: () => destroyed,
    isMinimized: () => minimized,
    isVisible: () => visible,
    isMaximized: () => maximized,
    webContents: {
      getURL: () => url,
      capturePage,
    },
  };
}

test('safeRouteFromUrl keeps whitelisted query params and strips sensitive ones', () => {
  assert.equal(safeRouteFromUrl('pensieve://app/write?board=board-1&token=leak&date=2026-12-22'), '/write?board=board-1&date=2026-12-22');
  assert.equal(safeRouteFromUrl('pensieve://app/more?tab=agent&secret=1'), '/more?tab=agent');
  assert.equal(safeRouteFromUrl(''), '/');
});

test('validateSafeSvgMarkup accepts clean SVG and rejects script or foreignObject', () => {
  assert.equal(validateSafeSvgMarkup('<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'), null);
  assert.ok(validateSafeSvgMarkup('<svg><script>alert(1)</script></svg>'));
  assert.ok(validateSafeSvgMarkup('<svg><foreignObject><div>x</div></foreignObject></svg>'));
  assert.ok(validateSafeSvgMarkup('<svg onload="alert(1)"></svg>'));
  assert.ok(validateSafeSvgMarkup('<html></html>'));
});

test('capture bridge enforces auth, window states, resize, size cap, and single-flight lock', async () => {
  let currentWindow = null;
  let releaseSlowCapture = null;
  const bridge = await startCaptureBridge({
    getMainWindow: () => currentWindow,
    getTheme: () => 'dark',
    maxBytes: 64,
    rasterizeSvg: async ({ width, height, format }) => ({
      buffer: format === 'jpeg' ? Buffer.from([255, 216, 255, 217]) : Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
      width: width * 2,
      height: height * 2,
      mimeType: format === 'jpeg' ? 'image/jpeg' : 'image/png',
    }),
  });

  try {
    // 1. 鉴权失败与方法检查
    const unauth = await fetch(`${bridge.url}/internal/capture/window`, { method: 'POST', body: '{}' });
    assert.equal(unauth.status, 403);

    const headers = {
      'content-type': 'application/json',
      'x-pensieve-capture-token': bridge.token,
    };
    const wrongMethod = await fetch(`${bridge.url}/internal/capture/window`, { method: 'GET', headers });
    assert.equal(wrongMethod.status, 405);

    // 2. 窗口状态拒绝（未打开 / 最小化 / 隐藏）
    const noWin = await fetch(`${bridge.url}/internal/capture/window`, { method: 'POST', headers, body: '{}' });
    assert.equal(noWin.status, 409);
    assert.equal((await noWin.json()).code, 'window_not_capturable');

    currentWindow = makeFakeWindow({ minimized: true });
    const minWin = await fetch(`${bridge.url}/internal/capture/window`, { method: 'POST', headers, body: '{}' });
    assert.equal(minWin.status, 409);
    assert.equal((await minWin.json()).code, 'window_minimized');

    currentWindow = makeFakeWindow({ visible: false });
    const hiddenWin = await fetch(`${bridge.url}/internal/capture/window`, { method: 'POST', headers, body: '{}' });
    assert.equal(hiddenWin.status, 409);
    assert.equal((await hiddenWin.json()).code, 'window_hidden');

    // 3. 正常截屏 + 等比缩放 + 路由脱敏 + 拒绝 svg 格式
    currentWindow = makeFakeWindow({
      maximized: true,
      capturePage: async () => makeFakeImage({ width: 2400, height: 1200 }),
    });
    const okRes = await fetch(`${bridge.url}/internal/capture/window`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ format: 'png', max_width: 1200 }),
    });
    assert.equal(okRes.status, 200);
    const okBody = await okRes.json();
    assert.equal(okBody.ok, true);
    assert.equal(okBody.width, 1200);
    assert.equal(okBody.height, 600);
    assert.equal(okBody.route, '/write?board=board-123');
    assert.equal(okBody.theme, 'dark');
    assert.equal(okBody.window_state, 'maximized');
    assert.ok(okBody.image_base64);

    const badFormat = await fetch(`${bridge.url}/internal/capture/window`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ format: 'svg' }),
    });
    assert.equal(badFormat.status, 422);

    // 4. 超过体积上限返回 413
    currentWindow = makeFakeWindow({
      capturePage: async () => makeFakeImage({ pngBytes: Buffer.alloc(128, 1) }),
    });
    const tooLarge = await fetch(`${bridge.url}/internal/capture/window`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ format: 'png' }),
    });
    assert.equal(tooLarge.status, 413);
    assert.equal((await tooLarge.json()).code, 'screenshot_too_large');

    // 5. 并发单飞锁返回 429
    currentWindow = makeFakeWindow({
      capturePage: () => new Promise(resolve => {
        releaseSlowCapture = () => resolve(makeFakeImage());
      }),
    });
    const firstPromise = fetch(`${bridge.url}/internal/capture/window`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ format: 'png' }),
    });
    await new Promise(resolve => setTimeout(resolve, 30));
    const secondRes = await fetch(`${bridge.url}/internal/capture/window`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ format: 'png' }),
    });
    assert.equal(secondRes.status, 429);
    assert.equal((await secondRes.json()).code, 'capture_busy');
    releaseSlowCapture();
    assert.equal((await firstPromise).status, 200);

    // 6. SVG 光栅化成功与脚本注入拒绝
    const svgBad = await fetch(`${bridge.url}/internal/capture/svg`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ svg: '<svg><script>x</script></svg>', format: 'png', width: 400, height: 300 }),
    });
    assert.equal(svgBad.status, 422);

    const svgOk = await fetch(`${bridge.url}/internal/capture/svg`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        svg: '<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"></svg>',
        format: 'jpeg',
        width: 400,
        height: 300,
      }),
    });
    assert.equal(svgOk.status, 200);
    const svgBody = await svgOk.json();
    assert.equal(svgBody.mime_type, 'image/jpeg');
    assert.equal(svgBody.width, 800);
    assert.equal(svgBody.height, 600);
  } finally {
    await bridge.stop();
  }
});
