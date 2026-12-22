'use strict';

const crypto = require('node:crypto');
const http = require('node:http');

const DEFAULT_MAX_BYTES = 4 * 1024 * 1024;
const DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024;
const DEFAULT_TIMEOUT_MS = 8000;
const DEFAULT_RASTER_IDLE_MS = 60_000;
const ALLOWED_ROUTE_QUERY_KEYS = new Set(['board', 'date', 'tab']);

const RASTER_PAGE_HTML = [
  '<!doctype html>',
  '<html><head><meta charset="utf-8">',
  '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src blob: data:;">',
  '</head><body style="margin:0;background:transparent;"></body></html>',
].join('');

function clampInt(value, fallback, min, max) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback;
  return Math.max(min, Math.min(max, Math.round(value)));
}

function normalizeFormat(raw) {
  const value = typeof raw === 'string' ? raw.trim().toLowerCase() : 'png';
  if (value === 'png' || value === 'jpeg') return value;
  return null;
}

function constantTimeTokenMatch(provided, expected) {
  if (typeof provided !== 'string' || !provided || !expected) return false;
  const a = Buffer.from(provided, 'utf8');
  const b = Buffer.from(expected, 'utf8');
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

function safeRouteFromUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl.trim()) return '/';
  try {
    const parsed = new URL(rawUrl);
    const params = new URLSearchParams();
    for (const [key, value] of parsed.searchParams.entries()) {
      if (ALLOWED_ROUTE_QUERY_KEYS.has(key) && value.length <= 128) {
        params.append(key, value);
      }
    }
    const qs = params.toString();
    return qs ? `${parsed.pathname || '/'}?${qs}` : (parsed.pathname || '/');
  } catch {
    return '/';
  }
}

function validateSafeSvgMarkup(svg) {
  if (typeof svg !== 'string') return 'SVG 内容必须是字符串';
  const trimmed = svg.trim();
  if (!trimmed) return 'SVG 内容不能为空';
  if (!(trimmed.startsWith('<?xml') || trimmed.startsWith('<svg'))) {
    return 'SVG 内容必须以 <?xml 或 <svg 开头';
  }
  if (!trimmed.includes('<svg') || !trimmed.includes('</svg>')) {
    return 'SVG 内容不完整';
  }
  const forbidden = /<(?:script|foreignObject|iframe|object|embed)\b|on[a-z]+\s*=|javascript:/i;
  if (forbidden.test(trimmed)) {
    return 'SVG 内容包含禁止执行的脚本或外部嵌入标签';
  }
  return null;
}

function withTimeout(promise, timeoutMs, message) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      const err = new Error(message);
      err.code = 'capture_timeout';
      reject(err);
    }, timeoutMs);
    Promise.resolve(promise).then(
      value => { clearTimeout(timer); resolve(value); },
      error => { clearTimeout(timer); reject(error); },
    );
  });
}

function readJsonBody(req, maxBodyBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    const finish = (err, value) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve(value);
    };
    req.on('data', chunk => {
      total += chunk.length;
      if (total > maxBodyBytes) {
        const err = new Error('请求体超过大小限制');
        err.statusCode = 413;
        err.code = 'payload_too_large';
        req.destroy();
        finish(err);
        return;
      }
      chunks.push(chunk);
    });
    req.on('error', err => finish(err));
    req.on('end', () => {
      if (chunks.length === 0) {
        finish(null, {});
        return;
      }
      try {
        const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          const err = new Error('请求体必须是 JSON 对象');
          err.statusCode = 422;
          err.code = 'invalid_request';
          finish(err);
          return;
        }
        finish(null, parsed);
      } catch {
        const err = new Error('请求体不是合法 JSON');
        err.statusCode = 400;
        err.code = 'invalid_json';
        finish(err);
      }
    });
  });
}

function sendJson(res, status, payload) {
  const raw = Buffer.from(JSON.stringify(payload), 'utf8');
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': String(raw.length),
    'cache-control': 'no-store',
  });
  res.end(raw);
}

