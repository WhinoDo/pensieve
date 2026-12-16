import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
const { runTask } = await import(process.env.PENSIEVE_RUNTIME_UNDER_TEST || './runtime.mjs');

test('Pi runs one bounded turn through a real compatible HTTP provider', async () => {
  const requests = [];
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString()); requests.push(body);
    assert.equal(req.url, '/v1/chat/completions');
    assert.equal(req.headers.authorization, 'Bearer test-only');
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const frame = { id: 'test', object: 'chat.completion.chunk', created: 0, model: 'test-model' };
    res.write(`data: ${JSON.stringify({ ...frame, choices: [{ index: 0, delta: { role: 'assistant', content: '[]' }, finish_reason: null }] })}\n\n`);
    res.write(`data: ${JSON.stringify({ ...frame, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }], usage: { prompt_tokens: 10, completion_tokens: 2, total_tokens: 12 } })}\n\n`);
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const result = await runTask({ kind: 'extract', model: 'test-model', messages: [{ role: 'system', content: 'Return JSON. Confirmed memory: quiet workspace.' }, { role: 'user', content: 'A diary.' }] }, { PENSIEVE_LLM_BASE_URL: `http://127.0.0.1:${server.address().port}/v1`, PENSIEVE_LLM_API_KEY: 'test-only' });
    assert.equal(result.choices[0].message.content, '[]');
    assert.equal(requests.length, 1);
    assert.ok(!requests[0].tools?.length);
    assert.ok(JSON.stringify(requests[0].messages).includes('Confirmed memory'));
    assert.equal(result.runtime, 'pi-agent-core/0.87.1');
    await runTask({ kind: 'extract', model: 'glm-5.3-flash', messages: [{ role: 'user', content: 'A diary.' }] }, { PENSIEVE_LLM_BASE_URL: `http://127.0.0.1:${server.address().port}/v1`, PENSIEVE_LLM_API_KEY: 'test-only' });
    assert.equal(requests.length, 2);
    assert.equal(requests[1].reasoning_effort, 'low');
    assert.equal(requests[1].max_tokens, 8192);
    assert.notEqual(requests[1].thinking?.type, 'disabled');
  } finally { await new Promise(resolve => server.close(resolve)); }
});

test('Pi rejects arbitrary tasks and unconfigured providers', async () => {
  await assert.rejects(runTask({ kind: 'shell', messages: [] }, {}), /unsupported_task/);
  await assert.rejects(runTask({ kind: 'assist', messages: [] }, {}), /unsupported_task/);
  await assert.rejects(runTask({ kind: 'extract', messages: [] }, {}), /provider_not_configured/);
});
