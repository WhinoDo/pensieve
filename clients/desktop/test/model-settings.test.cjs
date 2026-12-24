'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const { validateModelConfig, loadModelConfig, saveModelConfig, testModelConnection } = require('../model-settings');

const config = { baseUrl: 'https://model.example/v1', model: 'test-model', apiKey: 'synthetic-test-key' };
const providerSecret = 'PRIVATE_PROVIDER_RESPONSE';

function fakeStorage() {
  const secrets = new Map();
  return {
    isAsyncEncryptionAvailable: async () => true,
    encryptStringAsync: async value => {
      const encrypted = Buffer.from(`opaque-ciphertext-${secrets.size}`);
      secrets.set(encrypted.toString('hex'), value);
      return encrypted;
    },
    decryptStringAsync: async value => {
      assert.ok(secrets.has(value.toString('hex')));
      return { result: secrets.get(value.toString('hex')) };
    },
  };
}

async function temporaryConfig(t) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'pensieve-model-test-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  return path.join(directory, 'settings', 'model.json');
}

async function localServer(t, handler) {
  const server = http.createServer(handler);
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  t.after(() => new Promise(resolve => {
    server.close(resolve);
    server.closeAllConnections();
  }));
  return `http://127.0.0.1:${server.address().port}`;
}

function redacted(error, expected) {
  assert.match(error.message, expected);
  assert.doesNotMatch(error.message, new RegExp(`${config.apiKey}|${providerSecret}`));
  return true;
}

test('model settings normalize values and only reuse a key for the same endpoint', () => {
  assert.deepEqual(validateModelConfig({
    baseUrl: ` ${config.baseUrl}/// `, model: ' test-model ', apiKey: ` ${config.apiKey} `,
  }), config);
  assert.deepEqual(validateModelConfig({ ...config, model: 'other-model', apiKey: '' }, config),
    { ...config, model: 'other-model' });
  assert.throws(() => validateModelConfig({ ...config, baseUrl: 'https://other.example/v1', apiKey: '' }, config),
    /重新输入密钥/);
  const changed = { ...config, baseUrl: 'https://other.example/v1', apiKey: 'replacement-test-key' };
  assert.deepEqual(validateModelConfig(changed, config), changed);
  assert.equal(validateModelConfig({ ...config, baseUrl: 'http://127.0.0.1:12345/v1' }).baseUrl,
    'http://127.0.0.1:12345/v1');
});

test('model settings reject malformed addresses, missing values and control characters', () => {
  for (const baseUrl of ['', 'model.example', 'file:///tmp/model', 'https://name:password@example.com',
    'https://example.com/v1?key=secret', 'https://example.com/#secret', `https://example.com/${'x'.repeat(2048)}`]) {
    assert.throws(() => validateModelConfig({ ...config, baseUrl }));
  }
  for (const model of ['', 'x'.repeat(257), 'model\nsuffix', 'model\u007f']) {
    assert.throws(() => validateModelConfig({ ...config, model }));
  }
  for (const apiKey of ['', 'x'.repeat(4097), 'two words', 'key\nsuffix', 'key\u007f']) {
    assert.throws(() => validateModelConfig({ ...config, apiKey }));
  }
  for (const value of [null, undefined, 'config', 1, {}]) assert.throws(() => validateModelConfig(value));
});

