'use strict';
const params = new URLSearchParams(location.search);
const theme = params.get('theme');
if (!document.documentElement.dataset.theme && (theme === 'light' || theme === 'dark')) {
  document.documentElement.style.colorScheme = theme;
  document.documentElement.dataset.theme = theme;
}
const hostPlatform = params.get('platform');
if (hostPlatform) document.documentElement.dataset.platform = hostPlatform;

const presetsApi = window.pensieveProviderPresets || {
  PROVIDER_PRESET_GROUPS: [],
  PROVIDER_PRESETS: [],
  findProviderPresetById: () => null,
  matchProviderPresetByUrl: () => null,
};

const fields = {
  baseUrl: document.getElementById('base-url'),
  model: document.getElementById('model'),
  apiKey: document.getElementById('api-key'),
  decisionBaseUrl: document.getElementById('decision-base-url'),
  decisionModel: document.getElementById('decision-model'),
  decisionApiKey: document.getElementById('decision-api-key'),
  deepBaseUrl: document.getElementById('deep-base-url'),
  deepModel: document.getElementById('deep-model'),
  deepApiKey: document.getElementById('deep-api-key'),
};
const providerSelect = document.getElementById('provider-preset');
const deepProviderSelect = document.getElementById('deep-provider-preset');
const providerHint = document.getElementById('provider-hint');
const modelChips = document.getElementById('model-chips');
const status = document.getElementById('status');
const statusBar = document.getElementById('status-bar');
const statusPill = document.getElementById('status-pill');
const apiKeyState = document.getElementById('api-key-state');
const decisionKeyState = document.getElementById('decision-key-state');
const deepKeyState = document.getElementById('deep-key-state');
const restart = document.getElementById('restart');
const modeBadgeText = document.getElementById('mode-badge-text');
const sectionDecision = document.getElementById('section-decision');
const sectionDeep = document.getElementById('section-deep');
const decisionTag = document.getElementById('decision-tag');
const deepTag = document.getElementById('deep-tag');
const presetButtons = [...document.querySelectorAll('.preset-btn')];

const DEFAULT_PROVIDER_HINT = '支持 DeepSeek、阿里云百炼、火山方舟、智谱、Kimi、MiniMax、OpenAI、Gemini、Claude、OpenRouter、Ollama、LM Studio 等。';
let storedKeyMeta = { hasKey: false, hasDecisionKey: false, hasDeepKey: false, source: 'environment' };

function createSpinnerSvg() {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'status-spin');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('aria-hidden', 'true');
  const bg = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
  bg.setAttribute('cx', '8');
  bg.setAttribute('cy', '8');
  bg.setAttribute('r', '5.5');
  bg.setAttribute('stroke', 'currentColor');
  bg.setAttribute('stroke-width', '1.5');
  bg.setAttribute('opacity', '0.28');
  const arc = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  arc.setAttribute('d', 'M8 2.5a5.5 5.5 0 0 1 5.5 5.5');
  arc.setAttribute('stroke', 'currentColor');
  arc.setAttribute('stroke-width', '1.5');
  arc.setAttribute('stroke-linecap', 'round');
  svg.append(bg, arc);
  return svg;
}

function createEyeSvg(off) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.6');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  const paths = off
    ? [
        'M10.7 5.1A10.4 10.4 0 0 1 12 5c5.5 0 9.3 4.2 10.4 6.1a1 1 0 0 1 0 .8 16 16 0 0 1-3.2 3.8',
        'M6.6 6.6A16 16 0 0 0 1.6 11.1a1 1 0 0 0 0 .8C2.7 14.8 6.5 19 12 19a10 10 0 0 0 4.2-.9',
        'M9.9 9.9a3 3 0 0 0 4.2 4.2',
        'm3 3 18 18',
      ]
    : ['M2.1 12.3a1 1 0 0 1 0-.6C3.2 9.2 7 5 12 5s8.8 4.2 9.9 6.7a1 1 0 0 1 0 .6C20.8 14.8 17 19 12 19s-8.8-4.2-9.9-6.7'];
  for (const d of paths) {
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    p.setAttribute('d', d);
    svg.appendChild(p);
  }
  if (!off) {
    const c = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    c.setAttribute('cx', '12');
    c.setAttribute('cy', '12');
    c.setAttribute('r', '3');
    svg.appendChild(c);
  }
  return svg;
}

