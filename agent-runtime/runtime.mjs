import { Agent } from '@earendil-works/pi-agent-core';
import { createModels, createProvider } from '@earendil-works/pi-ai';
import { openAICompletionsApi } from '@earendil-works/pi-ai/api/openai-completions.lazy';
import { pathToFileURL } from 'node:url';

const RETRYABLE_HTTP_STATUS = new Set([408, 409, 425, 429, 500, 502, 503, 504]);

class PiRuntimeError extends Error {
  constructor(code, { stage = 'runtime', retryable = false, httpStatus = null } = {}) {
    super(code);
    this.name = 'PiRuntimeError';
    this.code = code;
    this.stage = stage;
    this.retryable = Boolean(retryable);
    this.httpStatus = Number.isInteger(httpStatus) ? httpStatus : null;
  }
}

function classifyProviderFailure(rawMessage, timedOut) {
  if (timedOut) {
    return new PiRuntimeError('timeout', { stage: 'provider', retryable: true });
  }
  const text = String(rawMessage || '');
  const statusMatch = text.match(/\b(400|401|403|404|408|409|422|425|429|500|502|503|504)\b/);
  if (statusMatch) {
    const status = Number(statusMatch[1]);
    return new PiRuntimeError(`http_${status}`, {
      stage: 'provider',
      retryable: RETRYABLE_HTTP_STATUS.has(status),
      httpStatus: status,
    });
  }
  const lower = text.toLowerCase();
  if (
    lower.includes('econnrefused') ||
    lower.includes('econnreset') ||
    lower.includes('etimedout') ||
    lower.includes('enotfound') ||
    lower.includes('eai_again') ||
    lower.includes('socket hang up') ||
    lower.includes('fetch failed') ||
    lower.includes('network') ||
    lower.includes('timeout') ||
    lower.includes('timed out')
  ) {
    return new PiRuntimeError('network_error', { stage: 'provider', retryable: true });
  }
  return new PiRuntimeError('provider_failed_or_incomplete', { stage: 'provider', retryable: false });
}

function toStructuredErrorPayload(err) {
  if (err instanceof PiRuntimeError) {
    const out = { code: err.code, stage: err.stage, retryable: err.retryable };
    if (err.httpStatus !== null) out.http_status = err.httpStatus;
    return out;
  }
  if (err instanceof SyntaxError) {
    return { code: 'invalid_json', stage: 'parse', retryable: false };
  }
  const msg = err instanceof Error ? String(err.message || '') : String(err || '');
  const knownNonRetryable = new Set([
    'unsupported_task',
    'invalid_messages',
    'input_too_large',
    'provider_not_configured',
    'turn_budget_exceeded',
    'unexpected_tool_call',
    'output_truncated',
  ]);
  if (knownNonRetryable.has(msg)) {
    const stage = msg === 'provider_not_configured' ? 'config' : 'validation';
    return { code: msg, stage, retryable: false };
  }
  const classified = classifyProviderFailure(msg, false);
  const out = { code: classified.code, stage: classified.stage, retryable: classified.retryable };
  if (classified.httpStatus !== null) out.http_status = classified.httpStatus;
  return out;
}

// A bounded application agent: no filesystem, shell, network tools, or mutation tools.
// Confirmed memories are supplied by the host after checking their current source.
export async function runTask(input, env = process.env) {
  if (input.kind !== 'extract') throw new PiRuntimeError('unsupported_task', { stage: 'validation', retryable: false });
  if (!Array.isArray(input.messages) || input.messages.some(m => !['user', 'system'].includes(m.role) || typeof m.content !== 'string')) {
    throw new PiRuntimeError('invalid_messages', { stage: 'validation', retryable: false });
  }
  if (JSON.stringify(input).length > 300000) throw new PiRuntimeError('input_too_large', { stage: 'validation', retryable: false });
  const baseUrl = env.PENSIEVE_LLM_BASE_URL;
  const apiKey = env.PENSIEVE_LLM_API_KEY;
  const modelId = input.model;
  if (!baseUrl || !apiKey || !modelId) throw new PiRuntimeError('provider_not_configured', { stage: 'config', retryable: false });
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
      if (++calls > 1) throw new PiRuntimeError('turn_budget_exceeded', { stage: 'execution', retryable: false });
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
  let timedOut = false;
  const timeout = setTimeout(() => {
    timedOut = true;
    agent.abort();
  }, timeoutMs);
  try {
    await agent.prompt(input.messages.filter(m => m.role === 'user').map(m => m.content).join('\n'));
    const response = agent.state.messages.filter(m => m.role === 'assistant').at(-1);
    if (timedOut) {
      throw new PiRuntimeError('timeout', { stage: 'provider', retryable: true });
    }
    if (!response) {
      throw new PiRuntimeError('provider_failed_or_incomplete', { stage: 'provider', retryable: false });
    }
    if (response.stopReason === 'length') {
      throw new PiRuntimeError('output_truncated', { stage: 'provider', retryable: false });
    }
    if (response.stopReason === 'error' || response.stopReason === 'aborted') {
      throw classifyProviderFailure(response.errorMessage || response.stopReason, timedOut);
    }
    if (response.content.some(c => c.type === 'toolCall')) {
      throw new PiRuntimeError('unexpected_tool_call', { stage: 'execution', retryable: false });
    }
    const content = response.content.filter(c => c.type === 'text').map(c => c.text).join('');
    return { choices: [{ message: { content } }], usage: { total_tokens: response.usage?.totalTokens ?? 0 }, runtime: 'pi-agent-core/0.87.1' };
  } catch (err) {
    if (err instanceof PiRuntimeError) throw err;
    throw classifyProviderFailure(err instanceof Error ? err.message : String(err), timedOut);
  } finally { clearTimeout(timeout); }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const chunks = [];
    let size = 0;
    for await (const chunk of process.stdin) {
      size += chunk.length;
      if (size > 300000) throw new PiRuntimeError('input_too_large', { stage: 'validation', retryable: false });
      chunks.push(chunk);
    }
    process.stdout.write(JSON.stringify(await runTask(JSON.parse(Buffer.concat(chunks).toString('utf8')))));
  } catch (err) {
    // 边界仅输出受控白名单字段（错误码、阶段、可重试标记、可选 HTTP 状态码），
    // 不回传堆栈、本机路径或用户输入片段。
    const payload = toStructuredErrorPayload(err);
    process.stderr.write(`${JSON.stringify(payload)}\n`);
    process.exitCode = 1;
  }
}