test('saved credentials use system encryption and replace the config with private permissions', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  await saveModelConfig(file, config, storage);
  const serialized = await fs.readFile(file, 'utf8');
  assert.doesNotMatch(serialized, new RegExp(config.apiKey));
  assert.deepEqual(Object.keys(JSON.parse(serialized)).sort(), ['baseUrl', 'encryptedKey', 'model']);
  assert.deepEqual(await loadModelConfig(file, storage, {}), { ...config, source: 'saved' });
  if (process.platform !== 'win32') {
    assert.equal((await fs.stat(file)).mode & 0o777, 0o600);
    assert.equal((await fs.stat(path.dirname(file))).mode & 0o777, 0o700);
    await fs.chmod(file, 0o644);
  }
  await fs.writeFile(`${file}.tmp`, 'unrelated leftover', { mode: 0o644 });
  const replacement = { ...config, model: 'next-model', apiKey: 'replacement-test-key' };
  await saveModelConfig(file, replacement, storage);
  assert.deepEqual(await loadModelConfig(file, storage, {}), { ...replacement, source: 'saved' });
  if (process.platform !== 'win32') assert.equal((await fs.stat(file)).mode & 0o777, 0o600);
  assert.equal(await fs.readFile(`${file}.tmp`, 'utf8'), 'unrelated leftover');
  assert.deepEqual((await fs.readdir(path.dirname(file))).sort(), ['model.json', 'model.json.tmp']);
});

test('missing settings use explicit environment values with legacy fallback and no credential file', async t => {
  const file = await temporaryConfig(t);
  const storage = { decryptStringAsync: () => { throw new Error('must not decrypt'); } };
  const primary = { PENSIEVE_LLM_BASE_URL: config.baseUrl, PENSIEVE_LLM_MODEL: config.model, PENSIEVE_LLM_API_KEY: config.apiKey,
    LLM_BASE_URL: 'legacy', LLM_MODEL: 'legacy', LLM_API_KEY: 'legacy' };
  assert.deepEqual(await loadModelConfig(file, storage, primary), { ...config, source: 'environment' });
  const inherited = await loadModelConfig(file, storage, { ...primary, PENSIEVE_LLM_BASE_URL: ` ${config.baseUrl}/ ` });
  assert.deepEqual(validateModelConfig({ ...inherited, apiKey: '' }, inherited), config);
  assert.deepEqual(await loadModelConfig(file, storage, {
    LLM_BASE_URL: config.baseUrl, LLM_MODEL: config.model, LLM_API_KEY: config.apiKey,
  }), { ...config, source: 'environment' });
  assert.deepEqual(await loadModelConfig(file, storage, {}),
    { baseUrl: '', model: 'glm-5.3-flash', apiKey: '', source: 'environment' });
  await assert.rejects(fs.stat(file), { code: 'ENOENT' });
});

test('encryption failures never replace previous saved settings or expose key details', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  await saveModelConfig(file, config, storage);
  const before = await fs.readFile(file);
  for (const unavailable of [
    { ...storage, isAsyncEncryptionAvailable: async () => false },
    { ...storage, encryptStringAsync: async () => { throw new Error(config.apiKey); } },
  ]) {
    await assert.rejects(saveModelConfig(file, { ...config, model: 'replacement' }, unavailable),
      error => redacted(error, /加密/));
    assert.deepEqual(await fs.readFile(file), before);
    assert.deepEqual(await fs.readdir(path.dirname(file)), ['model.json']);
  }
});

test('a failed atomic replacement preserves the old config and cleans its temporary file', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  await saveModelConfig(file, config, storage);
  const before = await fs.readFile(file);
  t.mock.method(fs, 'rename', async () => { throw Object.assign(new Error('rename denied'), { code: 'EACCES' }); });
  await assert.rejects(saveModelConfig(file, { ...config, apiKey: 'replacement-test-key' }, storage), { code: 'EACCES' });
  assert.deepEqual(await fs.readFile(file), before);
  assert.deepEqual(await fs.readdir(path.dirname(file)), ['model.json']);
});

test('corrupt or undecryptable saved settings report an error instead of silently using environment keys', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  await saveModelConfig(file, config, storage);
  const failingStorage = { decryptStringAsync: async () => { throw new Error(config.apiKey); } };
  const environment = { PENSIEVE_LLM_API_KEY: 'fallback-must-not-be-used' };
  await assert.rejects(loadModelConfig(file, failingStorage, environment), error => redacted(error, /解密/));
  await fs.writeFile(file, '{invalid json');
  await assert.rejects(loadModelConfig(file, storage, environment), /无法读取/);
  await fs.writeFile(file, '{"encryptedKey":42}');
  await assert.rejects(loadModelConfig(file, storage, environment), /解密/);
});

