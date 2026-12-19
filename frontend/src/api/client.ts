/**
 * 类型化 API 客户端：openapi-fetch 以 openapi-typescript 生成的 paths 类型驱动
 * 请求路径与响应形状；响应 data 在 OpenAPI 里是 `{ [key: string]: unknown }`，
 * 由 types/label.ts 的窄化函数收成具体领域类型。
 */
import { appBase, apiURL } from './base';
import createClient from 'openapi-fetch';
import type { components, paths } from './schema';
import {
  type CoverageReport,
  type GenerateBody,
  type GenerateResult,
  type LabelRow,
  type RecordItem,
  type Stats,
  isObject,
  parseCoverage,
  parseGenerateResult,
  parseRecordList,
  parseStats,
} from '../types/label';
import { type ExtractAccepted, type ExtractJobState, isExtractAccepted } from './extractJob';
import {
  type DiaryDetail,
  type DiarySummary,
  type ExtractResult,
  parseDiaryDetail,
  parseDiaryList,
  parseExtractResult,
} from '../types/diary';

export type LoginBody = components['schemas']['LoginBody'];

export const client = createClient<paths>({
  baseUrl: appBase || '/',
  credentials: 'same-origin',
  headers: { 'Content-Type': 'application/json' },
});

/** 提取 FastAPI 的 {detail} 错误文案，保持与旧版 api.js 一致的报错体验。 */
async function detailOf(response: Response, data: unknown): Promise<string> {
  if (isObject(data) && 'detail' in data) {
    const detail = data.detail;
    if (typeof detail === 'string') return detail;
  }
  return `请求失败（${response.status}）`;
}

/** 各包装器共用：error 存在时抛出带 {detail} 文案的 Error，成功时原样返回 data。 */
async function unwrap<T>(response: Response, error: unknown, data: unknown): Promise<T> {
  if (error !== undefined) throw new Error(await detailOf(response, error));
  return data as T;
}

export async function login(body: LoginBody): Promise<void> {
  const { data, error, response } = await client.POST('/api/login', { body });
  await unwrap(response, error, data);
}

export async function me(): Promise<boolean> {
  const { error, response } = await client.GET('/api/me');
  if (error !== undefined) {
    if (response.status === 401) return false;
    throw new Error(await detailOf(response, error));
  }
  return true;
}

export async function getStats(): Promise<Stats> {
  const { data, error, response } = await client.GET('/api/stats');
  return parseStats(await unwrap(response, error, data));
}

export async function getRecords(filter: 'all' | 'pending' | 'done' | 'skipped'): Promise<RecordItem[]> {
  const { data, error, response } = await client.GET('/api/records', {
    params: { query: { filter } },
  });
  return parseRecordList(await unwrap(response, error, data));
}

function rowBody(row: LabelRow): { row: Record<string, unknown> } {
  // LabelRow 是对象字面量类型别名，可安全赋给 Record<string, unknown>
  return { row: row as Record<string, unknown> };
}

export async function createRecord(row: LabelRow): Promise<void> {
  const { data, error, response } = await client.POST('/api/records', {
    body: { ...rowBody(row), skipped: false },
  });
  await unwrap(response, error, data);
}

export async function updateRecord(id: string, row: LabelRow, expectedVersion?: string): Promise<void> {
  const { data, error, response } = await client.PUT('/api/records/{record_id}', {
    params: { path: { record_id: id } },
    body: { ...rowBody(row), expected_version: expectedVersion },
  });
  await unwrap(response, error, data);
}

export async function deleteRecord(id: string, expectedVersion?: string): Promise<void> {
  const { data, error, response } = await client.DELETE('/api/records/{record_id}', {
    params: { path: { record_id: id }, query: { expected_version: expectedVersion } },
  });
  await unwrap(response, error, data);
}

export async function skipRecord(id: string, skipped: boolean, expectedVersion?: string): Promise<void> {
  const { data, error, response } = await client.POST('/api/records/{record_id}/skip', {
    params: { path: { record_id: id } },
    body: { skipped, expected_version: expectedVersion },
  });
  await unwrap(response, error, data);
}

export async function unskipRecord(id: string, expectedVersion?: string): Promise<void> {
  const { data, error, response } = await client.POST('/api/records/{record_id}/unskip', {
    params: { path: { record_id: id }, query: { expected_version: expectedVersion } },
  });
  await unwrap(response, error, data);
}

export async function seedLife(): Promise<{ added: number; skipped: number }> {
  const { data, error, response } = await client.POST('/api/seed/life');
  const payload = await unwrap(response, error, data);
  if (
    !isObject(payload) ||
    typeof payload.added !== 'number' ||
    typeof payload.skipped !== 'number'
  ) {
    throw new Error('种子接口返回结构异常');
  }
  return { added: payload.added, skipped: payload.skipped };
}

export async function generate(body: GenerateBody): Promise<GenerateResult> {
  const { data, error, response } = await client.POST('/api/generate', { body });
  return parseGenerateResult(await unwrap(response, error, data));
}

export async function coverage(): Promise<CoverageReport> {
  const { data, error, response } = await client.GET('/api/coverage');
  return parseCoverage(await unwrap(response, error, data));
}

// —— 日记：旧版兼容（DiaryPage），新写作走 features/writing/api ————
// 旧路由与 OpenAPI 类型耦合松，直接 fetch 保证兼容。

