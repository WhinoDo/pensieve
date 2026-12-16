import { expect, test } from '@playwright/test';
import { ExtractAbortedError, ExtractTimeoutError, runKeyedExtract } from '../src/api/extractJob';
import type { ExtractResult } from '../src/types/diary';

const intent = { diaryId: 'synthetic', version: 1 };
const result: ExtractResult = { accepted: 0, rejected: 0, rows: [], extracted_count: 0 };

test('已取消的意图不再发请求', async () => {
  const controller = new AbortController(); controller.abort();
  let requests = 0;
  await expect(runKeyedExtract(intent, 'key', {
    request: async () => { requests++; return result; }, jobState: async () => 'succeeded',
  }, controller.signal)).rejects.toBeInstanceOf(ExtractAbortedError);
  expect(requests).toBe(0);
});

for (const phase of ['first', 'replay']) {
  test(`取消后的迟到 ${phase} 成功响应不会交给页面`, async () => {
    const controller = new AbortController(); let requests = 0;
    await expect(runKeyedExtract(intent, 'key', {
      request: async () => {
        requests++;
        if (phase === 'replay' && requests === 1) return { job_id: 'job', status: 'running' };
        controller.abort(); return result;
      }, jobState: async () => 'succeeded',
    }, controller.signal)).rejects.toBeInstanceOf(ExtractAbortedError);
  });
}

test('状态网络请求不返回时仍有截止时间', async () => {
  test.setTimeout(1500);
  await expect(runKeyedExtract(intent, 'key', {
    request: async () => ({ job_id: 'job', status: 'running' }),
    jobState: () => new Promise(() => {}), deadlineMs: 25,
  })).rejects.toBeInstanceOf(ExtractTimeoutError);
});