test('local startup passes saved model values or disables both environment aliases after decryption failure', async () => {
  const mainFile = path.join(__dirname, '../main.js');
  const source = await fs.readFile(mainFile, 'utf8');
  for (const decryptFails of [false, true]) {
    let loads = 0;
    let starts = 0;
    let modelEnv;
    const service = { stop: async () => {} };
    const electron = {
      app: { requestSingleInstanceLock: () => false, quit() {}, getPath: () => '/synthetic-profile' },
      protocol: { registerSchemesAsPrivileged() {} }, ipcMain: { handle() {}, on() {} }, safeStorage: {},
    };
    const getLocalService = vm.runInNewContext(`${source}\ngetLocalService;`, {
      __dirname: path.dirname(mainFile), process: { env: {}, platform: process.platform },
      require: name => {
        if (name === 'electron') return electron;
        if (name === './model-settings') return { loadModelConfig: async () => {
          loads += 1;
          if (decryptFails) throw new Error('credential store locked');
          return config;
        } };
        if (name === './local-service') return { startLocalService: async options => {
          starts += 1;
          modelEnv = options.modelEnv;
          return service;
        } };
        return name.startsWith('.') ? require(path.resolve(path.dirname(mainFile), name)) : require(name);
      },
    }, { filename: mainFile });
    assert.deepEqual(await Promise.all([getLocalService(), getLocalService()]), [service, service]);
    assert.equal(await getLocalService(), service);
    assert.equal(loads, 1);
    assert.equal(starts, 1);
    assert.deepEqual({ ...modelEnv }, decryptFails
      ? {
          PENSIEVE_LLM_BASE_URL: '', PENSIEVE_LLM_API_KEY: '', PENSIEVE_LLM_MODEL: '',
          LLM_BASE_URL: '', LLM_API_KEY: '', LLM_MODEL: '',
          PENSIEVE_DECISION_BASE_URL: '', PENSIEVE_DECISION_MODEL: '', PENSIEVE_DECISION_API_KEY: '',
          PENSIEVE_DEEP_LLM_BASE_URL: '', PENSIEVE_DEEP_LLM_MODEL: '', PENSIEVE_DEEP_LLM_API_KEY: '',
        }
      : {
          PENSIEVE_LLM_BASE_URL: config.baseUrl, PENSIEVE_LLM_API_KEY: config.apiKey, PENSIEVE_LLM_MODEL: config.model,
          PENSIEVE_DECISION_BASE_URL: '', PENSIEVE_DECISION_MODEL: '', PENSIEVE_DECISION_API_KEY: '',
          PENSIEVE_DEEP_LLM_BASE_URL: '', PENSIEVE_DEEP_LLM_MODEL: '', PENSIEVE_DEEP_LLM_API_KEY: '',
        });
  }
});

test('connection check authenticates a synthetic bounded request and accepts a chat response', async t => {
  let received;
  const baseUrl = await localServer(t, async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received = { method: request.method, url: request.url, headers: request.headers,
      body: JSON.parse(Buffer.concat(chunks).toString()) };
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: providerSecret } }] }));
  });
  assert.equal(await testModelConnection({ ...config, baseUrl: `${baseUrl}/v1` }), undefined);
  assert.equal(received.method, 'POST');
  assert.equal(received.url, '/v1/chat/completions');
  assert.equal(received.headers.authorization, `Bearer ${config.apiKey}`);
  assert.equal(received.headers['content-type'], 'application/json');
  assert.deepEqual(received.body, { model: config.model, messages: [{ role: 'user', content: 'Reply with OK.' }],
    max_tokens: 16, stream: false });
});