function syncKeyStatePills() {
  if (apiKeyState) {
    const entered = fields.apiKey.value.trim();
    if (entered) {
      apiKeyState.textContent = entered === 'EMPTY' ? '本地占位' : '新密钥待保存';
      apiKeyState.dataset.tone = 'pending';
    } else if (storedKeyMeta.hasKey) {
      apiKeyState.textContent = storedKeyMeta.source === 'saved' ? '钥匙串已加密' : '环境变量已载入';
      apiKeyState.dataset.tone = 'saved';
    } else {
      apiKeyState.textContent = '待填写';
      apiKeyState.dataset.tone = '';
    }
  }
  if (decisionKeyState) {
    const entered = fields.decisionApiKey ? fields.decisionApiKey.value.trim() : '';
    if (entered) {
      decisionKeyState.textContent = '新密钥待保存';
      decisionKeyState.dataset.tone = 'pending';
    } else if (storedKeyMeta.hasDecisionKey) {
      decisionKeyState.textContent = storedKeyMeta.source === 'saved' ? '钥匙串已加密' : '环境变量已载入';
      decisionKeyState.dataset.tone = 'saved';
    } else {
      decisionKeyState.textContent = fields.decisionBaseUrl.value.trim() ? '无鉴权' : '可选';
      decisionKeyState.dataset.tone = '';
    }
  }
  if (deepKeyState) {
    const entered = fields.deepApiKey.value.trim();
    if (entered) {
      deepKeyState.textContent = '新密钥待保存';
      deepKeyState.dataset.tone = 'pending';
    } else if (storedKeyMeta.hasDeepKey) {
      deepKeyState.textContent = '钥匙串已加密';
      deepKeyState.dataset.tone = 'saved';
    } else {
      deepKeyState.textContent = fields.deepBaseUrl.value.trim() ? '待填写' : '可选';
      deepKeyState.dataset.tone = '';
    }
  }
}

function message(text, error = false, ok = false, pill = '', busy = false) {
  const clean = String(text || '');
  status.textContent = clean;
  status.dataset.error = String(error);
  status.dataset.ok = String(ok && !error);
  if (statusBar) {
    statusBar.dataset.empty = String(!clean);
    statusBar.dataset.error = String(error);
    statusBar.dataset.ok = String(ok && !error);
  }
  if (statusPill) {
    if (pill) {
      statusPill.replaceChildren();
      if (busy) statusPill.appendChild(createSpinnerSvg());
      statusPill.appendChild(document.createTextNode(pill));
      statusPill.hidden = false;
    } else {
      statusPill.replaceChildren();
      statusPill.hidden = true;
    }
  }
}

function updateModeBadge(preset) {
  if (!modeBadgeText) return;
  const isLocalHost = isLocalOrPrivateEndpoint(fields.baseUrl.value);
  if (preset === 'cloud' && isLocalHost) {
    modeBadgeText.textContent = '本机兼容 API';
    return;
  }
  const labels = {
    local: '本地双模型',
    hybrid: '混合模式',
    cloud: '云端 API',
  };
  modeBadgeText.textContent = labels[preset] || '自定义';
}

function syncAdvancedSections({ expandDecision, expandDeep } = {}) {
  const hasDecision = Boolean(fields.decisionBaseUrl.value.trim());
  const hasDeep = Boolean(fields.deepBaseUrl.value.trim());
  if (decisionTag) {
    decisionTag.textContent = hasDecision ? '已配置' : '可选 · 未启用';
    decisionTag.dataset.active = String(hasDecision);
  }
  if (deepTag) {
    deepTag.textContent = hasDeep ? '已配置' : '可选 · 未启用';
    deepTag.dataset.active = String(hasDeep);
  }
  if (sectionDecision && typeof expandDecision === 'boolean') sectionDecision.open = expandDecision;
  if (sectionDeep && typeof expandDeep === 'boolean') sectionDeep.open = expandDeep;
}

function isLocalOrPrivateEndpoint(raw) {
  try {
    const host = new URL(String(raw || '').trim()).hostname.toLowerCase();
    if (!host) return false;
    if (host === 'localhost' || host === '127.0.0.1' || host === '::1' || host.endsWith('.local')) return true;
    return /^(10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)/.test(host);
  } catch { return false; }
}

