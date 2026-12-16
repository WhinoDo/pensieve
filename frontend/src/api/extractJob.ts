/**
 * 旧 `/api/diaries/{id}/extract` 的任务键与 202 等待逻辑（T15 旧 extract 任务键）。
 *
 * 与 React/浏览器解耦：纯函数 + 注入的请求/状态/时钟，便于用合成数据验证
 * 「同一意图重试复用同一键」「202 轮询到终态后再用同键取回结果」「失败/超时
 * 不把 202 当完成」「卸载（abort）后停止轮询」。真实运行仍交 Root。
 */
import { type ExtractResult } from '../types/diary';

/** 服务端活跃租约的 202：只代表任务在跑，不是已完成。 */
export type ExtractAccepted = { job_id: string; status: 'running' };

export type ExtractJobState = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'stale';

export type ExtractIntent = { diaryId: string; version: number };

/** 已发出的用户意图与其稳定键；键在 202/丢响应/失败后仍复用。 */
export type PendingExtractKey = { intent: ExtractIntent; key: string };

export class ExtractAbortedError extends Error {}
export class ExtractTimeoutError extends Error {}

export function isExtractAccepted(value: unknown): value is ExtractAccepted {
  if (typeof value !== 'object' || value === null) return false;
  const record = value as Record<string, unknown>;
  return typeof record.job_id === 'string' && record.status === 'running';
}

/**
 * 同一用户意图（同日记、同读取版本）复用同一个键；只有明确的新意图
 * （换日记、正文保存后版本变化）才生成新键。`generate` 由调用方提供，
 * 测试可注入确定性实现。
 */
export function resolveExtractKey(
  pending: PendingExtractKey | null,
  intent: ExtractIntent,
  generate: () => string,
): PendingExtractKey {
  if (
    pending &&
    pending.intent.diaryId === intent.diaryId &&
    pending.intent.version === intent.version
  ) {
    return pending;
  }
  return { intent, key: generate() };
}

function defaultSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new ExtractAbortedError('已取消'));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(new ExtractAbortedError('已取消'));
    }
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

export type KeyedExtractDeps = {
  request: (intent: ExtractIntent, key: string, signal?: AbortSignal) => Promise<ExtractResult | ExtractAccepted>;
  jobState: (jobId: string, signal?: AbortSignal) => Promise<ExtractJobState | null>;
  /** 202 后第一次轮询前的等待节奏（默认 1s，页面卸载时 abort）。 */
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
  now?: () => number;
  intervalMs?: number;
  deadlineMs?: number;
  /** 收到 202 时通知 UI；不把 pending 当完成。 */
  onPending?: (jobId: string) => void;
};

const RETRY_MESSAGE = '拆解未能完成，请稍后重试';

/**
 * 执行一次键控拆解：请求 →（202 时）有界轮询到终态 → 用同键重放取回结果。
 *
 * - 终态 `succeeded` 才用同键重放；重放是幂等的存储结果，不会再调模型。
 * - 终态失败直接报错，不自动重放（避免把失败当成功或无限重试）。
 * - `signal` abort（页面卸载）立即停止轮询并抛出 `ExtractAbortedError`。
 * - 超过 `deadlineMs` 抛 `ExtractTimeoutError`；调用方保留同一个键以便继续等待。
 */
export async function runKeyedExtract(
  intent: ExtractIntent,
  key: string,
  deps: KeyedExtractDeps,
  signal?: AbortSignal,
): Promise<ExtractResult> {
  if (signal?.aborted) throw new ExtractAbortedError('已取消');
  const controller = new AbortController();
  const cancel = () => controller.abort(new ExtractAbortedError('已取消'));
  signal?.addEventListener('abort', cancel, { once: true });
  const timer = setTimeout(
    () => controller.abort(new ExtractTimeoutError('拆解超时，请稍后重试')),
    deps.deadlineMs ?? 130_000,
  );
  const check = () => { if (controller.signal.aborted) throw controller.signal.reason; };
  let rejectCancelled: () => void = () => {};
  const cancelled = new Promise<never>((_resolve, reject) => {
    rejectCancelled = () => reject(controller.signal.reason);
    controller.signal.addEventListener('abort', rejectCancelled, { once: true });
  });
  const run = async () => {
    const first = await deps.request(intent, key, controller.signal);
    check();
    if (!isExtractAccepted(first)) return first;
    deps.onPending?.(first.job_id);
    const state = await waitForJob(first.job_id, deps, controller.signal);
    check();
    if (state !== 'succeeded') throw new Error(RETRY_MESSAGE);
    const replay = await deps.request(intent, key, controller.signal);
    check();
    if (!isExtractAccepted(replay)) return replay;
    throw new Error('拆解仍在进行，请稍后刷新');
  };
  try {
    return await Promise.race([run(), cancelled]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
    controller.signal.removeEventListener('abort', rejectCancelled);
    controller.abort();
  }
}

async function waitForJob(
  jobId: string,
  deps: KeyedExtractDeps,
  signal?: AbortSignal,
): Promise<ExtractJobState> {
  const interval = deps.intervalMs ?? 1000;
  const deadline = deps.deadlineMs ?? 130_000;
  const now = deps.now ?? Date.now;
  const sleep = deps.sleep ?? defaultSleep;
  const startedAt = now();
  for (;;) {
    if (signal?.aborted) throw new ExtractAbortedError('已取消');
    const state = await deps.jobState(jobId, signal);
    if (state === null) throw new Error('拆解任务不存在，请重新发起');
    if (state !== 'queued' && state !== 'running') return state;
    if (now() - startedAt >= deadline) throw new ExtractTimeoutError('拆解超时，请稍后重试');
    await sleep(interval, signal);
  }
}
