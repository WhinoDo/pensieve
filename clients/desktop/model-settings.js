'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');
const { randomUUID } = require('node:crypto');

function validateEndpointUrl(raw, label) {
  const normalized = typeof raw === 'string' ? raw.trim().replace(/\/+$/, '') : '';
  let url;
  try { url = new URL(normalized); } catch { throw new Error(`请输入完整的 HTTP 或 HTTPS ${label}`); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash || normalized.length > 2048) {
    throw new Error(`${label}不能包含账号、查询参数或片段`);
  }
  return normalized;
}

function validateModelConfig(value, previous = {}) {
  if (!value || typeof value !== 'object') throw new Error('请填写模型设置');
  const baseUrl = validateEndpointUrl(value.baseUrl, 'API 地址');
  const model = typeof value.model === 'string' ? value.model.trim() : '';
  const enteredKey = typeof value.apiKey === 'string' ? value.apiKey.trim() : '';
  if (!model || model.length > 256 || /[\x00-\x1f\x7f]/.test(model)) throw new Error('请输入有效的模型名称');
  // Never reuse a stored credential at a newly entered endpoint.
  if (!enteredKey && previous.apiKey && baseUrl !== previous.baseUrl) throw new Error('更改 API 地址时，请重新输入密钥');
  const apiKey = enteredKey || previous.apiKey || '';
  if (!apiKey || apiKey.length > 4096 || /[\x00-\x20\x7f]/.test(apiKey)) throw new Error('请输入有效的 API 密钥');
  const result = { baseUrl, model, apiKey };
  const rawDecisionUrl = typeof value.decisionBaseUrl === 'string' ? value.decisionBaseUrl.trim() : '';
  if (rawDecisionUrl) {
    const decisionBaseUrl = validateEndpointUrl(rawDecisionUrl, '决策端点地址').replace(/\/v1$/i, '');
    const rawDecisionModel = typeof value.decisionModel === 'string' ? value.decisionModel.trim() : '';
    const decisionModel = rawDecisionModel || 'Qwen/Qwen3-0.6B';
    if (decisionModel.length > 256 || /[\x00-\x1f\x7f]/.test(decisionModel)) throw new Error('请输入有效的决策模型名称');
    const enteredDecisionKey = typeof value.decisionApiKey === 'string' ? value.decisionApiKey.trim() : '';
    if (enteredDecisionKey && (enteredDecisionKey.length > 4096 || /[\x00-\x20\x7f]/.test(enteredDecisionKey))) {
      throw new Error('请输入有效的决策端点 API 密钥');
    }
    // 决策端点默认可无鉴权（如本地 SGLang :30001）；更改决策端点地址时绝不把旧端点密钥带到新地址。
    const decisionApiKey = enteredDecisionKey
      || (previous.decisionApiKey && decisionBaseUrl === previous.decisionBaseUrl ? previous.decisionApiKey : '');
    result.decisionBaseUrl = decisionBaseUrl;
    result.decisionModel = decisionModel;
    if (decisionApiKey) result.decisionApiKey = decisionApiKey;
  }
  const rawDeepUrl = typeof value.deepBaseUrl === 'string' ? value.deepBaseUrl.trim() : '';
  if (rawDeepUrl) {
    const deepBaseUrl = validateEndpointUrl(rawDeepUrl, '广域大模型 API 地址');
    const deepModel = typeof value.deepModel === 'string' ? value.deepModel.trim() : '';
    const enteredDeepKey = typeof value.deepApiKey === 'string' ? value.deepApiKey.trim() : '';
    if (!deepModel || deepModel.length > 256 || /[\x00-\x1f\x7f]/.test(deepModel)) throw new Error('请输入有效的广域大模型名称');
    if (!enteredDeepKey && previous.deepApiKey && deepBaseUrl !== previous.deepBaseUrl) {
      throw new Error('更改广域大模型地址时，请重新输入其 API 密钥');
    }
    const deepApiKey = enteredDeepKey || previous.deepApiKey || '';
    if (!deepApiKey || deepApiKey.length > 4096 || /[\x00-\x20\x7f]/.test(deepApiKey)) {
      throw new Error('请输入有效的广域大模型 API 密钥');
    }
    result.deepBaseUrl = deepBaseUrl;
    result.deepModel = deepModel;
    result.deepApiKey = deepApiKey;
  }
  return result;
}