function populateProviderSelect(selectEl, { includeLocal = true } = {}) {
  if (!selectEl) return;
  for (const group of presetsApi.PROVIDER_PRESET_GROUPS) {
    const items = includeLocal ? group.providers : group.providers.filter(p => p.category !== 'local');
    if (!items.length) continue;
    const optgroup = document.createElement('optgroup');
    optgroup.label = group.label;
    for (const provider of items) {
      const option = document.createElement('option');
      option.value = provider.id;
      option.textContent = provider.label;
      optgroup.appendChild(option);
    }
    selectEl.appendChild(optgroup);
  }
}

function renderModelChips(provider) {
  if (!modelChips) return;
  modelChips.replaceChildren();
  const models = provider && Array.isArray(provider.models) ? provider.models : [];
  if (!models.length) {
    modelChips.hidden = true;
    return;
  }
  const current = fields.model.value.trim();
  for (const modelName of models) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'model-chip';
    chip.textContent = modelName;
    chip.dataset.model = modelName;
    chip.dataset.active = String(modelName === current);
    chip.addEventListener('click', () => {
      fields.model.value = modelName;
      syncModelChipActive();
      if (!fields.apiKey.value.trim()) fields.apiKey.focus();
    });
    modelChips.appendChild(chip);
  }
  modelChips.hidden = false;
}

function syncModelChipActive() {
  if (!modelChips) return;
  const current = fields.model.value.trim();
  for (const chip of modelChips.querySelectorAll('.model-chip')) {
    chip.dataset.active = String(chip.dataset.model === current);
  }
}

function syncProviderSelectionFromUrls() {
  const mainMatch = presetsApi.matchProviderPresetByUrl(fields.baseUrl.value);
  if (providerSelect) providerSelect.value = mainMatch ? mainMatch.id : 'custom';
  if (providerHint) providerHint.textContent = mainMatch ? mainMatch.hint : DEFAULT_PROVIDER_HINT;
  renderModelChips(mainMatch);

  const deepMatch = presetsApi.matchProviderPresetByUrl(fields.deepBaseUrl.value);
  if (deepProviderSelect) {
    deepProviderSelect.value = deepMatch && deepMatch.category !== 'local' ? deepMatch.id : 'custom';
  }
}

function applyProviderPreset(providerId, { focusKey = true } = {}) {
  const provider = presetsApi.findProviderPresetById(providerId);
  if (!provider) {
    if (providerHint) providerHint.textContent = DEFAULT_PROVIDER_HINT;
    renderModelChips(null);
    return;
  }
  fields.baseUrl.value = provider.baseUrl;
  fields.model.value = provider.defaultModel;
  if (providerHint) providerHint.textContent = provider.hint;
  renderModelChips(provider);

  if (provider.category === 'local') {
    fields.apiKey.value = provider.defaultApiKey || 'EMPTY';
    fields.apiKey.placeholder = provider.keyPlaceholder || '本地 SGLang 可填 EMPTY';
    fields.decisionBaseUrl.value = provider.decisionBaseUrl || 'http://127.0.0.1:30001';
    fields.decisionModel.value = provider.decisionModel || 'Qwen/Qwen3-0.6B';
    if (fields.decisionApiKey) fields.decisionApiKey.value = '';
    fields.deepBaseUrl.value = '';
    fields.deepModel.value = '';
    fields.deepApiKey.value = '';
    if (deepProviderSelect) deepProviderSelect.value = 'custom';
    highlightPreset('local');
    syncAdvancedSections({ expandDecision: true, expandDeep: false });
    syncKeyStatePills();
    message(`已填入「${provider.label}」端点与默认模型，可直接点击「测试连接」或「保存设置」。`);
    return;
  }

  // 云端服务商或本机多模型代理网关：清空 :30001 门控走 1.2s 云端防抖，只留 API Key 给用户粘贴
  fields.decisionBaseUrl.value = '';
  fields.decisionModel.value = '';
  if (fields.decisionApiKey) fields.decisionApiKey.value = '';
  fields.deepBaseUrl.value = '';
  fields.deepModel.value = '';
  fields.deepApiKey.value = '';
  if (deepProviderSelect) deepProviderSelect.value = 'custom';
  if (provider.defaultApiKey) {
    fields.apiKey.value = provider.defaultApiKey;
  } else if (['EMPTY', 'ollama', 'lm-studio'].includes(fields.apiKey.value.trim())) {
    fields.apiKey.value = '';
  }
  fields.apiKey.placeholder = provider.keyPlaceholder || '粘贴你的 API 密钥';
  highlightPreset('cloud');
  syncAdvancedSections({ expandDecision: false, expandDeep: false });
  syncKeyStatePills();
  if (focusKey && !provider.defaultApiKey) fields.apiKey.focus();
  message(
    provider.defaultApiKey
      ? `已填入「${provider.label}」默认地址与模型，可直接点击「测试连接」或「保存设置」。`
      : `已填入「${provider.label}」官方端点与推荐模型（${provider.defaultModel}），只需粘贴 API 密钥即可测试并保存。`,
  );
}

