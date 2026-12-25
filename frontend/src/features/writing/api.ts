/**
 * 写作域 API：草稿、提交、模板、任务。
 * 新增端点暂未进 OpenAPI 生成链路，此处以 fetch 直连并在边界做窄化。
 */

import { apiURL } from '../../api/base';
import { extractApiErrorDetail } from '../../api/client';
import { isObject } from '../../types/guards';
import type { components } from '../../api/schema';

export type Draft = {
  diary_id: string;
  body: string;
  draft_version: number;
  device_id: string | null;
  updated_at: string;
};

export type DiaryIdentity = {
  id: string;
  diary_date: string;
  content: string;
  created_at: string;
  updated_at: string;
  draft?: Draft | null;
  created?: boolean;
};

export type SubmitResult = {
  ok: boolean;
  draft: Draft;
  revision_id: string;
  revision_no: number;
  body_hash: string;
  job_id: string;
  job_status: string;
};

export type JobSnapshot = {
  id: string;
  kind: string;
  status: string;
  attempts: number;
  max_attempts: number;
  error_code: string | null;
  error_detail: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
};

export type JobEvent = {
  event_id: string;
  job_id: string;
  kind: string;
  status: string;
  revision_id: string | null;
  error_code: string | null;
  created_at: string;
};

export type ConflictError = {
  status: 409;
  serverDraft: Draft | null;
  message: string;
};

export type SubmitError = {
  /** 0=网络失败/超时，409=版本冲突，422=结构未就绪，其余为 HTTP 状态码 */
  status: number;
  message: string;
  problems?: string[];
  serverDraft?: Draft | null;
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // 调用方信号与 15s 超时取并集：传入 signal 也不能丢掉超时保证
  const signal = init?.signal ? AbortSignal.any([init.signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000);
  const response = await fetch(apiURL(path), {
    ...init,
    credentials: 'same-origin',
    // 合并而非覆盖：...init 之后写 headers，调用方传 headers 会整体顶掉默认的
    // Content-Type，带 body 的 POST 就会缺类型头被服务端拒。
    headers: { 'Content-Type': 'application/json', ...Object.fromEntries(new Headers(init?.headers).entries()) },
    signal,
  }).catch(() => {
    // 区分超时（TimeoutError）、调用方主动取消与真实网络失败，并抛真正的 Error
    const reason = signal.reason;
    const message = reason instanceof Error && reason.name === 'TimeoutError'
      ? '请求超时，内容已留在此设备，请重试。'
      : init?.signal?.aborted
        ? '请求已取消。'
        : '网络连接失败，内容已留在此设备，请检查网络后重试。';
    throw Object.assign(new Error(message), { status: 0 }) as SubmitError;
  });
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = isObject(data) && 'detail' in data ? data.detail : null;
    if (response.status === 409 && isObject(detail)) {
      const err: ConflictError = {
        status: 409,
        message: typeof detail.message === 'string' ? detail.message : '版本冲突',
        serverDraft: (detail.server_draft as Draft | null) ?? null,
      };
      throw err;
    }
    if (response.status === 422 && isObject(detail)) {
      const err: SubmitError = {
        status: 422,
        message: typeof detail.message === 'string' ? detail.message : '文档结构未就绪',
        problems: Array.isArray(detail.problems) ? (detail.problems as string[]) : [],
      };
      throw err;
    }
    const message = extractApiErrorDetail(data) ?? `请求失败（${response.status}）`;
    const err: SubmitError = { status: response.status, message };
    throw err;
  }
  // 响应为空/结构异常时给出可读错误，而不是把 null 强转成 T 后在调用方深处崩掉
  if (!isObject(data)) {
    throw Object.assign(new Error('服务响应结构异常，请重试'), { status: 0 }) as SubmitError;
  }
  return data as T;
}

export type DiaryState = {
  mood: string | null;
  energy: string | null;
  archived_at?: string | null;
  updated_at?: string | null;
};

export function getTodayDiary(date?: string): Promise<{
  diary_date: string;
  diary: DiaryIdentity | null;
  draft: Draft | null;
  state?: DiaryState;
  template: string;
}> {
  return request(`/api/diaries/today${date ? `?diary_date=${encodeURIComponent(date)}` : ''}`);
}

