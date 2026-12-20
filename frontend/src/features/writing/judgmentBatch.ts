/**
 * 批量案例读取：固定清单分页、逐页校验与有界重试。
 *
 * 输入是冻结的 processing 身份与本次 insights 的完整有序 case_refs，
 * 输出是收齐并逐项校验后的全部案例与末页 processing 事实。
 * 只有全部成功才 resolve；失败或取消时丢弃局部收集，不暴露半份结果。
 *
 * 每页都发完整清单（不是切片），因为服务端按清单核对身份与摘要；
 * 清单重复传输的代价是 O(N × ceil(N/20))，这是本轮不做持久快照游标的取舍。
 */

import { isObject } from '../../types/guards';
import {
  JudgmentBatchReadError,
  postJudgmentBatchPage,
  type Judgment,
  type JudgmentBatchRequest,
  type JudgmentBatchResponse,
} from './api';
import type { components } from '../../api/schema';

type CaseRef = components['schemas']['CaseRef'];
type ProcessingResponse = components['schemas']['ProcessingResponse'];

/** 单页 payload 上限：服务端固定 20。这是页上限，不是结果总数上限。 */
export const BATCH_PAGE_SIZE = 20;
/** 单页暂时故障后的重试等待。 */
export const BATCH_RETRY_DELAY_MS = 500;
/** 每页最多尝试次数：首次 + 一次重试。 */
export const BATCH_MAX_ATTEMPTS = 2;

/**
 * 需要重新对账的错误码：允许重读 insights 后完整重启收集一次。
 * 运行期按字符串比对，取值仍来自生成模型的 code 联合。
 */
const RECONCILE_CODES = new Set<string>(['case_version_conflict', 'read_identity_changed']);

/** 本次读取冻结的处理身份：跨页必须完全一致。 */
export type BatchIdentity = {
  run_id: string;
  revision_id: string;
  recipe_version: string;
  input_hash: string;
};

/** 收齐并校验后的结果：全部案例 + 末页 processing 事实。 */
export type BatchCollection = {
  cases: Judgment[];
  /** 末页回传的 processing：调用方据此判断末页状态是否仍可发布。 */
  processing: ProcessingResponse;
  manifest_hash: string;
  read_instance: string;
  total_count: number;
};

export type BatchCollectInput = {
  runId: string;
  identity: BatchIdentity;
  /** 本次 insights 的完整有序 case_refs；每页都原样发送。 */
  caseRefs: CaseRef[];
  signal: AbortSignal;
};

/** 协议不符：稳定失败，不当作网络故障自动重试。 */
function protocolError(message: string): JudgmentBatchReadError {
  return new JudgmentBatchReadError('protocol', message);
}

/** 调用方取消：静默结束旧读取，不作为业务失败展示。 */
function cancelledError(): JudgmentBatchReadError {
  return new JudgmentBatchReadError('cancelled', '读取已取消。');
}

/** 是否属于「允许重读 insights 后完整重启收集一次」的冲突。 */
export function isReconcileConflict(cause: unknown): boolean {
  if (!(cause instanceof JudgmentBatchReadError)) return false;
  if (cause.code === null) return false;
  return RECONCILE_CODES.has(cause.code);
}

/**
 * 只有网络失败、15 秒超时与 502/503/504 允许同页重试一次；
 * 429、普通 500 及其它 HTTP 状态、协议不符都不自动重试。
 */
export function isTransientPageFailure(cause: unknown): boolean {
  if (!(cause instanceof JudgmentBatchReadError)) return false;
  if (cause.failure === 'network' || cause.failure === 'timeout') return true;
  return cause.failure === 'http' && (cause.status === 502 || cause.status === 503 || cause.status === 504);
}