test('HTTP authentication and server failures never display provider response bodies', async t => {
  const baseUrl = await localServer(t, (request, response) => {
    response.writeHead(Number(request.url.split('/')[1]), { 'content-type': 'text/plain' });
    response.end(`${providerSecret} ${config.apiKey}`);
  });
  for (const status of [401, 403, 404, 500]) {
    await assert.rejects(testModelConnection({ ...config, baseUrl: `${baseUrl}/${status}` }),
      error => redacted(error, status === 401 || status === 403 ? /认证失败/ : new RegExp(`HTTP ${status}`)));
  }
});

test('redirects are rejected before credentials can reach the redirect target', async t => {
  let followed = 0;
  const destination = await localServer(t, (request, response) => {
    followed += 1;
    response.end('{}');
  });
  const baseUrl = await localServer(t, (request, response) => {
    response.writeHead(307, { location: `${destination}/capture?secret=${config.apiKey}` });
    response.end(providerSecret);
  });
  await assert.rejects(testModelConnection({ ...config, baseUrl }), error => redacted(error, /连接失败/));
  assert.equal(followed, 0);
});

test('network failures and aborted requests use a redacted connection error', async t => {
  const baseUrl = await localServer(t, request => request.socket.destroy());
  await assert.rejects(testModelConnection({ ...config, baseUrl }), error => redacted(error, /连接失败/));
  t.mock.method(AbortSignal, 'timeout', milliseconds => {
    assert.equal(milliseconds, 15000);
    return AbortSignal.abort(new Error(`${config.apiKey} ${providerSecret}`));
  });
  await assert.rejects(testModelConnection({ ...config, baseUrl }), error => redacted(error, /连接失败/));
});

test('HTTP 200 alone is insufficient without a nonempty chat choices array and message object', async t => {
  const bodies = [providerSecret, '{}', 'null', '{"choices":[]}', '{"choices":{}}',
    '{"choices":[null]}', '{"choices":[{"message":null}]}', '{"choices":[{"message":"text"}]}',
    '{"choices":[{"message":[]}]}'];
  const baseUrl = await localServer(t, (request, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(bodies[Number(request.url.split('/')[1])]);
  });
  for (let index = 0; index < bodies.length; index += 1) {
    await assert.rejects(testModelConnection({ ...config, baseUrl: `${baseUrl}/${index}` }),
      error => redacted(error, /有效的对话结果/));
  }
});

test('connection check limits streamed response bytes rather than trusting Content-Length or character count', async t => {
  const oversized = JSON.stringify({ choices: [{ message: { content: '啊'.repeat(400000) } }] });
  assert.ok(oversized.length < 1024 * 1024);
  assert.ok(Buffer.byteLength(oversized) > 1024 * 1024);
  const baseUrl = await localServer(t, (request, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.write(oversized.slice(0, 200000));
    response.end(oversized.slice(200000));
  });
  await assert.rejects(testModelConnection({ ...config, baseUrl }), error => redacted(error, /有效的对话结果/));
});

