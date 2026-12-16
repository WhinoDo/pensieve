/**
 * T15 旧 extract 任务键：前端稳定键与 202 等待的确定性契约测试。
 *
 * 只驱动纯逻辑模块（注入请求/状态/时钟，不连网络、不调模型）：
 * - 同一用户意图（同日记同版本）重试复用同一个键；换版本/日记才换键。
 * - 202 不是完成：有界轮询到终态后才用同键重放取回已提交结果。
 * - 服务端终态失败不自动重放；超时有界；页面卸载（abort）立即停止轮询。
 */
import { expect, test } from '@playwright/test';
import {
  ExtractAbortedError,
  ExtractTimeoutError,
  type ExtractJobState,
  type KeyedExtractDeps,
  resolveExtractKey,
  runKeyedExtract,
} from '../src/api/extractJob';
import type { ExtractResult } from '../src/types/diary';

const INTENT = { diaryId: 'diary-abc', version: 3 };
const RESULT: ExtractResult = { accepted: 1, rejected: 0, rows: [], extracted_count: 1 };

function sequence(states: ExtractJobState[]) {
  const calls: string[] = [];
  let index = 0;
  return {
    calls,
    state: async (jobId: string) => {
      calls.push(jobId);
      return states[Math.min(index++, states.length - 1)] ?? 'running';
    },
  };
}

test('同一意图复用稳定键，明确的新意图才换键', () => {
  let generated = 0;
  const make = () => `key-${++generated}`;
  const first = resolveExtractKey(null, INTENT, make);
  expect(first.key).toBe('key-1');
  // 202/失败后重试（同版本）必须复用同一个键。
  expect(resolveExtractKey(first, { ...INTENT }, make).key).toBe('key-1');
  expect(generated).toBe(1);
  // 正文保存后版本推进、换日记都是新意图。
  const edited = resolveExtractKey(first, { diaryId: INTENT.diaryId, version: 4 }, make);
  expect(edited.key).toBe('key-2');
  const otherDiary = resolveExtractKey(edited, { diaryId: 'diary-other', version: 4 }, make);
  expect(otherDiary.key).toBe('key-3');
  expect(otherDiary.intent.diaryId).toBe('diary-other');
});

test('202 后轮询到 succeeded，再用同键重放取回结果', async () => {
  const requests: string[] = [];
  const jobs = sequence(['running', 'running', 'succeeded']);
  const pending: string[] = [];
  const deps: KeyedExtractDeps = {
    request: async (_intent, key) => {
      requests.push(key);
      return requests.length === 1 ? { job_id: 'job-1', status: 'running' } : RESULT;
    },
    jobState: jobs.state,
    sleep: async () => {},
    onPending: (jobId) => pending.push(jobId),
  };

  const result = await runKeyedExtract(INTENT, 'stable-key', deps);
  expect(result).toEqual(RESULT);
  // 请求两次：首次 202、终态后同键重放；键必须一致。
  expect(requests).toEqual(['stable-key', 'stable-key']);
  expect(pending).toEqual(['job-1']);
  expect(jobs.calls).toEqual(['job-1', 'job-1', 'job-1']);
});

test('202 后任务失败不重放、不当成已完成', async () => {
  const requests: string[] = [];
  const jobs = sequence(['queued', 'failed']);
  const deps: KeyedExtractDeps = {
    request: async (_intent, key) => {
      requests.push(key);
      return { job_id: 'job-2', status: 'running' };
    },
    jobState: jobs.state,
    sleep: async () => {},
  };

  await expect(runKeyedExtract(INTENT, 'stable-key', deps)).rejects.toThrow('拆解未能完成');
  expect(requests).toEqual(['stable-key']);
  expect(jobs.calls).toEqual(['job-2', 'job-2']);
});

test('页面卸载（abort）立即停止轮询，不再请求任务状态', async () => {
  const controller = new AbortController();
  const jobs = sequence(['running', 'running', 'running']);
  const deps: KeyedExtractDeps = {
    request: async () => ({ job_id: 'job-3', status: 'running' }),
    jobState: async (jobId) => {
      const state = await jobs.state(jobId);
      controller.abort();
      return state;
    },
    sleep: async () => {},
  };

  await expect(runKeyedExtract(INTENT, 'stable-key', deps, controller.signal)).rejects.toBeInstanceOf(
    ExtractAbortedError,
  );
  expect(jobs.calls).toEqual(['job-3']);
});

test('轮询有界：超过截止时间以超时结束，不无限高频轮询', async () => {
  let clock = 0;
  const jobs = sequence(['running', 'running', 'running', 'running', 'running']);
  const deps: KeyedExtractDeps = {
    request: async () => ({ job_id: 'job-4', status: 'running' }),
    jobState: jobs.state,
    intervalMs: 1000,
    deadlineMs: 2500,
    now: () => clock,
    sleep: async (ms) => {
      clock += ms;
    },
  };

  await expect(runKeyedExtract(INTENT, 'stable-key', deps)).rejects.toBeInstanceOf(ExtractTimeoutError);
  // 1000ms 间隔、2500ms 截止：最多 4 次状态请求（含首次立即读取），不无限循环。
  expect(jobs.calls).toHaveLength(4);
});