async function loadModelConfig(file, safeStorage, env = process.env) {
  let stored;
  try { stored = JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) {
    if (error.code !== 'ENOENT') throw new Error('模型设置无法读取，请重新填写并保存');
    const decisionBaseUrl = (env.PENSIEVE_DECISION_BASE_URL || '').trim().replace(/\/+$/, '').replace(/\/v1$/i, '');
    const decisionModel = (env.PENSIEVE_DECISION_MODEL || '').trim();
    const decisionApiKey = (env.PENSIEVE_DECISION_API_KEY || '').trim();
    const deepBaseUrl = (env.PENSIEVE_DEEP_LLM_BASE_URL || '').trim().replace(/\/+$/, '');
    const deepModel = (env.PENSIEVE_DEEP_LLM_MODEL || '').trim();
    const deepApiKey = (env.PENSIEVE_DEEP_LLM_API_KEY || '').trim();
    return {
      baseUrl: (env.PENSIEVE_LLM_BASE_URL || env.LLM_BASE_URL || '').trim().replace(/\/+$/, ''),
      model: env.PENSIEVE_LLM_MODEL || env.LLM_MODEL || 'glm-5.3-flash',
      apiKey: env.PENSIEVE_LLM_API_KEY || env.LLM_API_KEY || '',
      ...(decisionBaseUrl
        ? {
            decisionBaseUrl,
            decisionModel: decisionModel || 'Qwen/Qwen3-0.6B',
            ...(decisionApiKey ? { decisionApiKey } : {}),
          }
        : {}),
      ...(deepBaseUrl ? { deepBaseUrl, deepModel, deepApiKey } : {}),
      source: 'environment',
    };
  }
  try {
    if (!stored || typeof stored.encryptedKey !== 'string') throw new Error();
    const decrypted = await safeStorage.decryptStringAsync(Buffer.from(stored.encryptedKey, 'base64'));
    let decryptedDecisionKey = '';
    if (stored.decisionBaseUrl && stored.encryptedDecisionKey !== undefined) {
      if (typeof stored.encryptedDecisionKey !== 'string') throw new Error();
      const decisionRes = await safeStorage.decryptStringAsync(Buffer.from(stored.encryptedDecisionKey, 'base64'));
      decryptedDecisionKey = decisionRes.result;
    }
    let decryptedDeepKey = '';
    if (stored.deepBaseUrl) {
      if (typeof stored.encryptedDeepKey !== 'string') throw new Error();
      const deepRes = await safeStorage.decryptStringAsync(Buffer.from(stored.encryptedDeepKey, 'base64'));
      decryptedDeepKey = deepRes.result;
    }
    return {
      ...validateModelConfig({
        baseUrl: stored.baseUrl,
        model: stored.model,
        apiKey: decrypted.result,
        decisionBaseUrl: stored.decisionBaseUrl,
        decisionModel: stored.decisionModel,
        decisionApiKey: decryptedDecisionKey,
        deepBaseUrl: stored.deepBaseUrl,
        deepModel: stored.deepModel,
        deepApiKey: decryptedDeepKey,
      }),
      source: 'saved',
    };
  } catch { throw new Error('无法解密已保存的模型密钥，请重新填写并保存'); }
}