test('dual-port SGLang settings validate, persist, forward env, and probe /v1/decisions', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  const dual = {
    baseUrl: 'http://127.0.0.1:30000/v1',
    model: 'Qwen4-35B-A3B',
    apiKey: 'EMPTY',
    decisionBaseUrl: 'http://127.0.0.1:30001/',
    decisionModel: '',
  };
  const normalized = validateModelConfig(dual);
  assert.deepEqual(normalized, {
    baseUrl: 'http://127.0.0.1:30000/v1',
    model: 'Qwen4-35B-A3B',
    apiKey: 'EMPTY',
    decisionBaseUrl: 'http://127.0.0.1:30001',
    decisionModel: 'Qwen/Qwen3-0.6B',
  });
  assert.throws(() => validateModelConfig({ ...dual, decisionBaseUrl: 'ftp://127.0.0.1:30001' }), /决策端点地址/);
  assert.equal(validateModelConfig({ ...dual, decisionBaseUrl: 'http://127.0.0.1:30001/v1/' }).decisionBaseUrl, 'http://127.0.0.1:30001');

  await saveModelConfig(file, dual, storage);
  const loaded = await loadModelConfig(file, storage, {});
  assert.deepEqual(loaded, { ...normalized, source: 'saved' });

  // 环境变量回退同样支持双端口配置
  const emptyFile = await temporaryConfig(t);
  const fromEnv = await loadModelConfig(emptyFile, storage, {
    PENSIEVE_LLM_BASE_URL: 'http://127.0.0.1:30000/v1/',
    PENSIEVE_LLM_MODEL: 'Qwen4-35B-A3B',
    PENSIEVE_LLM_API_KEY: 'EMPTY',
    PENSIEVE_DECISION_BASE_URL: 'http://127.0.0.1:30001/',
    PENSIEVE_DECISION_MODEL: 'Qwen/Qwen3-0.6B',
  });
  assert.deepEqual(fromEnv, { ...normalized, source: 'environment' });

  // 双端口连接测试同时探测 :30000 /chat/completions 与 :30001 /v1/decisions，且未配置决策密钥时绝不把主模型 apiKey 发往决策端点
  let chatHit = false;
  let decisionHit = false;
  let decisionAuthHeader = 'UNSET';
  const chatBase = await localServer(t, (_req, res) => {
    chatHit = true;
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'OK' } }] }));
  });
  const decisionBase = await localServer(t, async (req, res) => {
    assert.equal(req.url, '/v1/decisions');
    decisionAuthHeader = req.headers.authorization;
    decisionHit = true;
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ decisions: [{ name: 'ok', value: 'yes', label_mass: 0.99 }] }));
  });
  await testModelConnection({
    baseUrl: `${chatBase}/v1`,
    model: 'Qwen4-35B-A3B',
    apiKey: 'sk-cloud-main-secret',
    decisionBaseUrl: decisionBase,
    decisionModel: 'Qwen/Qwen3-0.6B',
  });
  assert.equal(chatHit, true);
  assert.equal(decisionHit, true);
  assert.equal(decisionAuthHeader, undefined);

  await testModelConnection({
    baseUrl: `${chatBase}/v1`,
    model: 'Qwen4-35B-A3B',
    apiKey: 'sk-cloud-main-secret',
    decisionBaseUrl: decisionBase,
    decisionModel: 'Qwen/Qwen3-0.6B',
    decisionApiKey: 'sk-decision-only-key',
  });
  assert.equal(decisionAuthHeader, 'Bearer sk-decision-only-key');

  // 决策端点异常时拒绝并隐藏原始响应体
  const brokenDecision = await localServer(t, (_req, res) => {
    res.writeHead(502, { 'content-type': 'text/plain' });
    res.end(`${providerSecret} ${config.apiKey}`);
  });
  await assert.rejects(
    testModelConnection({
      baseUrl: `${chatBase}/v1`,
      model: 'Qwen4-35B-A3B',
      apiKey: config.apiKey,
      decisionBaseUrl: brokenDecision,
      decisionModel: 'Qwen/Qwen3-0.6B',
    }),
    error => redacted(error, /决策端点返回 HTTP 502/),
  );
});

