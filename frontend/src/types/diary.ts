/**
 * 日记领域类型：/api/diaries* 响应在 OpenAPI 里同为
 * `{ [key: string]: unknown }`，这里按 server/plugins/diary.py 的返回结构
 * 在边界处窄化（与 types/label.ts 同一套守卫风格）。
 */
import { type LabelRow, isObject, isLabelRow } from './label';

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

/** 该日记已拆出的场景摘要（详情接口返回；与标注页记录一一对应）。 */
export type ExtractedRowSummary = {
  id: string;
  workflow: string;
  current_goal: string | null;
  reviewed: boolean;
};

export type DiaryDetail = DiarySummary & {
  content: string;
  extracted_rows: ExtractedRowSummary[];
};

/** 拆解结果：入库后的待审核场景行（source=reconstructed）+ 计数。 */
export type ExtractResult = {
  accepted: number;
  rejected: number;
  rows: LabelRow[];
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
  // 不静默丢弃畸形条目：单条结构异常直接报错并带下标，避免行无提示地消失。
  return payload.diaries.map((item, index) => {
    if (!isDiarySummary(item)) {
      throw new Error(`日记列表接口返回结构异常（第 ${index + 1} 条）`);
    }
    return item;
  });
}

function isExtractedRow(value: unknown): value is ExtractedRowSummary {
  if (!isObject(value)) return false;
  return (
    typeof value.id === 'string' &&
    typeof value.workflow === 'string' &&
    (value.current_goal === null || typeof value.current_goal === 'string') &&
    typeof value.reviewed === 'boolean'
  );
}

export function parseDiaryDetail(payload: unknown): DiaryDetail {
  if (!isObject(payload)) throw new Error('日记详情接口返回结构异常');
  const { content, extracted_rows } = payload;
  if (
    typeof content !== 'string' ||
    !Array.isArray(extracted_rows) ||
    !isDiarySummary(payload)
  ) {
    throw new Error('日记详情接口返回结构异常');
  }
  return { ...payload, extracted_rows: extracted_rows.filter(isExtractedRow) } as DiaryDetail;
}

export function parseExtractResult(payload: unknown): ExtractResult {
  if (
    !isObject(payload) ||
    !Array.isArray(payload.rows) ||
    typeof payload.accepted !== 'number' ||
    typeof payload.rejected !== 'number' ||
    typeof payload.extracted_count !== 'number'
  ) {
    throw new Error('拆解接口返回结构异常');
  }
  return {
    accepted: payload.accepted,
    rejected: payload.rejected,
    rows: payload.rows.filter(isLabelRow),
    extracted_count: payload.extracted_count,
  };
}
