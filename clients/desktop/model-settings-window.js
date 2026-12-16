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
function message(text, error = false) { status.textContent = text; status.dataset.error = String(error); }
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
  const modeHint = result.deepBaseUrl
    ? '（本地 SGLang + 可选外部广域 API）'
    : result.decisionBaseUrl
      ? '（双端口 SGLang 模式）'
      : '（单端点模式）';
  message(result.hasKey && result.baseUrl ? `已配置模型${modeHint}。可测试连接，或修改后保存。` : '尚未配置模型。请填写地址、模型名称和密钥。');
}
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