test('decision gateway auth stays isolated from main apiKey and matches PENSIEVE_DECISION_API_KEY', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  const authedDecisionConfig = {
    baseUrl: 'https://api.deepseek.com/v1',
    model: 'deepseek-chat',
    apiKey: 'sk-cloud-main-secret',
    decisionBaseUrl: 'http://127.0.0.1:30001/',
    decisionModel: 'Qwen/Qwen3-0.6B',
    decisionApiKey: 'sk-decision-only-key',
  };

  // 独立决策密钥加密落盘、支持同址留空复用、换址自动清空且可由环境变量读取
  await saveModelConfig(file, authedDecisionConfig, storage);
  const rawSaved = JSON.parse(await fs.readFile(file, 'utf8'));
  assert.ok(rawSaved.encryptedDecisionKey && !rawSaved.decisionApiKey);
  assert.doesNotMatch(JSON.stringify(rawSaved), /sk-decision-only-key/);
  const loaded = await loadModelConfig(file, storage, {});
  assert.equal(loaded.decisionApiKey, 'sk-decision-only-key');
  assert.equal(
    validateModelConfig({ ...authedDecisionConfig, decisionApiKey: '' }, loaded).decisionApiKey,
    'sk-decision-only-key',
  );
  assert.equal(
    validateModelConfig(
      { ...authedDecisionConfig, decisionBaseUrl: 'http://127.0.0.1:30002', decisionApiKey: '' },
      loaded,
    ).decisionApiKey,
    undefined,
  );
  assert.throws(
    () => validateModelConfig({ ...authedDecisionConfig, decisionApiKey: 'bad key with space' }),
    /决策端点 API 密钥/,
  );

  const envFile = await temporaryConfig(t);
  const loadedFromEnv = await loadModelConfig(envFile, storage, {
    PENSIEVE_LLM_BASE_URL: 'http://127.0.0.1:30000/v1',
    PENSIEVE_LLM_MODEL: 'Qwen4-35B-A3B',
    PENSIEVE_LLM_API_KEY: 'EMPTY',
    PENSIEVE_DECISION_BASE_URL: 'http://127.0.0.1:30001/',
    PENSIEVE_DECISION_MODEL: 'Qwen/Qwen3-0.6B',
    PENSIEVE_DECISION_API_KEY: 'sk-decision-env-key',
  });
  assert.equal(loadedFromEnv.decisionApiKey, 'sk-decision-env-key');

  // testModelConnection 测试连接：未配 decisionApiKey 不泄露云端主 apiKey，显式配置时发 Bearer decisionApiKey
  const seenRequests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    seenRequests.push({ url: String(url), headers: init?.headers || {} });
    const isDecision = String(url).endsWith('/v1/decisions');
    const body = isDecision
      ? JSON.stringify({ decisions: [{ name: 'ok', value: 'yes', label_mass: 0.99 }] })
      : JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'OK' } }] });
    return new Response(body, { status: 200, headers: { 'content-type': 'application/json' } });
  });

  await testModelConnection({
    baseUrl: 'https://api.deepseek.com/v1',
    model: 'deepseek-chat',
    apiKey: 'sk-cloud-main-secret',
    decisionBaseUrl: 'http://127.0.0.1:30001',
    decisionModel: 'Qwen/Qwen3-0.6B',
  });
  assert.equal(seenRequests[0].headers.authorization, 'Bearer sk-cloud-main-secret');
  assert.equal(seenRequests[1].url, 'http://127.0.0.1:30001/v1/decisions');
  assert.equal(seenRequests[1].headers.authorization, undefined);

  await testModelConnection(authedDecisionConfig);
  assert.equal(seenRequests[2].headers.authorization, 'Bearer sk-cloud-main-secret');
  assert.equal(seenRequests[3].url, 'http://127.0.0.1:30001/v1/decisions');
  assert.equal(seenRequests[3].headers.authorization, 'Bearer sk-decision-only-key');

  // main.js 启动本地后端时将 decisionApiKey 透传为 PENSIEVE_DECISION_API_KEY（未配置时为空字符串）
  const mainFile = path.join(__dirname, '../main.js');
  const mainSource = await fs.readFile(mainFile, 'utf8');
  for (const cfg of [loaded, { ...loaded, decisionApiKey: undefined }]) {
    let capturedModelEnv;
    const electronStub = {
      app: { requestSingleInstanceLock: () => false, quit() {}, getPath: () => '/synthetic-profile' },
      protocol: { registerSchemesAsPrivileged() {} }, ipcMain: { handle() {}, on() {} }, safeStorage: {},
    };
    const getLocalServiceFn = vm.runInNewContext(`${mainSource}\ngetLocalService;`, {
      __dirname: path.dirname(mainFile), process: { env: {}, platform: process.platform },
      require: name => {
        if (name === 'electron') return electronStub;
        if (name === './model-settings') return { loadModelConfig: async () => cfg };
        if (name === './capture-bridge') return { startCaptureBridge: async () => ({ url: 'http://127.0.0.1:45678', token: 'stub', stop: async () => {} }) };
        if (name === './local-service') return { startLocalService: async options => {
          capturedModelEnv = options.modelEnv;
          return { stop: async () => {} };
        } };
        return name.startsWith('.') ? require(path.resolve(path.dirname(mainFile), name)) : require(name);
      },
    }, { filename: mainFile });
    await getLocalServiceFn();
    assert.equal(capturedModelEnv.PENSIEVE_DECISION_API_KEY, cfg.decisionApiKey || '');
    assert.equal(capturedModelEnv.PENSIEVE_LLM_API_KEY, 'sk-cloud-main-secret');
  }
});

