'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { normalizeServerUrl, isLocalURL, sameAppURL } = require('../policy');
const { proxyLocalRequest, resolveBackendCommand } = require('../local-service');

test('server addresses retain deployment paths and default to HTTPS', () => {
  assert.equal(normalizeServerUrl(' example.com/pensieve '), 'https://example.com/pensieve/');
  assert.equal(new URL('api/health', normalizeServerUrl('http://127.0.0.1:8095/')).href, 'http://127.0.0.1:8095/api/health');
  assert.equal(new URL('api/health', normalizeServerUrl('https://example.com/pensieve/')).href, 'https://example.com/pensieve/api/health');
  for (const bad of ['', null, 'file:///tmp/x', 'javascript:alert(1)', 'https://user:secret@example.com', 'https://example.com/?token=x', 'https://example.com/#x']) {
    assert.throws(() => normalizeServerUrl(bad));
  }
});

test('navigation confines local app origin and remote origins', () => {
  assert.equal(isLocalURL('pensieve://app/write'), true);
  for (const bad of ['pensieve://other/', 'pensieve://app:80/', 'pensieve://user@app/', 'https://app/', 'file:///tmp/a']) assert.equal(isLocalURL(bad), false);
  assert.equal(sameAppURL('pensieve://other/', 'pensieve://app/'), false);
  assert.equal(sameAppURL('https://a.test/pensieve/write', 'https://a.test/pensieve/'), true);
  assert.equal(sameAppURL('https://b.test/', 'https://a.test/'), false);
});

test('private proxy rejects foreign origins without making requests', async t => {
  t.mock.method(global, 'fetch', () => { throw new Error('must not fetch'); });
  const service = { base: 'http://127.0.0.1:12345', token: 'secret' };
  assert.equal((await proxyLocalRequest(new Request('pensieve://other/api/me'), service)).status, 404);
  assert.equal((await proxyLocalRequest(new Request('pensieve://app/api/me', { headers: { Origin: 'https://evil.test' } }), service)).status, 403);
});

test('proxy preserves bodies/status/stream and strips renderer credentials', async t => {
  let sent;
  let controller;
  const stream = new ReadableStream({ start(value) { controller = value; value.enqueue(new TextEncoder().encode('event: ready\n\n')); } });
  t.mock.method(global, 'fetch', async (url, options) => {
    sent = { url, ...options };
    return new Response(stream, { status: 409, headers: { 'content-type': 'text/event-stream', 'set-cookie': 'secret=private' } });
  });
  const request = new Request('pensieve://app/api/draft?q=1', { method: 'POST', body: '{"body":"日记"}', headers: {
    'content-type': 'application/json', cookie: 'bad', authorization: 'bad', 'x-pensieve-desktop-token': 'bad', Origin: 'pensieve://app',
  } });
  const response = await proxyLocalRequest(request, { base: 'http://127.0.0.1:12345', token: 'private' });
  assert.equal(sent.url, 'http://127.0.0.1:12345/api/draft?q=1');
  assert.equal(sent.headers.get('cookie'), null);
  assert.equal(sent.headers.get('authorization'), null);
  assert.equal(sent.headers.get('x-pensieve-desktop-token'), 'private');
  assert.equal(Buffer.from(sent.body).toString(), '{"body":"日记"}');
  assert.equal(sent.redirect, 'error');
  assert.equal(response.status, 409);
  assert.equal(response.headers.get('set-cookie'), null);
  assert.match(response.headers.get('content-security-policy'), /script-src 'self'/);
  assert.match(response.headers.get('content-security-policy'), /font-src 'self' data:/);
  assert.match(response.headers.get('content-security-policy'), /img-src 'self' data: blob:/);
  assert.equal(new TextDecoder().decode((await response.body.getReader().read()).value), 'event: ready\n\n');
  controller.close();
});

test('proxy reports backend failure without exposing details', async t => {
  t.mock.method(global, 'fetch', async () => { throw new Error('sensitive detail'); });
  const response = await proxyLocalRequest(new Request('pensieve://app/api/me'), { base: 'http://127.0.0.1:1', token: 'secret' });
  assert.equal(response.status, 503);
  assert.doesNotMatch(await response.text(), /sensitive|secret/);
});

test('resolveBackendCommand auto-detects packaged Rust server and supports dev env switch', () => {
  const rustPackaged = resolveBackendCommand({
    root: '/repo',
    resources: '/app/Resources',
    appIsPackaged: true,
    platform: 'darwin',
    existsSync: target => target === '/app/Resources/backend/pensieve-server',
  });
  assert.equal(rustPackaged.runtime, 'rust');
  assert.equal(rustPackaged.command, '/app/Resources/backend/pensieve-server');
  assert.deepEqual(rustPackaged.args, ['--desktop-loopback']);
  assert.equal(rustPackaged.useCompiledBackend, true);

  const pythonPackaged = resolveBackendCommand({
    root: '/repo',
    resources: '/app/Resources',
    appIsPackaged: true,
    platform: 'darwin',
    existsSync: () => false,
  });
  assert.equal(pythonPackaged.runtime, 'python');
  assert.equal(pythonPackaged.command, '/app/Resources/backend/pensieve-backend');
  assert.deepEqual(pythonPackaged.args, []);
  assert.equal(pythonPackaged.useCompiledBackend, true);

  const rustDev = resolveBackendCommand({
    root: '/repo',
    resources: '/repo',
    appIsPackaged: false,
    env: { PENSIEVE_DESKTOP_BACKEND: 'rust' },
    platform: 'win32',
    existsSync: () => false,
  });
  assert.equal(rustDev.runtime, 'rust');
  assert.match(rustDev.command, /target[\\/]release[\\/]pensieve-server\.exe$/);
  assert.deepEqual(rustDev.args, ['--desktop-loopback']);

  const pythonDev = resolveBackendCommand({
    root: '/repo',
    resources: '/repo',
    appIsPackaged: false,
    env: {},
    platform: 'darwin',
    existsSync: () => false,
  });
  assert.equal(pythonDev.runtime, 'python');
  assert.deepEqual(pythonDev.args, ['-m', 'server.desktop']);
  assert.equal(pythonDev.useCompiledBackend, false);
});