function applyDeepProviderPreset(providerId) {
  const provider = presetsApi.findProviderPresetById(providerId);
  if (!provider || provider.category === 'local') return;
  fields.deepBaseUrl.value = provider.baseUrl;
  fields.deepModel.value = provider.deepModel || provider.defaultModel;
  if (provider.defaultApiKey) {
    fields.deepApiKey.value = provider.defaultApiKey;
  } else if (['EMPTY', 'ollama', 'lm-studio'].includes(fields.deepApiKey.value.trim())) {
    fields.deepApiKey.value = '';
  }
  fields.deepApiKey.placeholder = provider.keyPlaceholder || '输入外部广域大模型 API 密钥';
  highlightPreset(inferPreset(values()));
  syncKeyStatePills();
  if (!provider.defaultApiKey) fields.deepApiKey.focus();
  message(`已为广域深推填入「${provider.label}」（${fields.deepModel.value}），粘贴对应 API 密钥即可启用混合模式。`);
}

function inferPreset(cfg) {
  const base = String(cfg.baseUrl || '').trim();
  const hasDecision = Boolean(String(cfg.decisionBaseUrl || '').trim());
  const hasDeep = Boolean(String(cfg.deepBaseUrl || '').trim());
  if (!base) return hasDecision ? 'local' : '';
  const matched = presetsApi.matchProviderPresetByUrl(base);
  if (matched && matched.category === 'cloud_proxy') return hasDecision ? 'hybrid' : 'cloud';
  if (!isLocalOrPrivateEndpoint(base)) return hasDecision ? 'hybrid' : 'cloud';
  return hasDeep ? 'hybrid' : 'local';
}

function highlightPreset(active) {
  presetButtons.forEach(btn => { btn.dataset.active = String(btn.dataset.preset === active); });
  updateModeBadge(active);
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
    syncProviderSelectionFromUrls();
    syncAdvancedSections({ expandDecision: true, expandDeep: false });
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
    syncProviderSelectionFromUrls();
    syncAdvancedSections({ expandDecision: false, expandDeep: true });
    if (deepProviderSelect && !fields.deepBaseUrl.value.trim()) deepProviderSelect.focus();
    else fields.deepBaseUrl.focus();
    message('已切换到「本地实时 + 云端深推」混合模板：可在下方直接选择广域服务商并粘贴 API 密钥。');
    return;
  }
  if (preset === 'cloud') {
    const matched = presetsApi.matchProviderPresetByUrl(fields.baseUrl.value);
    if (!matched || matched.category === 'local') {
      if (isLocalOrPrivateEndpoint(fields.baseUrl.value)) fields.baseUrl.value = '';
      if (/^qwen[34]/i.test(fields.model.value.trim())) fields.model.value = '';
      if (fields.apiKey.value.trim() === 'EMPTY') fields.apiKey.value = '';
    }
    fields.baseUrl.placeholder = 'https://api.deepseek.com/v1 或选择上方服务商预设';
    fields.model.placeholder = 'deepseek-chat / gpt-4.1-mini / qwen-plus / gemini-2.5-flash';
    fields.decisionBaseUrl.value = '';
    fields.decisionModel.value = '';
    if (fields.decisionApiKey) fields.decisionApiKey.value = '';
    fields.deepBaseUrl.value = '';
    fields.deepModel.value = '';
    fields.deepApiKey.value = '';
    syncProviderSelectionFromUrls();
    syncAdvancedSections({ expandDecision: false, expandDeep: false });
    if (providerSelect && !fields.baseUrl.value.trim()) providerSelect.focus();
    else fields.apiKey.focus();
    message('已切换到「纯云端 API 开箱即用」：在下方「模型服务商预设」选好厂商，再粘贴 API 密钥即可使用。');
  }
}

