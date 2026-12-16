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
  const isGlm53 = modelId.startsWith('glm-5.3');
  const agent = new Agent({
    initialState: { model, systemPrompt: input.messages.filter(m => m.role === 'system').map(m => m.content).join('\n'), tools: [] },
    streamFn: (m, context, options) => {
      if (++calls > 1) throw new Error('turn_budget_exceeded');
      return models.streamSimple(m, context, { ...options,
        maxTokens: 8192,
        temperature: input.temperature ?? 0.3,
        // GLM 5.3 counts reasoning in the completion budget.
        onPayload: payload => (isGlm53 ? { ...payload, reasoning_effort: 'low' } : payload),
      });
    },
    finishTurn: () => ({ action: 'end' }),
    beforeToolCall: () => ({ block: true, reason: 'No tools are permitted' }),
  });
  const timeout = setTimeout(() => agent.abort(), 115000);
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