function createElectronSvgRasterizer(BrowserWindowCtor, idleMs = DEFAULT_RASTER_IDLE_MS) {
  let rasterWin = null;
  let idleTimer = null;

  const destroyWindow = () => {
    clearTimeout(idleTimer);
    idleTimer = null;
    if (rasterWin && !rasterWin.isDestroyed()) {
      try { rasterWin.destroy(); } catch { /* ignore */ }
    }
    rasterWin = null;
  };

  const scheduleIdleCleanup = () => {
    clearTimeout(idleTimer);
    if (idleMs > 0) {
      idleTimer = setTimeout(destroyWindow, idleMs);
      if (typeof idleTimer.unref === 'function') idleTimer.unref();
    }
  };

  const ensureWindow = async () => {
    if (rasterWin && !rasterWin.isDestroyed()) return rasterWin;
    if (typeof BrowserWindowCtor !== 'function') {
      const err = new Error('当前桌面环境不支持离屏 SVG 光栅化');
      err.statusCode = 503;
      err.code = 'rasterizer_unavailable';
      throw err;
    }
    const win = new BrowserWindowCtor({
      width: 64,
      height: 64,
      show: false,
      frame: false,
      skipTaskbar: true,
      focusable: false,
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    win.webContents.on('will-navigate', event => event.preventDefault());
    win.on('closed', () => {
      if (rasterWin === win) rasterWin = null;
    });
    await win.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(RASTER_PAGE_HTML)}`);
    rasterWin = win;
    return win;
  };

  const rasterize = async ({ svg, width, height, format, quality, maxWidth, scale }) => {
    const win = await ensureWindow();
    const mimeType = format === 'jpeg' ? 'image/jpeg' : 'image/png';
    const script = `(() => {
      const svg = ${JSON.stringify(svg)};
      const srcW = ${JSON.stringify(width)};
      const srcH = ${JSON.stringify(height)};
      const mimeType = ${JSON.stringify(mimeType)};
      const quality = ${JSON.stringify(quality / 100)};
      const maxWidth = ${JSON.stringify(maxWidth)};
      const scale = ${JSON.stringify(scale)};
      return new Promise((resolve, reject) => {
        const blob = new Blob([svg], { type: 'image/svg+xml;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const img = new Image();
        img.onload = () => {
          try {
            const naturalW = Math.max(1, Math.round(srcW || img.naturalWidth || 800));
            const naturalH = Math.max(1, Math.round(srcH || img.naturalHeight || 600));
            const targetW = Math.max(1, Math.min(4096, Math.round(Math.min(naturalW * scale, maxWidth))));
            const ratio = targetW / naturalW;
            const targetH = Math.max(1, Math.min(4096, Math.round(naturalH * ratio)));
            const canvas = document.createElement('canvas');
            canvas.width = targetW;
            canvas.height = targetH;
            const ctx = canvas.getContext('2d');
            if (!ctx) throw new Error('Canvas 2D 不可用');
            ctx.scale(targetW / naturalW, targetH / naturalH);
            ctx.drawImage(img, 0, 0, naturalW, naturalH);
            const dataUrl = mimeType === 'image/jpeg'
              ? canvas.toDataURL('image/jpeg', quality)
              : canvas.toDataURL('image/png');
            resolve({ dataUrl, width: targetW, height: targetH });
          } catch (err) {
            reject(err);
          } finally {
            URL.revokeObjectURL(url);
          }
        };
        img.onerror = () => {
          URL.revokeObjectURL(url);
          reject(new Error('SVG 光栅化失败'));
        };
        img.src = url;
      });
    })()`;

    try {
      const rendered = await win.webContents.executeJavaScript(script, false);
      const dataUrl = typeof rendered?.dataUrl === 'string' ? rendered.dataUrl : '';
      const commaIdx = dataUrl.indexOf(',');
      if (commaIdx < 0) throw new Error('SVG 光栅化结果为空');
      const buffer = Buffer.from(dataUrl.slice(commaIdx + 1), 'base64');
      scheduleIdleCleanup();
      return {
        buffer,
        width: Number(rendered.width) || width,
        height: Number(rendered.height) || height,
        mimeType,
      };
    } catch (error) {
      destroyWindow();
      throw error;
    }
  };

  return { rasterize, dispose: destroyWindow };
}

/**
 * 在 Electron 主进程启动仅监听 127.0.0.1 的内部截图与 SVG 光栅化桥接服务。
 * 仅允许截取传入的 getMainWindow() 主窗口，物理隔离模型设置窗与引导窗。
 */
async function startCaptureBridge({
  getMainWindow,
  getTheme = () => 'light',
  BrowserWindowCtor = null,
  rasterizeSvg = null,
  maxBytes = DEFAULT_MAX_BYTES,
  maxBodyBytes = DEFAULT_MAX_BODY_BYTES,
  captureTimeoutMs = DEFAULT_TIMEOUT_MS,
  rasterIdleMs = DEFAULT_RASTER_IDLE_MS,
} = {}) {
  const token = crypto.randomBytes(32).toString('base64url');
  let inFlight = false;
  let closed = false;

  const ownedRasterizer = rasterizeSvg
    ? { rasterize: rasterizeSvg, dispose: () => {} }
    : createElectronSvgRasterizer(BrowserWindowCtor, rasterIdleMs);

  const handleWindowCapture = async body => {
    const format = normalizeFormat(body.format);
    if (!format) {
      return {
        status: 422,
        payload: { ok: false, code: 'invalid_format', message: '窗口截屏仅支持 png 或 jpeg 格式' },
      };
    }
    const quality = clampInt(body.quality, 85, 50, 95);
    const maxWidth = clampInt(body.max_width, 1600, 400, 2560);

    const win = typeof getMainWindow === 'function' ? getMainWindow() : null;
    if (!win || (typeof win.isDestroyed === 'function' && win.isDestroyed())) {
      return {
        status: 409,
        payload: { ok: false, code: 'window_not_capturable', message: 'Pensieve 主窗口尚未打开或已关闭' },
      };
    }
    if (typeof win.isMinimized === 'function' && win.isMinimized()) {
      return {
        status: 409,
        payload: {
          ok: false,
          code: 'window_minimized',
          message: 'Pensieve 主窗口当前处于最小化状态，无法截取画面（系统不会自动弹窗打断）',
        },
      };
    }
    if (typeof win.isVisible === 'function' && !win.isVisible()) {
      return {
        status: 409,
        payload: {
          ok: false,
          code: 'window_hidden',
          message: 'Pensieve 主窗口当前处于隐藏状态，无法截取画面',
        },
      };
    }

    let image = await withTimeout(
      win.webContents.capturePage(),
      captureTimeoutMs,
      '窗口截图超时，请稍后重试',
    );
    if (!image || (typeof image.isEmpty === 'function' && image.isEmpty())) {
      return {
        status: 409,
        payload: { ok: false, code: 'window_capture_empty', message: '抓取到的窗口画面为空，请确认窗口已渲染' },
      };
    }

    let size = typeof image.getSize === 'function' ? image.getSize() : { width: 0, height: 0 };
    if (size.width > maxWidth && typeof image.resize === 'function') {
      image = image.resize({ width: maxWidth, quality: 'good' });
      size = typeof image.getSize === 'function' ? image.getSize() : size;
    }

    const buffer = format === 'jpeg' ? image.toJPEG(quality) : image.toPNG();
    if (!Buffer.isBuffer(buffer) || buffer.length === 0) {
      return {
        status: 500,
        payload: { ok: false, code: 'encode_failed', message: '窗口画面编码失败' },
      };
    }
    if (buffer.length > maxBytes) {
      return {
        status: 413,
        payload: {
          ok: false,
          code: 'screenshot_too_large',
          message: `截图体积（${buffer.length} 字节）超过上限（${maxBytes} 字节），请调小 max_width 或改用 jpeg 格式`,
        },
      };
    }

    const rawUrl = typeof win.webContents.getURL === 'function' ? win.webContents.getURL() : '';
    return {
      status: 200,
      payload: {
        ok: true,
        target: 'window',
        format,
        mime_type: format === 'jpeg' ? 'image/jpeg' : 'image/png',
        width: Number(size.width) || 0,
        height: Number(size.height) || 0,
        bytes: buffer.length,
        route: safeRouteFromUrl(rawUrl),
        theme: getTheme() === 'dark' ? 'dark' : 'light',
        window_state: typeof win.isMaximized === 'function' && win.isMaximized() ? 'maximized' : 'normal',
        captured_at: new Date().toISOString(),
        image_base64: buffer.toString('base64'),
      },
    };
  };

  const handleSvgRasterize = async body => {
    const format = normalizeFormat(body.format);
    if (!format) {
      return {
        status: 422,
        payload: { ok: false, code: 'invalid_format', message: 'SVG 光栅化仅支持 png 或 jpeg 格式' },
      };
    }
    const svgErr = validateSafeSvgMarkup(body.svg);
    if (svgErr) {
      return {
        status: 422,
        payload: { ok: false, code: 'invalid_svg', message: svgErr },
      };
    }
    const width = clampInt(body.width, 960, 120, 4096);
    const height = clampInt(body.height, 640, 120, 4096);
    const quality = clampInt(body.quality, 85, 50, 95);
    const maxWidth = clampInt(body.max_width, 1600, 400, 2560);
    const scale = clampInt(body.scale, 2, 1, 2);

    const rendered = await withTimeout(
      ownedRasterizer.rasterize({
        svg: body.svg,
        width,
        height,
        format,
        quality,
        maxWidth,
        scale,
      }),
      captureTimeoutMs,
      '思考画板离屏光栅化超时',
    );
    const buffer = rendered?.buffer;
    if (!Buffer.isBuffer(buffer) || buffer.length === 0) {
      return {
        status: 500,
        payload: { ok: false, code: 'rasterize_failed', message: 'SVG 光栅化结果为空' },
      };
    }
    if (buffer.length > maxBytes) {
      return {
        status: 413,
        payload: {
          ok: false,
          code: 'screenshot_too_large',
          message: `画板快照体积（${buffer.length} 字节）超过上限（${maxBytes} 字节），请调小 max_width 或改用 jpeg 格式`,
        },
      };
    }
    return {
      status: 200,
      payload: {
        ok: true,
        target: 'board',
        format,
        mime_type: rendered.mimeType || (format === 'jpeg' ? 'image/jpeg' : 'image/png'),
        width: Number(rendered.width) || width,
        height: Number(rendered.height) || height,
        bytes: buffer.length,
        captured_at: new Date().toISOString(),
        image_base64: buffer.toString('base64'),
      },
    };
  };

  const server = http.createServer(async (req, res) => {
    const providedToken = req.headers['x-pensieve-capture-token'];
    if (!constantTimeTokenMatch(Array.isArray(providedToken) ? '' : providedToken, token)) {
      sendJson(res, 403, { ok: false, code: 'capture_forbidden', message: '内部截图请求未授权' });
      return;
    }

    if (req.method !== 'POST') {
      sendJson(res, 405, { ok: false, code: 'method_not_allowed', message: '仅支持 POST 请求' });
      return;
    }

    const reqUrl = new URL(req.url || '/', 'http://127.0.0.1');
    if (reqUrl.pathname !== '/internal/capture/window' && reqUrl.pathname !== '/internal/capture/svg') {
      sendJson(res, 404, { ok: false, code: 'not_found', message: '未知内部截图路径' });
      return;
    }

    if (inFlight) {
      sendJson(res, 429, { ok: false, code: 'capture_busy', message: '已有截图请求正在执行，请稍后重试' });
      return;
    }

    inFlight = true;
    try {
      const body = await readJsonBody(req, maxBodyBytes);
      const outcome = reqUrl.pathname === '/internal/capture/window'
        ? await handleWindowCapture(body)
        : await handleSvgRasterize(body);
      sendJson(res, outcome.status, outcome.payload);
    } catch (error) {
      const status = Number.isInteger(error?.statusCode)
        ? error.statusCode
        : error?.code === 'capture_timeout'
          ? 504
          : 500;
      const code = typeof error?.code === 'string' ? error.code : 'capture_error';
      const message = error && typeof error.message === 'string' && error.message
        ? error.message
        : '截图执行失败';
      sendJson(res, status, { ok: false, code, message });
    } finally {
      inFlight = false;
    }
  });

  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      server.removeListener('error', reject);
      resolve();
    });
  });
  if (typeof server.unref === 'function') server.unref();

  const address = server.address();
  const port = typeof address === 'object' && address ? address.port : 0;
  const url = `http://127.0.0.1:${port}`;

  const stop = async () => {
    if (closed) return;
    closed = true;
    ownedRasterizer.dispose();
    if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
    await new Promise(resolve => server.close(() => resolve()));
  };

  return { url, port, token, stop };
}

module.exports = {
  DEFAULT_MAX_BYTES,
  safeRouteFromUrl,
  validateSafeSvgMarkup,
  startCaptureBridge,
};