async function saveModelConfig(file, value, safeStorage) {
  const config = validateModelConfig(value);
  if (!await safeStorage.isAsyncEncryptionAvailable()) throw new Error('系统加密存储暂不可用，密钥未保存');
  let encrypted;
  let encryptedDecision = null;
  let encryptedDeep = null;
  try {
    encrypted = await safeStorage.encryptStringAsync(config.apiKey);
    if (config.decisionBaseUrl && config.decisionApiKey) {
      encryptedDecision = await safeStorage.encryptStringAsync(config.decisionApiKey);
    }
    if (config.deepBaseUrl && config.deepApiKey) {
      encryptedDeep = await safeStorage.encryptStringAsync(config.deepApiKey);
    }
  }
  catch { throw new Error('系统无法加密密钥，设置未保存'); }
  await fs.mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.${randomUUID()}.tmp`;
  const payload = {
    baseUrl: config.baseUrl,
    model: config.model,
    encryptedKey: encrypted.toString('base64'),
    ...(config.decisionBaseUrl
      ? {
          decisionBaseUrl: config.decisionBaseUrl,
          decisionModel: config.decisionModel,
          ...(encryptedDecision ? { encryptedDecisionKey: encryptedDecision.toString('base64') } : {}),
        }
      : {}),
    ...(config.deepBaseUrl && encryptedDeep
      ? { deepBaseUrl: config.deepBaseUrl, deepModel: config.deepModel, encryptedDeepKey: encryptedDeep.toString('base64') }
      : {}),
  };
  try {
    await fs.writeFile(temporary, JSON.stringify(payload), { mode: 0o600, flag: 'wx' });
    await fs.rename(temporary, file);
  } finally { await fs.rm(temporary, { force: true }); }
}

async function readBoundedJson(response, errorMessage) {
  const reader = response.body?.getReader();
  try {
    const chunks = [];
    let size = 0;
    while (reader) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > 1024 * 1024) throw new Error();
      chunks.push(Buffer.from(value));
    }
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch { throw new Error(errorMessage); }
  finally { await reader?.cancel().catch(() => {}); }
}

async function testDecisionConnection({ decisionBaseUrl, decisionModel, decisionApiKey }) {
  let response;
  try {
    const headers = { 'content-type': 'application/json' };
    // 与后端 DecisionGateClient（PENSIEVE_DECISION_API_KEY）保持严格一致：仅在显式配置决策端点密钥时发送 Bearer，绝不外泄主模型密钥。
    if (decisionApiKey) headers.authorization = `Bearer ${decisionApiKey}`;
    response = await fetch(`${decisionBaseUrl}/v1/decisions`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
      headers,
      body: JSON.stringify({
        model: decisionModel || 'Qwen/Qwen3-0.6B',
        input: 'ping',
        questions: [{ id: 'ok', type: 'yes_no', question: 'Is this reachable?' }],
      }),
    });
  } catch { throw new Error('决策端点连接失败或超时，请检查 :30001 地址与服务状态'); }
  if (!response.ok) {
    await response.body?.cancel();
    if ([401, 403].includes(response.status)) throw new Error('决策端点认证失败，请检查密钥及权限');
    throw new Error(`决策端点返回 HTTP ${response.status}，请检查 /v1/decisions 地址和模型名称`);
  }
  const result = await readBoundedJson(response, '决策端点未返回有效的 /v1/decisions 结构，请检查 SGLang 服务');
  const decisions = result && typeof result === 'object' ? (result.answers || result.decisions || result.results || result.outputs) : null;
  if (!decisions || (typeof decisions !== 'object')) {
    throw new Error('决策端点未返回有效的 /v1/decisions 结构，请检查 SGLang 服务');
  }
}

async function testDeepConnection({ deepBaseUrl, deepModel, deepApiKey }) {
  let response;
  try {
    response = await fetch(`${deepBaseUrl}/chat/completions`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
      headers: { 'content-type': 'application/json', authorization: `Bearer ${deepApiKey}` },
      body: JSON.stringify({ model: deepModel, messages: [{ role: 'user', content: 'Reply with OK.' }], max_tokens: 16, stream: false }),
    });
  } catch { throw new Error('广域大模型接口连接失败或超时，请检查地址与网络'); }
  if (!response.ok) {
    await response.body?.cancel();
    if ([401, 403].includes(response.status)) throw new Error('广域大模型接口认证失败，请检查密钥及模型权限');
    throw new Error(`广域大模型接口返回 HTTP ${response.status}，请检查地址和模型名称`);
  }
  const result = await readBoundedJson(response, '广域大模型接口未返回有效的对话结果，请检查兼容性');
  if (!result || !Array.isArray(result.choices) || !result.choices.length ||
      !result.choices[0]?.message || typeof result.choices[0].message !== 'object' || Array.isArray(result.choices[0].message)) {
    throw new Error('广域大模型接口未返回有效的对话结果，请检查兼容性');
  }
}

async function testModelConnection(config) {
  const validated = validateModelConfig(config);
  const { baseUrl, model, apiKey } = validated;
  let response;
  try {
    response = await fetch(`${baseUrl}/chat/completions`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
      headers: { 'content-type': 'application/json', authorization: `Bearer ${apiKey}` },
      body: JSON.stringify({ model, messages: [{ role: 'user', content: 'Reply with OK.' }], max_tokens: 16, stream: false }),
    });
  } catch { throw new Error('连接失败或超时，请检查 API 地址与网络'); }
  if (!response.ok) {
    await response.body?.cancel();
    if ([401, 403].includes(response.status)) throw new Error('认证失败，请检查密钥及模型权限');
    throw new Error(`模型接口返回 HTTP ${response.status}，请检查地址和模型名称`);
  }
  // Bound untrusted responses and never show provider text in the settings interface.
  const result = await readBoundedJson(response, '接口未返回有效的对话结果，请检查 API 地址和模型兼容性');
  if (!result || !Array.isArray(result.choices) || !result.choices.length ||
      !result.choices[0]?.message || typeof result.choices[0].message !== 'object' || Array.isArray(result.choices[0].message)) {
    throw new Error('接口未返回有效的对话结果，请检查 API 地址和模型兼容性');
  }
  if (validated.decisionBaseUrl) {
    await testDecisionConnection(validated);
  }
  if (validated.deepBaseUrl) {
    await testDeepConnection(validated);
  }
}

module.exports = { validateModelConfig, loadModelConfig, saveModelConfig, testModelConnection, testDecisionConnection, testDeepConnection };