test('optional third external deep LLM API encrypts key independently, rejects url-change reuse, and tests connectivity', async t => {
  const file = await temporaryConfig(t);
  const storage = fakeStorage();
  const triple = {
    baseUrl: 'http://127.0.0.1:30000/v1',
    model: 'Qwen/Qwen3-4B-FP8',
    apiKey: 'EMPTY',
    decisionBaseUrl: 'http://127.0.0.1:30001',
    decisionModel: 'Qwen/Qwen3-0.6B',
    deepBaseUrl: 'https://api.example.com/v1/',
    deepModel: 'deepseek-reasoner',
    deepApiKey: 'sk-deep-secret-999',
  };
  const normalized = validateModelConfig(triple);
  assert.equal(normalized.deepBaseUrl, 'https://api.example.com/v1');
  assert.equal(normalized.deepModel, 'deepseek-reasoner');
  assert.equal(normalized.deepApiKey, 'sk-deep-secret-999');

  // 更改广域 API 地址时禁止复用旧密钥
  assert.throws(
    () => validateModelConfig({ ...triple, deepBaseUrl: 'https://other.example.com/v1', deepApiKey: '' }, normalized),
    /重新输入其 API 密钥/,
  );
  // 同地址留空保留原密钥
  assert.equal(
    validateModelConfig({ ...triple, deepApiKey: '' }, normalized).deepApiKey,
    'sk-deep-secret-999',
  );

  await saveModelConfig(file, triple, storage);
  const rawSaved = JSON.parse(await fs.readFile(file, 'utf8'));
  assert.ok(rawSaved.encryptedDeepKey && !rawSaved.deepApiKey);
  const loaded = await loadModelConfig(file, storage, {});
  assert.deepEqual(loaded, { ...normalized, source: 'saved' });

  // 环境变量回退支持三端点
  const emptyFile = await temporaryConfig(t);
  const fromEnv = await loadModelConfig(emptyFile, storage, {
    PENSIEVE_LLM_BASE_URL: 'http://127.0.0.1:30000/v1',
    PENSIEVE_LLM_MODEL: 'Qwen/Qwen3-4B-FP8',
    PENSIEVE_LLM_API_KEY: 'EMPTY',
    PENSIEVE_DECISION_BASE_URL: 'http://127.0.0.1:30001',
    PENSIEVE_DECISION_MODEL: 'Qwen/Qwen3-0.6B',
    PENSIEVE_DEEP_LLM_BASE_URL: 'https://api.example.com/v1/',
    PENSIEVE_DEEP_LLM_MODEL: 'deepseek-reasoner',
    PENSIEVE_DEEP_LLM_API_KEY: 'sk-deep-secret-999',
  });
  assert.deepEqual(fromEnv, { ...normalized, source: 'environment' });

  // 连通性测试同时验证第三端点并隐藏上游敏感响应
  let deepHit = false;
  const chatBase = await localServer(t, (_req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'OK' } }] }));
  });
  const deepBase = await localServer(t, (req, res) => {
    assert.equal(req.headers.authorization, 'Bearer sk-deep-secret-999');
    deepHit = true;
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'OK' } }] }));
  });
  await testModelConnection({
    baseUrl: `${chatBase}/v1`,
    model: 'Qwen/Qwen3-4B-FP8',
    apiKey: 'EMPTY',
    deepBaseUrl: `${deepBase}/v1`,
    deepModel: 'deepseek-reasoner',
    deepApiKey: 'sk-deep-secret-999',
  });
  assert.equal(deepHit, true);
});