/** 可被取消打断的等待。 */
function delay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) {
      reject(cancelledError());
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onAbort = () => {
      if (timer !== undefined) clearTimeout(timer);
      reject(cancelledError());
    };
    timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

function throwIfAborted(signal: AbortSignal): void {
  if (signal.aborted) throw cancelledError();
}

/** 单页读取：网络/超时/502-504 延迟 500 毫秒后只重试同页一次。 */
async function fetchPageWithRetry(runId: string, request: JudgmentBatchRequest, signal: AbortSignal): Promise<unknown> {
  for (let attempt = 1; attempt <= BATCH_MAX_ATTEMPTS; attempt += 1) {
    try {
      return await postJudgmentBatchPage(runId, request, signal);
    } catch (cause) {
      if (!isTransientPageFailure(cause) || attempt === BATCH_MAX_ATTEMPTS) throw cause;
      await delay(BATCH_RETRY_DELAY_MS, signal);
    }
  }
  throw protocolError('批量读取没有返回任何页面。');
}

/** 本页应有的切片与前页事实。 */
type PageExpectation = {
  runId: string;
  identity: BatchIdentity;
  total: number;
  offset: number;
  slice: CaseRef[];
  manifestHash: string | null;
  readInstance: string | null;
};

function asUnknownArray(value: unknown): unknown[] | null {
  return Array.isArray(value) ? (value as unknown[]) : null;
}

/** Validate the fields the animation/review reads, without duplicating domain validation. */
function hasRenderableCaseShape(item: Record<string, unknown>): boolean {
  const options = asUnknownArray(item.options);
  if (!options || !options.every(option => isObject(option)
    && typeof option.option_id === 'string' && typeof option.text === 'string')) return false;
  const question = item.question;
  if (!isObject(question) || typeof question.prompt !== 'string' || typeof question.question_id !== 'string'
    || !positiveInteger(question.question_version) || !positiveInteger(question.options_version)) return false;
  if (!isObject(item.usage) || typeof item.usage.training !== 'boolean' || typeof item.usage.assistance !== 'boolean') return false;
  if (item.label !== null && (!isObject(item.label) || typeof item.label.option_id !== 'string')) return false;
  if (item.observed_option_id !== null && typeof item.observed_option_id !== 'string') return false;
  if (!isObject(item.field_evidence)) return false;
  return Object.values(item.field_evidence).every(value => {
    const refs = asUnknownArray(value);
    return refs !== null && refs.every(ref => {
      if (!isObject(ref)) return false;
      if (!('revision_id' in ref)) return ref.source_type === 'answer';
      return typeof ref.revision_id === 'string' && typeof ref.quote === 'string'
        && typeof ref.start === 'number' && Number.isSafeInteger(ref.start) && ref.start >= 0
        && typeof ref.end === 'number' && Number.isSafeInteger(ref.end) && ref.end > ref.start;
    });
  });
}

function positiveInteger(value: unknown): boolean {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
}

/**
 * 逐页运行时校验。
 *
 * 类型断言不是运行时验证：这里逐项核对 processing 身份、manifest_hash、read_instance、
 * offset/total_count/next_offset/complete 与案例的数量、顺序、ID、version，
 * 任何不符都是稳定协议失败，而不是重试到「碰巧正确」。
 */
function parsePage(raw: unknown, expect: PageExpectation): JudgmentBatchResponse {
  if (!isObject(raw)) throw protocolError('整理结果的返回内容异常，请刷新结果重试。');

  const processing = raw.processing;
  if (!isObject(processing)) throw protocolError('整理结果缺少处理状态，请刷新结果重试。');
  if (processing.run_id !== expect.runId) throw protocolError('整理结果与本次读取的整理批次不一致，请刷新结果重试。');
  if (processing.revision_id !== expect.identity.revision_id) throw protocolError('整理结果与本次读取的修订不一致，请刷新结果重试。');
  if (processing.recipe_version !== expect.identity.recipe_version) throw protocolError('整理结果与本次读取的配方版本不一致，请刷新结果重试。');
  if (processing.input_hash !== expect.identity.input_hash) throw protocolError('整理结果与本次读取的原文不一致，请刷新结果重试。');
  if (typeof processing.state !== 'string') throw protocolError('整理结果缺少处理状态，请刷新结果重试。');

  const manifestHash = raw.manifest_hash;
  if (typeof manifestHash !== 'string' || !/^[0-9a-f]{64}$/.test(manifestHash)) {
    throw protocolError('整理结果的清单摘要不合法，请刷新结果重试。');
  }
  if (expect.manifestHash !== null && manifestHash !== expect.manifestHash) {
    throw protocolError('整理结果在读取过程中发生变化，请刷新结果重试。');
  }

  const readInstance = raw.read_instance;
  if (typeof readInstance !== 'string' || !readInstance) {
    throw protocolError('整理结果缺少读取实例标识，请刷新结果重试。');
  }
  if (expect.readInstance !== null && readInstance !== expect.readInstance) {
    throw protocolError('整理结果在读取过程中发生变化，请刷新结果重试。');
  }

  if (raw.offset !== expect.offset) throw protocolError('整理结果的页序与请求不一致，请刷新结果重试。');
  if (raw.total_count !== expect.total) throw protocolError('整理结果的总数与本次清单不一致，请刷新结果重试。');

  const cases = asUnknownArray(raw.cases);
  if (!cases) throw protocolError('整理结果缺少案例列表，请刷新结果重试。');
  if (cases.length !== expect.slice.length) {
    throw protocolError('整理结果的内容不完整，请刷新结果重试。');
  }

  const isLastPage = expect.offset + expect.slice.length >= expect.total;
  if (typeof raw.complete !== 'boolean') throw protocolError('整理结果缺少完成标记，请刷新结果重试。');
  if (raw.complete !== isLastPage) throw protocolError('整理结果的完成标记与页序不一致，请刷新结果重试。');
  const nextOffset = raw.next_offset;
  if (isLastPage) {
    if (nextOffset !== null) throw protocolError('整理结果的末页不应给出后续偏移，请刷新结果重试。');
  } else {
    if (typeof nextOffset !== 'number' || nextOffset !== expect.offset + cases.length) {
      throw protocolError('整理结果的后续偏移与页序不一致，请刷新结果重试。');
    }
    if (nextOffset <= expect.offset) throw protocolError('整理结果的页序没有前进，请刷新结果重试。');
  }

  const validated: Judgment[] = [];
  for (let index = 0; index < cases.length; index += 1) {
    const item = cases[index];
    const ref = expect.slice[index]!;
    if (!isObject(item)) throw protocolError('整理结果包含非案例内容，请刷新结果重试。');
    if (item.case_id !== ref.case_id) throw protocolError('整理结果的案例顺序与本次清单不一致，请刷新结果重试。');
    if (item.case_version !== ref.case_version) throw protocolError('整理结果的案例版本与本次清单不一致，请刷新结果重试。');
    if (typeof item.status !== 'string') throw protocolError('整理结果的案例缺少状态，请刷新结果重试。');
    if (!hasRenderableCaseShape(item)) throw protocolError('整理结果的案例结构不完整，请刷新结果重试。');
    // Identity and rendering boundaries are checked; domain consistency remains server-owned.
    validated.push(item as unknown as Judgment);
  }

  return { ...(raw as unknown as JudgmentBatchResponse), cases: validated };
}

/**
 * 读取本次 insights 的完整案例清单。
 *
 * 按服务端固定页长逐页请求：首帧 offset=0 且 read_instance=null，
 * 之后每帧带回第一页的 read_instance 与完整清单。收齐并校验完成后才返回。
 */
export async function collectJudgmentCases(input: BatchCollectInput): Promise<BatchCollection> {
  const { runId, identity, caseRefs, signal } = input;
  if (!caseRefs.length) throw protocolError('批量读取需要至少一个案例引用。');

  const collected: Judgment[] = [];
  let manifestHash: string | null = null;
  let readInstance: string | null = null;
  let offset = 0;
  let lastPage: JudgmentBatchResponse | null = null;

  while (offset < caseRefs.length) {
    throwIfAborted(signal);
    const slice = caseRefs.slice(offset, offset + BATCH_PAGE_SIZE);
    const request: JudgmentBatchRequest = {
      revision_id: identity.revision_id,
      recipe_version: identity.recipe_version,
      input_hash: identity.input_hash,
      // 每页都发完整有序清单，不只发切片。
      case_refs: caseRefs,
      offset,
      read_instance: readInstance,
    };
    const raw = await fetchPageWithRetry(runId, request, signal);
    throwIfAborted(signal);
    const page = parsePage(raw, {
      runId,
      identity,
      total: caseRefs.length,
      offset,
      slice,
      manifestHash,
      readInstance,
    });
    manifestHash = page.manifest_hash;
    readInstance = page.read_instance;
    collected.push(...page.cases);
    lastPage = page;
    // 末页 next_offset 为 null；此处换算成清单长度让循环收敛。
    // parsePage 已核对 complete 与页序一致：只有末页才可能为 true。
    offset = page.next_offset === null ? caseRefs.length : page.next_offset;
  }

  if (!lastPage) throw protocolError('批量读取没有返回任何页面。');
  return {
    cases: collected,
    processing: lastPage.processing,
    manifest_hash: lastPage.manifest_hash,
    read_instance: lastPage.read_instance,
    total_count: lastPage.total_count,
  };
}