async function rawJSON<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(apiURL(url), {
      credentials: 'same-origin',
      ...init,
      headers: { 'Content-Type': 'application/json', ...Object.fromEntries(new Headers(init?.headers)) },
    });
  } catch {
    // fetch 自身失败（离线 / DNS / 中断）时与其它接口保持一致的中文报错。
    throw new Error('网络请求失败，请检查网络后重试');
  }
  const text = await res.text().catch(() => {
    throw new Error('网络请求失败，请检查网络后重试');
  });
  let data: unknown = null;
  if (text.trim() !== '') {
    try {
      data = JSON.parse(text) as unknown;
    } catch {
      // 非 JSON 体：错误响应按 HTTP 状态兜底；成功响应必须显式报解析错误，
      // 避免把 HTML 错误页 / 截断 JSON 静默成空结果。
      if (res.ok) throw new Error(`接口返回了无法解析的内容（${res.status}）`);
    }
  }
  if (!res.ok) {
    const detail = isObject(data) && 'detail' in data ? data.detail : null;
    const message =
      typeof detail === 'string'
        ? detail
        : isObject(detail) && typeof detail.message === 'string'
          ? detail.message
          : `请求失败（${res.status}）`;
    throw new Error(message);
  }
  return data as T;
}

export async function listDiaries(): Promise<DiarySummary[]> {
  const data = await rawJSON<unknown>('/api/diaries');
  return parseDiaryList(data);
}

export async function getDiary(id: string): Promise<DiaryDetail> {
  const data = await rawJSON<unknown>(`/api/diaries/${encodeURIComponent(id)}`);
  return parseDiaryDetail(data);
}

export async function createDiary(body: {
  diary_date: string;
  content: string;
}): Promise<DiaryDetail> {
  const data = await rawJSON<unknown>('/api/diaries', {
    method: 'POST',
    body: JSON.stringify(body),
  });
  return parseDiaryDetail(data);
}

export async function updateDiary(id: string, content: string, expectedVersion: number): Promise<DiaryDetail> {
  const data = await rawJSON<unknown>(`/api/diaries/${encodeURIComponent(id)}`, {
    method: 'PUT',
    body: JSON.stringify({ content, expected_version: expectedVersion }),
  });
  return parseDiaryDetail(data);
}

export async function deleteDiary(id: string, expectedVersion: number): Promise<void> {
  await rawJSON<unknown>(
    `/api/diaries/${encodeURIComponent(id)}?expected_version=${encodeURIComponent(String(expectedVersion))}`,
    { method: 'DELETE' },
  );
}

export async function archiveDiary(
  id: string,
  archived: boolean,
): Promise<{ diary_id: string; archived_at: string | null }> {
  const res = await rawJSON<{ diary_id: string; archived_at?: string | null }>(
    `/api/diaries/${encodeURIComponent(id)}/state`,
    {
      method: 'PUT',
      body: JSON.stringify({ archived }),
    },
  );
  if (Boolean(res.archived_at) !== archived) {
    throw new Error('本地后台服务尚未加载新版归档接口，请完全退出 Pensieve（⌘Q）后重新打开应用');
  }
  return { diary_id: res.diary_id, archived_at: res.archived_at ?? null };
}

export async function withdrawDiary(
  id: string,
  expectedVersion: number,
  reason?: string,
): Promise<{ ok: boolean; diary_id: string; affected_items: number }> {
  return rawJSON<{ ok: boolean; diary_id: string; affected_items: number }>(
    `/api/diaries/${encodeURIComponent(id)}/withdraw`,
    {
      method: 'POST',
      body: JSON.stringify({
        expected_version: expectedVersion,
        ...(reason ? { reason } : {}),
      }),
    },
  );
}

export async function purgeDiary(
  id: string,
  expectedVersion: number,
  scope: 'all' | 'content_only' = 'all',
): Promise<{ ok: boolean; scope: string; affected_items: number }> {
  return rawJSON<{ ok: boolean; scope: string; affected_items: number }>(
    `/api/diaries/${encodeURIComponent(id)}/purge`,
    {
      method: 'POST',
      body: JSON.stringify({
        scope,
        confirm: true,
        expected_version: expectedVersion,
      }),
    },
  );
}

export async function extractDiary(
  id: string,
  expectedVersion: number,
  idempotencyKey?: string,
  signal?: AbortSignal,
): Promise<ExtractResult | ExtractAccepted> {
  const data = await rawJSON<unknown>(`/api/diaries/${encodeURIComponent(id)}/extract`, {
    method: 'POST',
    signal,
    // 拆解必须携带读取时的日记 version：服务端在模型返回后会用同一业务事务
    // 复查版本/来源，拆解期间被改正文、撤回或删除的结果整批拒绝。
    // idempotency_key 是同一用户意图的稳定任务键：丢响应/202 轮询后的重试
    // 复用同一个键，服务端才能重放已提交结果而不是再次调用模型。
    body: JSON.stringify({
      expected_version: expectedVersion,
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
  });
  if (isExtractAccepted(data)) return data;
  return parseExtractResult(data);
}

/** 既有任务快照接口：仅读取状态，用于 202 后的有界轮询。 */
export async function extractJobState(jobId: string, signal?: AbortSignal): Promise<ExtractJobState> {
  const data = await rawJSON<unknown>(`/api/jobs/${encodeURIComponent(jobId)}`, { signal });
  if (!isObject(data) || typeof data.status !== 'string' ||
      !['queued', 'running', 'succeeded', 'failed', 'cancelled', 'stale'].includes(data.status)) {
    throw new Error('任务状态接口返回结构异常');
  }
  return data.status as ExtractJobState;
}
