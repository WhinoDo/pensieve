'use strict';
const theme = new URLSearchParams(location.search).get('theme');
if (theme === 'light' || theme === 'dark') document.documentElement.style.colorScheme = theme;
const fields = {
  baseUrl: document.getElementById('base-url'),
  model: document.getElementById('model'),
  apiKey: document.getElementById('api-key'),
  decisionBaseUrl: document.getElementById('decision-base-url'),
  decisionModel: document.getElementById('decision-model'),
  deepBaseUrl: document.getElementById('deep-base-url'),
  deepModel: document.getElementById('deep-model'),
  deepApiKey: document.getElementById('deep-api-key'),
};
const status = document.getElementById('status');
const restart = document.getElementById('restart');
const presetButtons = [...document.querySelectorAll('.preset-btn')];
function message(text, error = false) { status.textContent = text; status.dataset.error = String(error); }
function isLocalOrPrivateEndpoint(raw) {
  try {
    const host = new URL(String(raw || '').trim()).hostname.toLowerCase();
    if (!host) return false;
    if (host === 'localhost' || host === '127.0.0.1' || host === '::1' || host.endsWith('.local')) return true;
    return /^(10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)/.test(host);
  } catch { return false; }
}
function inferPreset(cfg) {
  const base = String(cfg.baseUrl || '').trim();
  const hasDecision = Boolean(String(cfg.decisionBaseUrl || '').trim());
  const hasDeep = Boolean(String(cfg.deepBaseUrl || '').trim());
  if (!base) return hasDecision ? 'local' : '';
  if (!isLocalOrPrivateEndpoint(base)) return hasDecision ? 'hybrid' : 'cloud';
  return hasDeep ? 'hybrid' : 'local';
}
function highlightPreset(active) {
  presetButtons.forEach(btn => { btn.dataset.active = String(btn.dataset.preset === active); });
}
function applyPreset(preset) {
  highlightPreset(preset);
  if (preset === 'local') {
    if (!fields.baseUrl.value.trim() || !isLocalOrPrivateEndpoint(fields.baseUrl.value)) {
      fields.baseUrl.value = 'http://127.0.0.1:30000/v1';
    }
    if (!fields.model.value.trim() || !/qwen/i.test(fields.model.value)) {
      fields.model.value = 'Qwen4-35B-A3B';
    }
    if (!fields.apiKey.value.trim()) fields.apiKey.value = 'EMPTY';
    if (!fields.decisionBaseUrl.value.trim()) fields.decisionBaseUrl.value = 'http://127.0.0.1:30001';
    if (!fields.decisionModel.value.trim()) fields.decisionModel.value = 'Qwen/Qwen3-0.6B';
    fields.deepBaseUrl.value = '';
    fields.deepModel.value = '';
    fields.deepApiKey.value = '';
    message('已填入「本地 SGLang 双模型」默认配置：主模型 :30000 + 决策门控 :30001（纯离线可用）。');
    return;
  }
  if (preset === 'hybrid') {
    if (!fields.baseUrl.value.trim() || !isLocalOrPrivateEndpoint(fields.baseUrl.value)) {
      fields.baseUrl.value = 'http://127.0.0.1:30000/v1';
    }
    if (!fields.model.value.trim()) fields.model.value = 'Qwen4-35B-A3B';
    if (!fields.apiKey.value.trim()) fields.apiKey.value = 'EMPTY';
    if (!fields.decisionBaseUrl.value.trim()) fields.decisionBaseUrl.value = 'http://127.0.0.1:30001';
    if (!fields.decisionModel.value.trim()) fields.decisionModel.value = 'Qwen/Qwen3-0.6B';
    fields.deepBaseUrl.focus();
    message('已切换到「本地实时 + 云端深推」混合模板：请在下方补充广域大模型地址、模型名与密钥。');
    return;
  }
  if (preset === 'cloud') {
    if (isLocalOrPrivateEndpoint(fields.baseUrl.value)) fields.baseUrl.value = '';
    if (/^qwen[34]/i.test(fields.model.value.trim())) fields.model.value = '';
    if (fields.apiKey.value.trim() === 'EMPTY') fields.apiKey.value = '';
    fields.baseUrl.placeholder = 'https://api.openai.com/v1 或 https://api.deepseek.com/v1';
    fields.model.placeholder = 'gpt-4o-mini / deepseek-chat / gemini-2.5-flash';
    fields.decisionBaseUrl.value = '';
    fields.decisionModel.value = '';
    fields.deepBaseUrl.value = '';
    fields.deepModel.value = '';
    fields.deepApiKey.value = '';
    fields.baseUrl.focus();
    message('已切换到「纯云端 API 开箱即用」：仅需填写上方地址、模型名与 API 密钥，系统将自动清洗非标字段并启用 1.2s 省流防抖。');
  }
}
async function run(action) {
  const buttons = [...document.querySelectorAll('button')];
  buttons.forEach(button => { button.disabled = true; });
  try { await action(); } catch { message('操作失败，请重新打开设置后重试', true); }
  finally { buttons.forEach(button => { button.disabled = false; }); }
}
async function refresh() {
  const result = await window.pensieveDesktop.getModelConfig();
  if (!result.ok) { message(result.error, true); return; }
  fields.baseUrl.value = result.baseUrl;
  fields.model.value = result.model;
  fields.apiKey.value = '';
  fields.apiKey.placeholder = result.hasKey ? '已有密钥，留空保留；更改地址需重新输入' : '输入 API 密钥（本地 SGLang 可填 EMPTY）';
  fields.decisionBaseUrl.value = result.decisionBaseUrl || '';
  fields.decisionModel.value = result.decisionModel || '';
  fields.deepBaseUrl.value = result.deepBaseUrl || '';
  fields.deepModel.value = result.deepModel || '';
  fields.deepApiKey.value = '';
  fields.deepApiKey.placeholder = result.hasDeepKey ? '已有广域 API 密钥，留空保留；更改地址需重新输入' : '输入外部大模型 API 密钥（可选）';
  document.getElementById('clear').hidden = result.source !== 'saved';
  const preset = inferPreset(result);
  highlightPreset(preset);
  const modeHint = preset === 'cloud'
    ? '（纯云端 API 模式 · 自动 1.2s 防抖）'
    : result.deepBaseUrl
      ? '（本地 SGLang + 可选外部广域 API）'
      : result.decisionBaseUrl
        ? '（双端口 SGLang 模式）'
        : '（单端点模式）';
  message(result.hasKey && result.baseUrl ? `已配置模型${modeHint}。可测试连接，或修改后保存。` : '尚未配置模型。可先选择上方快捷模式，再填写地址、模型名称和密钥。');
}
presetButtons.forEach(btn => {
  btn.addEventListener('click', () => applyPreset(btn.dataset.preset));
});
function values() { return Object.fromEntries(Object.entries(fields).map(([name, input]) => [name, input.value])); }
document.getElementById('test').addEventListener('click', () => void run(async () => {
  message('正在测试连接…');
  const payload = values();
  const result = await window.pensieveDesktop.testModelConfig(payload);
  message(
    result.ok
      ? (payload.deepBaseUrl.trim()
          ? '连接成功，本地端点与外部广域大模型 API 均已通过测试。'
          : payload.decisionBaseUrl.trim()
            ? '连接成功，主生成端点与 /v1/decisions 决策端点均已通过测试。'
            : '连接成功，模型接口已接受测试请求。')
      : result.error,
    !result.ok,
  );
}));
document.getElementById('form').addEventListener('submit', event => {
  event.preventDefault();
  void run(async () => {
    const result = await window.pensieveDesktop.saveModelConfig(values());
    if (result.ok) { await refresh(); restart.hidden = false; }
    message(result.ok ? '设置已加密保存，重启应用后生效。' : result.error, !result.ok);
  });
});
document.getElementById('clear').addEventListener('click', () => void run(async () => {
  const result = await window.pensieveDesktop.clearModelConfig();
  if (result.ok) { await refresh(); restart.hidden = false; }
  message(result.ok ? '已清除保存的设置。重启后使用启动环境中的配置（若有）。' : result.error, !result.ok);
}));
restart.addEventListener('click', () => void window.pensieveDesktop.restart());
void run(refresh);
