import { Agent } from '@earendil-works/pi-agent-core';
import { createModels, createProvider } from '@earendil-works/pi-ai';
import { openAICompletionsApi } from '@earendil-works/pi-ai/api/openai-completions.lazy';
import { pathToFileURL } from 'node:url';

// A bounded application agent: no filesystem, shell, network tools, or mutation tools.
// Confirmed memories are supplied by the host after checking their current source.
export async function runTask(input, env = process.env) {
  if (input.kind !== 'extract') throw new Error('unsupported_task');
  if (!Array.isArray(input.messages) || input.messages.some(m => !['user', 'system'].includes(m.role) || typeof m.content !== 'string')) throw new Error('invalid_messages');
  if (JSON.stringify(input).length > 300000) throw new Error('input_too_large');
  const baseUrl = env.PENSIEVE_LLM_BASE_URL;
  const apiKey = env.PENSIEVE_LLM_API_KEY;
  const modelId = input.model;
  if (!baseUrl || !apiKey || !modelId) throw new Error('provider_not_configured');
  const model = { id: modelId, name: modelId, api: 'openai-completions', provider: 'pensieve', baseUrl,
    reasoning: false, input: ['text'], contextWindow: 128000, maxTokens: 8192,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    compat: { supportsDeveloperRole: false, supportsReasoningEffort: false, maxTokensField: 'max_tokens' } };
  const models = createModels();
  models.setProvider(createProvider({ id: 'pensieve', models: [model], auth: { apiKey: { name: 'Pensieve', resolve: async () => ({ auth: { apiKey } }) } }, api: openAICompletionsApi() }));
  let calls = 0;
  const loweredModel = String(modelId).trim().toLowerCase();
  const isGlm53 = loweredModel.startsWith('glm-5.3');
  const isQwen3 = (loweredModel.includes('qwen3') || loweredModel.includes('daisyrose')) && !loweredModel.includes('qwen4');
  const isQwen4 = loweredModel.includes('qwen4');
  const validQwen4Efforts = new Set(['off', 'low', 'high', 'xhigh']);
  const requestedMaxTokens = Number.isFinite(input.max_tokens) && input.max_tokens > 0
    ? Math.max(1, Math.min(8192, Math.floor(input.max_tokens)))
    : 8192;
  const timeoutMs = Number.isFinite(input.timeout_ms) && input.timeout_ms >= 1000
    ? Math.min(600000, Math.floor(input.timeout_ms))
    : 115000;
  const agent = new Agent({
    initialState: { model, systemPrompt: input.messages.filter(m => m.role === 'system').map(m => m.content).join('\n'), tools: [] },
    streamFn: (m, context, options) => {
      if (++calls > 1) throw new Error('turn_budget_exceeded');
      return models.streamSimple(m, context, { ...options,
        maxTokens: requestedMaxTokens,
        temperature: input.temperature ?? 0.3,
        onPayload: payload => {
          if (isGlm53) {
            // GLM 5.3 counts reasoning in the completion budget.
            return { ...payload, reasoning_effort: 'low' };
          }
          if (isQwen3) {
            // Qwen3 structured extraction disables <think> by default to avoid latency spikes & repetition loops.
            const next = { ...payload };
            delete next.reasoning_effort;
            const customKwargs = (
              input.chat_template_kwargs
              && typeof input.chat_template_kwargs === 'object'
              && !Array.isArray(input.chat_template_kwargs)
            ) ? input.chat_template_kwargs : {};
            next.chat_template_kwargs = {
              enable_thinking: false,
              ...customKwargs,
            };
            return next;
          }
          if (isQwen4) {
            const rawEffort = typeof input.reasoning_effort === 'string'
              ? input.reasoning_effort.trim().toLowerCase()
              : '';
            const effort = validQwen4Efforts.has(rawEffort) ? rawEffort : 'low';
            return { ...payload, reasoning_effort: effort };
          }
          return payload;
        },
      });
    },
    finishTurn: () => ({ action: 'end' }),
    beforeToolCall: () => ({ block: true, reason: 'No tools are permitted' }),
  });
  const timeout = setTimeout(() => agent.abort(), timeoutMs);
  try {
    await agent.prompt(input.messages.filter(m => m.role === 'user').map(m => m.content).join('\n'));
    const response = agent.state.messages.filter(m => m.role === 'assistant').at(-1);
    if (!response || ['error', 'aborted', 'length'].includes(response.stopReason)) throw new Error('provider_failed_or_incomplete');
    if (response.content.some(c => c.type === 'toolCall')) throw new Error('unexpected_tool_call');
    const content = response.content.filter(c => c.type === 'text').map(c => c.text).join('');
    return { choices: [{ message: { content } }], usage: { total_tokens: response.usage?.totalTokens ?? 0 }, runtime: 'pi-agent-core/0.87.1' };
  } finally { clearTimeout(timeout); }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const chunks = [];
    let size = 0;
    for await (const chunk of process.stdin) { size += chunk.length; if (size > 300000) throw new Error('input_too_large'); chunks.push(chunk); }
    process.stdout.write(JSON.stringify(await runTask(JSON.parse(Buffer.concat(chunks).toString('utf8')))));
  } catch (err) {
    // 必须带上真实原因：调用方（server/agent_runtime.py）把 stderr 并入异常消息，
    // 固定文案会让根因彻底不可恢复，也让上层的可重试分类失去信息。
    const detail = err instanceof Error ? (err.stack || err.message) : String(err);
    process.stderr.write(`Pi task failed: ${detail}\n`);
    process.exitCode = 1;
  }
}