async function closeModelWindow() {
  if (window.pensieveDesktop && typeof window.pensieveDesktop.closeModelSettings === 'function') {
    try {
      const result = await window.pensieveDesktop.closeModelSettings();
      if (result && result.ok) return;
    } catch {
      /* 主进程通道不可用时直接回退 window.close() */
    }
  }
  window.close();
}

async function run(action) {
  const buttons = [...document.querySelectorAll('button:not([data-allow-while-busy="true"])')];
  buttons.forEach(button => { button.disabled = true; });
  try { await action(); } catch { message('操作失败，请重新打开设置后重试', true); }
  finally { buttons.forEach(button => { button.disabled = false; }); }
}

async function refresh() {
  const result = await window.pensieveDesktop.getModelConfig();
  if (!result.ok) { message(result.error, true, false, '读取失败'); return; }
  storedKeyMeta = {
    hasKey: Boolean(result.hasKey),
    hasDecisionKey: Boolean(result.hasDecisionKey),
    hasDeepKey: Boolean(result.hasDeepKey),
    source: result.source || 'environment',
  };
  fields.baseUrl.value = result.baseUrl;
  fields.model.value = result.model;
  fields.apiKey.value = '';
  fields.apiKey.placeholder = result.hasKey ? '已有密钥，留空保留；更改地址需重新输入' : '输入 API 密钥（本地 SGLang 可填 EMPTY）';
  fields.decisionBaseUrl.value = result.decisionBaseUrl || '';
  fields.decisionModel.value = result.decisionModel || '';
  if (fields.decisionApiKey) {
    fields.decisionApiKey.value = '';
    fields.decisionApiKey.placeholder = result.hasDecisionKey
      ? '已有决策端点密钥，留空保留；更改地址将重置'
      : '默认留空无鉴权（仅当决策端点开启鉴权时填写）';
  }
  fields.deepBaseUrl.value = result.deepBaseUrl || '';
  fields.deepModel.value = result.deepModel || '';
  fields.deepApiKey.value = '';
  fields.deepApiKey.placeholder = result.hasDeepKey ? '已有广域 API 密钥，留空保留；更改地址需重新输入' : '输入外部大模型 API 密钥（可选）';
  document.getElementById('clear').hidden = result.source !== 'saved' && result.source !== 'legacy';
  syncProviderSelectionFromUrls();
  const preset = inferPreset(result);
  highlightPreset(preset);
  syncAdvancedSections({
    expandDecision: Boolean(result.decisionBaseUrl),
    expandDeep: Boolean(result.deepBaseUrl),
  });
  syncKeyStatePills();
  const matched = presetsApi.matchProviderPresetByUrl(result.baseUrl);
  const providerTag = matched ? ` · ${matched.label}` : '';
  const modeHint = preset === 'cloud'
    ? (isLocalOrPrivateEndpoint(result.baseUrl)
        ? `（本机兼容服务模式${providerTag} · 离线可用）`
        : `（纯云端 API 模式${providerTag} · 自动 1.2s 防抖）`)
    : result.deepBaseUrl
      ? '（本地 SGLang + 可选外部广域 API）'
      : result.decisionBaseUrl
        ? '（双端口 SGLang 模式）'
        : `（单端点模式${providerTag}）`;
  if (result.needs_key_rebind) {
    message(
      '检测到从旧版客户端升级：本地日记、图谱与模型端点已自动保留；新版改用系统原生钥匙串加密，请重新输入 API 密钥并点击「保存设置」。',
      false,
      false,
      '需重填密钥',
    );
    fields.apiKey.focus();
    return;
  }
  message(result.hasKey && result.baseUrl ? `已配置模型${modeHint}。可测试连接，或修改后保存。` : '尚未配置模型。可直接在下方选择模型服务商预设，只需粘贴 API 密钥即可启用。');
}

populateProviderSelect(providerSelect, { includeLocal: true });
populateProviderSelect(deepProviderSelect, { includeLocal: false });