export function saveDiaryState(
  diaryId: string,
  state: { mood?: string | null; energy?: string | null; archived?: boolean },
): Promise<DiaryState & { diary_id: string }> {
  return request(`/api/diaries/${encodeURIComponent(diaryId)}/state`, {
    method: 'PUT',
    body: JSON.stringify(state),
  });
}

export function ensureDiary(diaryDate?: string): Promise<DiaryIdentity> {
  return request('/api/diaries/ensure', {
    method: 'POST',
    body: JSON.stringify(diaryDate ? { diary_date: diaryDate } : {}),
  });
}

export function saveDraft(
  diaryId: string,
  body: string,
  expectedVersion: number | null,
  deviceId?: string,
): Promise<Draft> {
  return request(`/api/diaries/${encodeURIComponent(diaryId)}/draft`, {
    method: 'PUT',
    body: JSON.stringify({
      body,
      expected_version: expectedVersion,
      device_id: deviceId ?? null,
    }),
  });
}

export type AcceptedSpan = { start: number; end: number; text: string; suggestion_id: string };

export function submitDiary(
  diaryId: string,
  body: string,
  expectedVersion?: number | null,
  acceptedSpans: AcceptedSpan[] = [],
  captureMode: 'template' | 'freeform' = 'freeform',
): Promise<SubmitResult> {
  return request(`/api/diaries/${encodeURIComponent(diaryId)}/submit`, {
    method: 'POST',
    body: JSON.stringify({
      body,
      expected_version: expectedVersion ?? null,
      accepted_spans: acceptedSpans,
      capture_mode: captureMode,
    }),
  });
}

export function getJob(jobId: string): Promise<JobSnapshot> {
  return request(`/api/jobs/${encodeURIComponent(jobId)}`);
}