test('model settings UI exposes three CSP-safe runtime mode presets and curated provider catalog', async () => {
  const {
    PROVIDER_PRESET_GROUPS,
    PROVIDER_PRESETS,
    findProviderPresetById,
    matchProviderPresetByUrl,
  } = require('../provider-presets');
  const html = await fs.readFile(path.join(__dirname, '../model-settings.html'), 'utf8');
  const script = await fs.readFile(path.join(__dirname, '../model-settings-window.js'), 'utf8');
  assert.match(html, /id="preset-local"/);
  assert.match(html, /id="preset-hybrid"/);
  assert.match(html, /id="preset-cloud"/);
  assert.match(html, /id="provider-preset"/);
  assert.match(html, /id="decision-api-key"/);
  assert.match(html, /id="deep-provider-preset"/);
  assert.match(html, /id="close-window"/);
  assert.match(html, /id="cancel"/);
  assert.match(html, /src="provider-presets\.js"/);
  assert.doesNotMatch(html, /\son(click|change|input|submit)=/i);
  assert.doesNotMatch(html, /border-radius:\s*[1-9]/i);
  assert.match(script, /applyPreset/);
  assert.match(script, /inferPreset/);
  assert.match(script, /applyProviderPreset/);
  assert.match(script, /closeModelSettings/);

  // 校验全部厂商预设合法、ID 唯一、且能通过 validateModelConfig 严格校验
  assert.ok(PROVIDER_PRESET_GROUPS.length >= 3);
  assert.ok(PROVIDER_PRESETS.length >= 14);
  const ids = new Set();
  for (const preset of PROVIDER_PRESETS) {
    assert.ok(!ids.has(preset.id), `duplicate preset id: ${preset.id}`);
    ids.add(preset.id);
    assert.equal(findProviderPresetById(preset.id)?.id, preset.id);
    assert.ok(preset.defaultModel && preset.models.includes(preset.defaultModel));
    if (preset.category === 'cloud') {
      assert.ok(preset.baseUrl.startsWith('https://'), `${preset.id} must use HTTPS`);
    }
    const validated = validateModelConfig({
      baseUrl: preset.baseUrl,
      model: preset.defaultModel,
      apiKey: preset.defaultApiKey || 'sk-synthetic-test-key',
      decisionBaseUrl: preset.decisionBaseUrl || '',
      decisionModel: preset.decisionModel || '',
    });
    assert.equal(validated.baseUrl, preset.baseUrl);
    assert.equal(validated.model, preset.defaultModel);
  }

  // 反向 URL 匹配覆盖主要云厂商（含非 /v1 路径与省略 /v1 写法）及本机网关
  assert.equal(matchProviderPresetByUrl('https://api.deepseek.com/v1')?.id, 'deepseek');
  assert.equal(matchProviderPresetByUrl('https://api.deepseek.com')?.id, 'deepseek');
  assert.equal(matchProviderPresetByUrl('https://dashscope.aliyuncs.com/compatible-mode/v1/')?.id, 'dashscope');
  assert.equal(matchProviderPresetByUrl('https://ark.cn-beijing.volces.com/api/v3')?.id, 'volcengine-ark');
  assert.equal(matchProviderPresetByUrl('https://open.bigmodel.cn/api/paas/v4')?.id, 'zhipu');
  assert.equal(matchProviderPresetByUrl('https://generativelanguage.googleapis.com/v1beta/openai')?.id, 'gemini');
  assert.equal(matchProviderPresetByUrl('http://127.0.0.1:11434/v1')?.id, 'ollama');
  assert.equal(matchProviderPresetByUrl('https://custom.example.com/v1'), null);
});