if (providerSelect) {
  providerSelect.addEventListener('change', () => applyProviderPreset(providerSelect.value));
}
if (deepProviderSelect) {
  deepProviderSelect.addEventListener('change', () => applyDeepProviderPreset(deepProviderSelect.value));
}
fields.baseUrl.addEventListener('input', () => {
  syncProviderSelectionFromUrls();
  highlightPreset(inferPreset(values()));
});
fields.model.addEventListener('input', syncModelChipActive);
fields.decisionBaseUrl.addEventListener('input', () => {
  syncAdvancedSections();
  highlightPreset(inferPreset(values()));
  syncKeyStatePills();
});
if (fields.decisionApiKey) fields.decisionApiKey.addEventListener('input', syncKeyStatePills);
fields.deepBaseUrl.addEventListener('input', () => {
  syncProviderSelectionFromUrls();
  syncAdvancedSections();
  highlightPreset(inferPreset(values()));
  syncKeyStatePills();
});
fields.apiKey.addEventListener('input', syncKeyStatePills);
fields.deepApiKey.addEventListener('input', syncKeyStatePills);

function wireKeyToggle(buttonId, inputEl, labelTarget) {
  const btn = document.getElementById(buttonId);
  if (!btn || !inputEl) return;
  btn.addEventListener('click', () => {
    const revealing = inputEl.type === 'password';
    inputEl.type = revealing ? 'text' : 'password';
    btn.setAttribute('aria-pressed', String(revealing));
    btn.setAttribute('aria-label', revealing ? `隐藏${labelTarget}` : `显示${labelTarget}`);
    btn.title = revealing ? '隐藏密钥' : '显示密钥';
    btn.replaceChildren(createEyeSvg(revealing));
  });
}
wireKeyToggle('toggle-api-key', fields.apiKey, ' API 密钥');
wireKeyToggle('toggle-decision-key', fields.decisionApiKey, '决策端点密钥');
wireKeyToggle('toggle-deep-key', fields.deepApiKey, '广域大模型密钥');

presetButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    applyPreset(btn.dataset.preset);
    syncKeyStatePills();
  });
});
function values() { return Object.fromEntries(Object.entries(fields).map(([name, input]) => [name, input.value])); }
document.getElementById('test').addEventListener('click', () => void run(async () => {
  message('正在测试连接…', false, false, '连接中', true);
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
    result.ok,
    result.ok ? '已连通' : '失败',
  );
}));
const isTauriRuntime = Boolean(window.__TAURI_INTERNALS__);
const footnoteEl = document.getElementById('sheet-footnote');
if (footnoteEl && !isTauriRuntime) {
  footnoteEl.textContent = '保存后重启生效。连接测试只发送一条简短测试消息，不发送日记。';
}
let actionBusy = false;
document.getElementById('form').addEventListener('submit', event => {
  event.preventDefault();
  if (actionBusy) return;
  void run(async () => {
    actionBusy = true;
    try {
      message('正在加密保存设置…', false, false, '加密中', true);
      const result = await window.pensieveDesktop.saveModelConfig(values());
      if (result.ok) {
        await refresh();
        restart.hidden = isTauriRuntime;
      }
      message(
        result.ok
          ? (isTauriRuntime ? '设置已加密保存并即时生效。' : '设置已加密保存，重启应用后生效。')
          : result.error,
        !result.ok,
        result.ok,
        result.ok ? '已生效' : '未保存',
      );
    } finally {
      actionBusy = false;
    }
  });
});
document.getElementById('clear').addEventListener('click', () => {
  if (actionBusy) return;
  void run(async () => {
    actionBusy = true;
    try {
      const result = await window.pensieveDesktop.clearModelConfig();
      if (result.ok) {
        await refresh();
        restart.hidden = isTauriRuntime;
      }
      message(
        result.ok
          ? (isTauriRuntime
              ? '已清除保存的设置并即时生效。'
              : '已清除保存的设置。重启后使用启动环境中的配置（若有）。')
          : result.error,
        !result.ok,
        false,
        result.ok ? '已清除' : '失败',
      );
    } finally {
      actionBusy = false;
    }
  });
});
restart.addEventListener('click', () => {
  if (actionBusy) return;
  actionBusy = true;
  restart.disabled = true;
  void window.pensieveDesktop.restart();
});
const closeWindowBtn = document.getElementById('close-window');
const cancelBtn = document.getElementById('cancel');
if (closeWindowBtn) closeWindowBtn.addEventListener('click', () => void closeModelWindow());
if (cancelBtn) cancelBtn.addEventListener('click', () => void closeModelWindow());
window.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.isComposing && !event.defaultPrevented) {
    event.preventDefault();
    void closeModelWindow();
  }
});
void run(refresh);