/** 重试一次失败的整理任务。 */
export function retryJob(jobId: string): Promise<unknown> {
  return request(`/api/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' });
}

export type DiaryRevision = {
  id: string;
  diary_id: string;
  revision_no: number;
  body_hash: string;
  template_version: string | null;
  template_date: string | null;
  submitted_at: string;
  chars: number;
};

export type DiaryRevisionDetail = DiaryRevision & {
  raw_text: string;
};

export async function listDiaryRevisions(
  diaryId: string,
  signal?: AbortSignal,
): Promise<DiaryRevision[]> {
  const res = await request<{ revisions?: DiaryRevision[] }>(
    `/api/diaries/${encodeURIComponent(diaryId)}/revisions`,
    { signal },
  );
  return Array.isArray(res.revisions) ? res.revisions : [];
}

export async function getDiaryRevisionDetail(
  diaryId: string,
  revisionId: string,
  signal?: AbortSignal,
): Promise<DiaryRevisionDetail> {
  const res = await request<{ revision: DiaryRevisionDetail }>(
    `/api/diaries/${encodeURIComponent(diaryId)}/revisions/${encodeURIComponent(revisionId)}`,
    { signal },
  );
  return res.revision;
}

/** 订阅任务事件流（SSE）。 */
export function openEventStream(): EventSource {
  return new EventSource(apiURL('/api/events'), { withCredentials: true });
}

export type Capture = components['schemas']['CaptureRequest'];
export type Captured = components['schemas']['CaptureResponse'];
export type Insights = components['schemas']['InsightsResponse'];
export type Judgment = components['schemas']['JudgmentCase'];
/**
 * 批量案例读取的共享线模型：组件名与后端生成模型一致，生成物由 Root 统一产出。
 * 这里只做类型引用，不复制第二套同义结构。
 */
export type JudgmentBatchRequest = components['schemas']['JudgmentBatchRequest'];
export type JudgmentBatchResponse = components['schemas']['JudgmentBatchResponse'];
export type JudgmentBatchError = components['schemas']['JudgmentBatchError'];
/** 批量读取错误码：取自生成模型的 code 联合。 */
export type JudgmentBatchErrorCode = JudgmentBatchError['code'];
export const capture = (id: string, body: Capture) => request<Captured>(`/api/diaries/${encodeURIComponent(id)}/capture`, { method: 'POST', body: JSON.stringify(body) });
/** 读取整理洞察；可选 signal 让导航/卸载/新提交能中断在途请求。 */
export const insights = (id: string, revision: string, signal?: AbortSignal) => request<Insights>(`/api/diaries/${encodeURIComponent(id)}/insights?revision_id=${encodeURIComponent(revision)}`, { signal });
export const judgment = (id: string) => request<Judgment>(`/api/judgment-cases/${encodeURIComponent(id)}`);

export type CasePreview = components['schemas']['CasePreviewResponse'];
export type ExportPreview = components['schemas']['ExportPreviewResponse'];
export type ExportResult = components['schemas']['ExportResponse'];
export const answerJudgment = (
  item: Judgment,
  action: 'select' | 'skip' | 'uncertain' | 'need_more_information',
  option?: string,
) =>
  request<Judgment>(`/api/judgment-cases/${encodeURIComponent(item.case_id)}/answers`, {
    method: 'POST',
    body: JSON.stringify({
      answer: {
        expected_case_version: item.case_version,
        question_id: item.question.question_id,
        question_version: item.question.question_version,
        options_version: item.question.options_version,
        action,
        ...(action === 'select' ? { option_id: option } : {}),
      },
    }),
  });
export const reviewJudgment = (item: Judgment, action: 'approve' | 'reject' | 'revoke', training = false) => request<Judgment>(`/api/judgment-cases/${encodeURIComponent(item.case_id)}/review`, { method: 'POST', body: JSON.stringify({ expected_version: item.case_version, action, usage: { assistance: false, training } }) });
export const previewJudgment = (item: Judgment) => request<CasePreview>(`/api/judgment-cases/${encodeURIComponent(item.case_id)}/preview?case_version=${encodeURIComponent(String(item.case_version))}&target_format=agentjev`);
export type JudgmentStatusCounts = {
  total: number;
  todo: number;
  approved: number;
  rejected: number;
};

export type JudgmentListResponse = {
  total: number;
  filtered_total?: number;
  status_counts?: JudgmentStatusCounts;
  cases: { case: Judgment; source_state: string }[];
};

/** 判断案例分页大小：请求参数与 JudgmentDataset 的分页展示共用，避免两处漂移。 */
export const JUDGMENT_PAGE_SIZE = 10;
export const listJudgments = (
  offset: number,
  statusFilter: 'all' | 'todo' | 'approved' = 'all',
) =>
  request<JudgmentListResponse>(
    `/api/judgment-cases?offset=${offset}&limit=${JUDGMENT_PAGE_SIZE}${
      statusFilter !== 'all' ? `&status_filter=${encodeURIComponent(statusFilter)}` : ''
    }`,
  );
export const previewJudgmentExport = () => request<ExportPreview>('/api/dataset-exports/preview', { method: 'POST', body: JSON.stringify({ filters: { case_ids: null, task: null }, target_format: 'agentjev', partition_protocol: 'judgment-groups/1' }) });
export const createJudgmentExport = (preview: ExportPreview) => request<ExportResult>('/api/dataset-exports', { method: 'POST', body: JSON.stringify({ membership_hash: preview.membership_hash, expected_eligibility_version: preview.eligibility_version }) });

/**
 * 批量案例读取：窄传输入口与失败模型。
 *
 * 既有 request() 对 409/422 抛普通对象并丢掉 detail.code，不能直接假定新批量路径
 * 已有可靠的 Error 语义，因此这里单独收敛成真正的 Error：带状态码、错误码与失败分类，
 * 并且把调用方取消与超时/网络失败区分开。request() 的其它调用行为保持不变。
 */

/** 批量读取单页超时（与既有 15 秒请求超时一致）。 */
const JUDGMENT_BATCH_TIMEOUT_MS = 15_000;

/** 批量读取的失败分类。 */
export type JudgmentBatchFailure = 'cancelled' | 'timeout' | 'network' | 'http' | 'protocol';

/**
 * 批量读取失败。
 *
 * `retryable` 是服务端声明的值，只用于展示；是否重试由各调用点的显式白名单决定，
 * 不能仅凭服务端 retryable=true 扩大自动重试范围。
 */
export class JudgmentBatchReadError extends Error {
  readonly failure: JudgmentBatchFailure;
  readonly status: number | null;
  readonly code: JudgmentBatchErrorCode | null;
  readonly retryable: boolean;
  constructor(failure: JudgmentBatchFailure, message: string, options?: { status?: number | null; code?: JudgmentBatchErrorCode | null; retryable?: boolean; cause?: unknown }) {
    super(message);
    this.name = 'JudgmentBatchReadError';
    this.failure = failure;
    this.status = options?.status ?? null;
    this.code = options?.code ?? null;
    this.retryable = options?.retryable ?? false;
    if (options?.cause !== undefined) this.cause = options.cause;
  }
}

/**
 * 错误 code 取自生成模型的字面量联合；运行期按字符串比较，
 * 避免生成枚举的具体成员变化影响控制流（取值来源仍是生成模型）。
 */
function toBatchCode(value: string): JudgmentBatchErrorCode {
  return value as JudgmentBatchErrorCode;
}

function defaultBatchHttpMessage(status: number): string {
  if (status === 404) return '整理结果不存在或已失效，请刷新结果重试。';
  if (status === 409) return '整理结果已变化，请刷新结果重试。';
  if (status === 500) return '服务端读取整理结果失败，请稍后重试。';
  return `读取整理结果失败（${status}）。`;
}

/**
 * 从未知响应体收敛出批量读取失败。
 *
 * 422 一律归为 invalid_request 并给固定文案，不回显框架校验输入；
 * 401 保留既有鉴权形状（detail 是字符串）；其余取结构化 detail 的 code/message。
 */
function batchHttpError(status: number, parsed: unknown): JudgmentBatchReadError {
  const detail = isObject(parsed) && 'detail' in parsed ? parsed.detail : undefined;
  if (status === 422) {
    return new JudgmentBatchReadError('http', '请求参数不合法，无法读取整理结果。', { status, code: toBatchCode('invalid_request') });
  }
  if (status === 401) {
    const message = typeof detail === 'string' && detail ? detail : '登录已失效，请重新登录。';
    return new JudgmentBatchReadError('http', message, { status });
  }
  if (isObject(detail) && typeof detail.code === 'string') {
    const message = typeof detail.message === 'string' && detail.message ? detail.message : defaultBatchHttpMessage(status);
    const retryable = typeof detail.retryable === 'boolean' ? detail.retryable : false;
    return new JudgmentBatchReadError('http', message, { status, code: toBatchCode(detail.code), retryable });
  }
  if (typeof detail === 'string' && detail) {
    return new JudgmentBatchReadError('http', detail, { status });
  }
  return new JudgmentBatchReadError('http', defaultBatchHttpMessage(status), { status });
}

function safeJsonParse(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

/** 取消与超时必须可区分：调用方取消优先，其次 15 秒超时，最后才是网络失败。 */
function batchTransportFailure(cause: unknown, signal: AbortSignal | undefined, timeout: AbortSignal): JudgmentBatchReadError {
  if (signal?.aborted) return new JudgmentBatchReadError('cancelled', '读取已取消。', { cause });
  if (timeout.aborted) return new JudgmentBatchReadError('timeout', '读取结果超时，请重试。', { cause });
  return new JudgmentBatchReadError('network', '网络连接失败，请检查网络后重试。', { cause });
}

/**
 * 批量案例读取的单页传输。
 *
 * 只负责传输与失败收敛：成功时返回原始 JSON（由调用方做运行时校验），
 * 失败时抛 JudgmentBatchReadError。
 */
export async function postJudgmentBatchPage(runId: string, body: JudgmentBatchRequest, signal?: AbortSignal): Promise<unknown> {
  const timeout = AbortSignal.timeout(JUDGMENT_BATCH_TIMEOUT_MS);
  const combined = signal ? AbortSignal.any([signal, timeout]) : timeout;
  let response: Response;
  try {
    response = await fetch(apiURL(`/api/processing/${encodeURIComponent(runId)}/cases/batch`), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: combined,
    });
  } catch (cause) {
    throw batchTransportFailure(cause, signal, timeout);
  }
  let text: string;
  try {
    text = await response.text();
  } catch (cause) {
    throw batchTransportFailure(cause, signal, timeout);
  }
  const parsed = text ? safeJsonParse(text) : null;
  if (!response.ok) throw batchHttpError(response.status, parsed);
  return parsed;
}
