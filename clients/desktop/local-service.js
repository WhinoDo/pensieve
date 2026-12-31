'use strict';

const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');
const { isLocalURL } = require('./policy');

function resolveBackendCommand({
  root,
  resources,
  appIsPackaged = false,
  resourcePaths = null,
  env = process.env,
  platform = process.platform,
  existsSync = fs.existsSync,
}) {
  const rustExe = platform === 'win32' ? 'pensieve-server.exe' : 'pensieve-server';
  const pythonExe = platform === 'win32' ? 'pensieve-backend.exe' : 'pensieve-backend';

  if (resourcePaths?.backend || appIsPackaged) {
    const backendDir = resourcePaths?.backend || path.join(resources, 'backend');
    const rustBin = path.join(backendDir, rustExe);
    if (existsSync(rustBin)) {
      return {
        runtime: 'rust',
        command: rustBin,
        args: ['--desktop-loopback'],
        useCompiledBackend: true,
        backendDir,
      };
    }
    return {
      runtime: 'python',
      command: path.join(backendDir, pythonExe),
      args: [],
      useCompiledBackend: true,
      backendDir,
    };
  }

  const requested = String(env.PENSIEVE_DESKTOP_BACKEND || 'python').trim().toLowerCase();
  if (requested === 'rust') {
    const explicitBin = String(env.PENSIEVE_RUST_SERVER_BIN || '').trim();
    const rustBin = explicitBin || path.join(root, 'target', 'release', rustExe);
    return {
      runtime: 'rust',
      command: rustBin,
      args: ['--desktop-loopback'],
      useCompiledBackend: true,
      backendDir: path.dirname(rustBin),
    };
  }

  const pythonBin = env.PENSIEVE_PYTHON
    || path.join(root, '.venv', platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
  return {
    runtime: 'python',
    command: pythonBin,
    args: ['-m', 'server.desktop'],
    useCompiledBackend: false,
    backendDir: null,
  };
}

async function startLocalService({ app, onExit, modelEnv = {}, captureEnv = {}, resourcePaths = null }) {
  const root = path.resolve(__dirname, '../..');
  const resources = app.isPackaged ? process.resourcesPath : root;
  const data = path.join(app.getPath('userData'), 'local');
  fs.mkdirSync(data, { recursive: true, mode: 0o700 });
  const resolvedBackend = resolveBackendCommand({
    root,
    resources,
    appIsPackaged: app.isPackaged,
    resourcePaths,
  });
  const cliExe = process.platform === 'win32' ? 'pensieve-cli.exe' : 'pensieve-cli';
  const extraRustEnv = {};
  if (resolvedBackend.runtime === 'rust' && resolvedBackend.backendDir) {
    const bundledCli = path.join(resolvedBackend.backendDir, cliExe);
    if (fs.existsSync(bundledCli)) extraRustEnv.PENSIEVE_CLI_BIN = bundledCli;
    const bundledMcpHtml = path.join(resolvedBackend.backendDir, 'mcp-app', 'pensieve-app.html');
    if (fs.existsSync(bundledMcpHtml)) extraRustEnv.PENSIEVE_MCP_APP_HTML = bundledMcpHtml;
  }
  const child = spawn(resolvedBackend.command, resolvedBackend.args, {
    cwd: resolvedBackend.useCompiledBackend ? data : root, windowsHide: true, detached: process.platform !== 'win32',
    stdio: ['pipe', 'pipe', 'pipe'],
    env: {
      ...process.env,
      ...modelEnv,
      ...captureEnv,
      ...extraRustEnv,
      PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8',
      PENSIEVE_DATA_DIR: data, PENSIEVE_DB: path.join(data, 'pensieve.db'),
      PENSIEVE_FRONTEND_DIST: resourcePaths?.frontend || path.join(resources, app.isPackaged ? 'frontend' : 'frontend/dist'),
      PENSIEVE_SEED_DIR: resourcePaths?.seed || path.join(resources, 'seed'),
      PENSIEVE_AGENT_RUNTIME_DIR: resourcePaths?.agentRuntime || path.join(resources, 'agent-runtime'),
      PENSIEVE_NODE_BIN: process.execPath, ELECTRON_RUN_AS_NODE: '1',
      PENSIEVE_MAINTENANCE: '0', PENSIEVE_COOKIE_SECURE: '', PENSIEVE_TRUSTED_PROXIES: '',
    },
  });
  let stopping = false;
  let exited = false;
  const closed = new Promise(resolve => child.once('close', () => { exited = true; resolve(); }));
  child.stdin.on('error', () => {});
  child.stderr.on('data', chunk => process.stderr.write(chunk));
  const killTree = () => {
    if (!child.pid) return;
    if (process.platform === 'win32') {
      const killer = spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
      killer.on('error', () => child.kill());
    } else {
      try { process.kill(-child.pid, 'SIGKILL'); } catch { /* 已退出。 */ }
    }
  };
  const stop = async () => {
    stopping = true;
    if (exited) return;
    child.stdin.end();
    const timer = setTimeout(killTree, 15000);
    try { await closed; } finally { clearTimeout(timer); if (process.platform !== 'win32') killTree(); }
  };
  try {
    const connection = await new Promise((resolve, reject) => {
      const lines = readline.createInterface({ input: child.stdout });
      const timer = setTimeout(() => finish(new Error('本地服务启动超时')), 30000);
      const onError = () => finish(new Error('无法启动本地服务，请检查应用安装是否完整'));
      const onClose = () => finish(new Error('本地服务启动失败，请检查应用安装是否完整'));
      function finish(error, value) {
        clearTimeout(timer);
        child.removeListener('error', onError);
        child.removeListener('close', onClose);
        lines.close();
        if (error) reject(error); else resolve(value);
      }
      child.once('error', onError);
      child.once('close', onClose);
      lines.on('line', line => {
        try {
          const value = JSON.parse(line);
          if (Number.isInteger(value.port) && value.port > 0 && value.port < 65536 && /^[A-Za-z0-9_-]{43}$/.test(value.token)) finish(null, value);
        } catch { /* 诊断信息不作为握手数据。 */ }
      });
    });
    child.once('close', () => { if (!stopping) onExit(); });
    const base = `http://127.0.0.1:${connection.port}`;
    const deadline = Date.now() + 10000;
    while (!exited && Date.now() < deadline) {
      try {
        const response = await fetch(`${base}/api/health`, {
          headers: { 'x-pensieve-desktop-token': connection.token }, signal: AbortSignal.timeout(1000), redirect: 'error',
        });
        if (response.ok && (await response.json()).ok) return { base, token: connection.token, stop };
      } catch { /* 握手先于监听就绪，等待服务完成启动。 */ }
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error('本地服务未能完成启动');
  } catch (error) {
    await stop();
    throw error;
  }
}

async function proxyLocalRequest(request, service) {
  if (!isLocalURL(request.url)) return new Response('Not found', { status: 404 });
  const origin = request.headers.get('origin');
  if (origin && origin !== 'pensieve://app') return new Response('Forbidden', { status: 403 });
  const url = new URL(request.url);
  const headers = new Headers(request.headers);
  for (const name of ['host', 'cookie', 'authorization', 'origin', 'referer', 'connection', 'accept-encoding']) headers.delete(name);
  headers.set('x-pensieve-desktop-token', service.token);
  try {
    const response = await fetch(`${service.base}${url.pathname}${url.search}`, {
      method: request.method, headers, redirect: 'error', signal: request.signal,
      body: ['GET', 'HEAD'].includes(request.method) ? undefined : await request.arrayBuffer(),
    });
    const responseHeaders = new Headers(response.headers);
    for (const name of ['set-cookie', 'content-encoding', 'content-length']) responseHeaders.delete(name);
    if ((responseHeaders.get('content-type') || '').includes('text/event-stream')) {
      responseHeaders.set('cache-control', 'no-cache');
    }
    responseHeaders.set('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; frame-src 'none'; base-uri 'self'; frame-ancestors 'none'");
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers: responseHeaders });
  } catch {
    return new Response('本地服务暂时不可用，请重新启动应用；本地草稿会保留。', { status: 503 });
  }
}

module.exports = { startLocalService, proxyLocalRequest, resolveBackendCommand };
