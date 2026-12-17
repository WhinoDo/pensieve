'use strict';
(function initProviderPresets(root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.pensieveProviderPresets = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, () => {
  const PROVIDER_PRESET_GROUPS = [
    {
      id: 'cn',
      label: '国内主流模型服务商',
      providers: [
        {
          id: 'deepseek',
          label: 'DeepSeek 官方',
          category: 'cloud',
          baseUrl: 'https://api.deepseek.com/v1',
          defaultModel: 'deepseek-chat',
          deepModel: 'deepseek-reasoner',
          models: ['deepseek-chat', 'deepseek-reasoner'],
          keyPlaceholder: 'sk-…（从 platform.deepseek.com 获取）',
          hint: '推荐日常实时写作选 deepseek-chat，深度发散可选 deepseek-reasoner。',
        },
        {
          id: 'dashscope',
          label: '阿里云百炼（通义千问）',
          category: 'cloud',
          baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
          defaultModel: 'qwen-plus',
          deepModel: 'qwen-max',
          models: ['qwen-plus', 'qwen-turbo', 'qwen-max', 'qwen3-32b'],
          keyPlaceholder: 'sk-…（阿里云百炼 DashScope API Key）',
          hint: '使用百炼 OpenAI 兼容模式，中文长文与结构化梳理表现稳定。',
        },
        {
          id: 'volcengine-ark',
          label: '火山方舟（豆包 Ark）',
          category: 'cloud',
          baseUrl: 'https://ark.cn-beijing.volces.com/api/v3',
          defaultModel: 'doubao-seed-1-6-flash-250615',
          deepModel: 'doubao-seed-1-6-thinking-250615',
          models: ['doubao-seed-1-6-flash-250615', 'doubao-seed-1-6-250615', 'doubao-1-5-pro-32k-250115'],
          keyPlaceholder: '输入火山方舟 API Key',
          hint: '支持直接填公开模型 ID，也可替换为你在方舟控制台创建的 ep-… 接入点 ID。',
        },
        {
          id: 'zhipu',
          label: '智谱开放平台（GLM）',
          category: 'cloud',
          baseUrl: 'https://open.bigmodel.cn/api/paas/v4',
          defaultModel: 'glm-4.5-flash',
          deepModel: 'glm-4.5',
          models: ['glm-4.5-flash', 'glm-4.5-air', 'glm-4.5', 'glm-5.3-flash'],
          keyPlaceholder: '输入智谱 BigModel API Key',
          hint: '智谱 v4 OpenAI 兼容接口；glm-4.5-flash 延迟低，适合实时出卡。',
        },
        {
          id: 'moonshot',
          label: 'Moonshot（Kimi）',
          category: 'cloud',
          baseUrl: 'https://api.moonshot.cn/v1',
          defaultModel: 'kimi-k2-0905-preview',
          deepModel: 'kimi-k2-thinking',
          models: ['kimi-k2-0905-preview', 'kimi-k2-turbo-preview', 'moonshot-v1-32k'],
          keyPlaceholder: 'sk-…（Moonshot 开放平台 API Key）',
          hint: '国内直连端点；若使用国际站请改为 https://api.moonshot.ai/v1。',
        },
        {
          id: 'minimax',
          label: 'MiniMax 开放平台',
          category: 'cloud',
          baseUrl: 'https://api.minimaxi.com/v1',
          defaultModel: 'MiniMax-M1',
          deepModel: 'MiniMax-M1',
          models: ['MiniMax-M1', 'MiniMax-Text-01'],
          keyPlaceholder: '输入 MiniMax API Key',
          hint: 'MiniMax OpenAI 兼容接口；国际版可将域名改为 api.minimax.io。',
        },
        {
          id: 'siliconflow',
          label: '硅基流动（SiliconFlow）',
          category: 'cloud',
          baseUrl: 'https://api.siliconflow.cn/v1',
          defaultModel: 'deepseek-ai/DeepSeek-V3',
          deepModel: 'deepseek-ai/DeepSeek-R1',
          models: ['deepseek-ai/DeepSeek-V3', 'Qwen/Qwen3-32B', 'deepseek-ai/DeepSeek-R1'],
          keyPlaceholder: 'sk-…（SiliconFlow API Key）',
          hint: '一站式调用多种开源权重，填 Key 后可自由切换上方推荐模型。',
        },
      ],
    },
    {
      id: 'intl',
      label: '国际主流服务商与聚合网关',
      providers: [
        {
          id: 'openai',
          label: 'OpenAI 官方',
          category: 'cloud',
          baseUrl: 'https://api.openai.com/v1',
          defaultModel: 'gpt-4.1-mini',
          deepModel: 'o4-mini',
          models: ['gpt-4.1-mini', 'gpt-4.1', 'gpt-4o-mini', 'o4-mini'],
          keyPlaceholder: 'sk-…（OpenAI API Key）',
          hint: '原生支持严格 Structured Outputs；推荐 gpt-4.1-mini 兼顾速度与准确度。',
        },
        {
          id: 'gemini',
          label: 'Google Gemini（OpenAI 兼容）',
          category: 'cloud',
          baseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai',
          defaultModel: 'gemini-2.5-flash',
          deepModel: 'gemini-2.5-pro',
          models: ['gemini-2.5-flash', 'gemini-2.5-flash-lite', 'gemini-2.5-pro'],
          keyPlaceholder: 'AIza…（Google AI Studio API Key）',
          hint: '使用 Gemini 官方 OpenAI 兼容端点，填 Google AI Studio Key 即可。',
        },
        {
          id: 'anthropic',
          label: 'Anthropic Claude（OpenAI 兼容）',
          category: 'cloud',
          baseUrl: 'https://api.anthropic.com/v1',
          defaultModel: 'claude-sonnet-4-5',
          deepModel: 'claude-sonnet-4-5',
          models: ['claude-sonnet-4-5', 'claude-haiku-4-5'],
          keyPlaceholder: 'sk-ant-…（Anthropic API Key）',
          hint: '使用 Anthropic 官方 OpenAI 兼容端点，长思考和反例推理清晰。',
        },
        {
          id: 'xai',
          label: 'xAI（Grok）',
          category: 'cloud',
          baseUrl: 'https://api.x.ai/v1',
          defaultModel: 'grok-3-mini',
          deepModel: 'grok-3',
          models: ['grok-3-mini', 'grok-3'],
          keyPlaceholder: 'xai-…（xAI Console API Key）',
          hint: 'xAI 官方 OpenAI 兼容端点。',
        },
        {
          id: 'openrouter',
          label: 'OpenRouter（多模型聚合）',
          category: 'cloud',
          baseUrl: 'https://openrouter.ai/api/v1',
          defaultModel: 'deepseek/deepseek-chat-v3-0324',
          deepModel: 'anthropic/claude-sonnet-4.5',
          models: ['deepseek/deepseek-chat-v3-0324', 'openai/gpt-4.1-mini', 'google/gemini-2.5-flash', 'anthropic/claude-sonnet-4.5'],
          keyPlaceholder: 'sk-or-v1-…（OpenRouter API Key）',
          hint: '单个 Key 畅用全球模型；按需点击下方模型或手填任意 provider/model ID。',
        },
      ],
    },
    {
      id: 'local',
      label: '本地引擎与本机 Agent 网关',
      providers: [
        {
          id: 'local-sglang',
          label: '本地 SGLang 双模型（离线推荐）',
          category: 'local',
          baseUrl: 'http://127.0.0.1:30000/v1',
          defaultModel: 'Qwen4-35B-A3B',
          models: ['Qwen4-35B-A3B', 'Qwen/Qwen3-4B-FP8'],
          defaultApiKey: 'EMPTY',
          decisionBaseUrl: 'http://127.0.0.1:30001',
          decisionModel: 'Qwen/Qwen3-0.6B',
          keyPlaceholder: '本地 SGLang 填 EMPTY 即可',
          hint: '主模型 :30000 + 20ms 零输出门控 :30001，支持 RadixAttention 缓存与完全离线。',
        },
        {
          id: 'ollama',
          label: 'Ollama 本机服务（127.0.0.1:11434）',
          category: 'cloud_proxy',
          baseUrl: 'http://127.0.0.1:11434/v1',
          defaultModel: 'qwen3:8b',
          models: ['qwen3:8b', 'deepseek-r1:8b', 'qwen2.5:14b'],
          defaultApiKey: 'ollama',
          keyPlaceholder: '本地 Ollama 填 ollama 即可',
          hint: '无需 API Key（默认填 ollama），请确保已用 ollama pull 拉取对应模型。',
        },
        {
          id: 'lmstudio',
          label: 'LM Studio 本机服务（127.0.0.1:1234）',
          category: 'cloud_proxy',
          baseUrl: 'http://127.0.0.1:1234/v1',
          defaultModel: 'local-model',
          models: ['local-model'],
          defaultApiKey: 'lm-studio',
          keyPlaceholder: '本地 LM Studio 填 lm-studio 即可',
          hint: '请先在 LM Studio 中启动 Local Server 并加载模型。',
        },
      ],
    },
  ];

  const PROVIDER_PRESETS = PROVIDER_PRESET_GROUPS.flatMap(group => group.providers);

  function normalizeUrlForMatch(raw) {
    return String(raw || '').trim().replace(/\/+$/, '').toLowerCase();
  }

  function findProviderPresetById(id) {
    return PROVIDER_PRESETS.find(item => item.id === id) || null;
  }

  function matchProviderPresetByUrl(baseUrl) {
    const normalized = normalizeUrlForMatch(baseUrl);
    if (!normalized) return null;
    return PROVIDER_PRESETS.find(item => {
      const target = normalizeUrlForMatch(item.baseUrl);
      if (normalized === target) return true;
      // 兼容省略末尾 /v1 的写法（如 https://api.deepseek.com）
      return target.endsWith('/v1') && normalized === target.slice(0, -3);
    }) || null;
  }

  return {
    PROVIDER_PRESET_GROUPS,
    PROVIDER_PRESETS,
    findProviderPresetById,
    matchProviderPresetByUrl,
  };
});
