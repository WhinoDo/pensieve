/**
 * 日记领域类型：/api/diaries* 响应在 OpenAPI 里为 `{ [key: string]: unknown }`，
 * 这里按 server/plugins/diary.py 的返回结构在边界处窄化。
 */
import { isObject } from './guards';

/** 日记列表项：content 只给预览与字数，全文走详情接口。 */
export type DiarySummary = {
  id: string;
  diary_date: string;
  content_preview: string;
  chars: number;
  last_extracted_at: string | null;
  extracted_count: number;
  created_at: string;
  updated_at: string;
  /** 同步投影的日记版本：PUT/DELETE/purge 的 CAS 令牌。 */
  version: number;
  /** 是否已撤回来源（保留原文但退出数据集与旁路召回）。 */
  withdrawn?: boolean;
  /** 工作区归档时间戳（null/undefined 表示活跃）。 */
  archived_at?: string | null;
};

/** 拆解结果：供 extractJob 幂等任务键与 202 轮询契约复用。 */
export type ExtractResult = {
  accepted: number;
  rejected: number;
  rows: Record<string, unknown>[];
  extracted_count: number;
};

function isDiarySummary(value: unknown): value is DiarySummary {
  if (!isObject(value)) return false;
  return (
    typeof value.id === 'string' &&
    typeof value.diary_date === 'string' &&
    typeof value.content_preview === 'string' &&
    typeof value.chars === 'number' &&
    typeof value.extracted_count === 'number' &&
    typeof value.created_at === 'string' &&
    typeof value.updated_at === 'string' &&
    typeof value.version === 'number' &&
    (value.last_extracted_at === null || typeof value.last_extracted_at === 'string') &&
    (value.withdrawn === undefined || typeof value.withdrawn === 'boolean') &&
    (value.archived_at === undefined || value.archived_at === null || typeof value.archived_at === 'string')
  );
}

export function parseDiaryList(payload: unknown): DiarySummary[] {
  if (!isObject(payload) || !Array.isArray(payload.diaries)) {
    throw new Error('日记列表接口返回结构异常');
  }
  return payload.diaries.map((item, index) => {
    if (!isDiarySummary(item)) {
      throw new Error(`日记列表接口返回结构异常（第 ${index + 1} 条）`);
    }
    return item;
  });
}
