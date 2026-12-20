/**
 * 类型化核心客户端：负责会话认证、服务元信息与日记列表/生命周期操作。
 * 写作、实时思考图谱、资料库与数据集子域分别位于 src/features/<domain>/api.ts。
 */
import { appBase, apiURL } from './base';
import createClient from 'openapi-fetch';
import type { components, paths } from './schema';
import { isObject } from '../types/guards';
import { type DiarySummary, parseDiaryList } from '../types/diary';

export type LoginBody = components['schemas']['LoginBody'];

export interface ServiceMetaInfo {
  name: string;
  version: string;
  plugins: string[];
  uptime_seconds: number;
}

export const client = createClient<paths>({
  baseUrl: appBase || '/',
  credentials: 'same-origin',
  headers: { 'Content-Type': 'application/json' },
});

/** 提取 FastAPI 的 {detail} 错误文案。 */
async function detailOf(response: Response, data: unknown): Promise<string> {
  if (isObject(data) && 'detail' in data) {
    const detail = data.detail;
    if (typeof detail === 'string') return detail;
  }
  return `请求失败（${response.status}）`;
}

async function unwrap<T>(response: Response, error: unknown, data: unknown): Promise<T> {
  if (error !== undefined) throw new Error(await detailOf(response, error));
  return data as T;
}

export async function login(body: LoginBody): Promise<void> {
  const { data, error, response } = await client.POST('/api/login', { body });
  await unwrap(response, error, data);
}

export async function logout(): Promise<void> {
  const { data, error, response } = await client.POST('/api/logout');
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

export async function fetchServiceMeta(signal?: AbortSignal): Promise<ServiceMetaInfo> {
  const raw = await rawJSON<unknown>('/api/meta', { signal });
  if (!isObject(raw)) {
    throw new Error('服务诊断接口返回结构异常');
  }
  return {
    name: typeof raw.name === 'string' ? raw.name : 'pensieve',
    version: typeof raw.version === 'string' ? raw.version : 'unknown',
    plugins: Array.isArray(raw.plugins) ? raw.plugins.filter((p): p is string => typeof p === 'string') : [],
    uptime_seconds: typeof raw.uptime_seconds === 'number' ? raw.uptime_seconds : 0,
  };
}

async function rawJSON<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(apiURL(url), {
      credentials: 'same-origin',
      ...init,
      headers: { 'Content-Type': 'application/json', ...Object.fromEntries(new Headers(init?.headers)) },
    });
  } catch {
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
