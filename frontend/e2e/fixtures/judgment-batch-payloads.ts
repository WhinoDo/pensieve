/**
 * 批量读取测试用的合成载荷：只提供测试数据与响应构造，不复制生产判断逻辑。
 * 这些是客户端故障/协议测试的夹具，不代表后端真实数据库集成。
 */

import type { Capture, Captured } from '../../src/features/writing/api';

export type PrepareControl = {
  id: string;
  input: { diary: string; request: Capture };
  hold?: boolean;
  error?: string;
};

/** 合成的清单摘要：必须是 64 位小写 hex。 */
export const FIXTURE_MANIFEST_HASH = 'ab'.repeat(32);
/** 合成的读取实例标识：首帧非空，后续帧原样带回。 */
export const FIXTURE_READ_INSTANCE = 'read-instance-fixture-0001';

export type CaseRefFixture = { case_id: string; case_version: number };

export type BatchFixture = {
  date: string;
  diary: string;
  revisionId: string;
  runId: string;
  recipeVersion: string;
  inputHash: string;
  body: string;
};

/** 批量请求体：只断言线上的固定字段。 */
export type BatchRequestBody = {
  revision_id: string;
  recipe_version: string;
  input_hash: string;
  case_refs: CaseRefFixture[];
  offset: number;
  read_instance: string | null;
};

export function makeFixture(overrides: Partial<BatchFixture> = {}): BatchFixture {
  return {
    date: '2026-11-03',
    diary: 'fixture-diary-0001',
    revisionId: 'fixture-revision-0001',
    runId: 'fixture-run-0001',
    recipeVersion: 'fixture-recipe-1',
    inputHash: 'fixture-input-hash-0001',
    body: '合成批量读取夹具正文。',
    ...overrides,
  };
}

/** 有序案例清单：完整清单每页都要原样发送。 */
export function caseRefs(total: number, prefix = 'case'): CaseRefFixture[] {
  return Array.from({ length: total }, (_, index) => ({ case_id: `${prefix}-${index + 1}`, case_version: 1 }));
}

/** 合成判断案例：字段对齐服务端 JudgmentCase 结构，正文可按需放大。 */
export function buildCase(index: number, text = `选项 ${index + 1}`): Record<string, unknown> {
  return {
    schema_version: 'pensieve-judgment/1',
    case_id: `case-${index + 1}`,
    case_version: 1,
    owner_id: 'fixture-owner',
    episode_id: `episode-${index + 1}`,
    lineage_group_id: `lineage-${index + 1}`,
    recorded_at: '2026-11-03T00:00:00Z',
    occurred_at: null,
    information_cutoff: null,
    time_precision: 'unknown',
    context: { time_of_day: null, available_minutes: null, energy: null, goal: null, constraints: [] },
    options: [
      { option_id: `option-${index + 1}-a`, text, duration_minutes: null, origin: 'source', confirmed: false },
      { option_id: `option-${index + 1}-b`, text: `另一个选项 ${index + 1}`, duration_minutes: null, origin: 'source', confirmed: false },
    ],
    question: {
      question_id: `question-${index + 1}`,
      question_version: 1,
      options_version: 1,
      type: 'choice',
      task: 'predict_observed_action',
      prompt: `第 ${index + 1} 个事件你会怎么做？`,
    },
    observed_option_id: `option-${index + 1}-a`,
    outcome: null,
    label: null,
    field_evidence: {},
    status: 'draft',
    usage: { assistance: false, training: false },
    blocking_reasons: [],
    memory_context: 'none',
  };
}

/** 洞察响应：processing 身份必须与保存回执一致，否则前端拒绝批量读取。 */
export function buildInsights(fixture: BatchFixture, refs: CaseRefFixture[], state = 'preview_ready'): Record<string, unknown> {
  return {
    revision_id: fixture.revisionId,
    source_version: 1,
    processing: {
      run_id: fixture.runId,
      revision_id: fixture.revisionId,
      recipe_version: fixture.recipeVersion,
      input_hash: fixture.inputHash,
      state,
      error: null,
    },
    summary: null,
    events: [],
    case_refs: refs,
    question: null,
    question_case: null,
    unknowns: [],
  };
}

export type BatchPageOptions = {
  offset: number;
  total: number;
  cases: Record<string, unknown>[];
  complete: boolean;
  nextOffset: number | null;
  readInstance?: string | null;
  manifestHash?: string;
  state?: string;
};

/** 批量读取单页响应。 */
export function buildBatchPage(fixture: BatchFixture, options: BatchPageOptions): Record<string, unknown> {
  return {
    processing: {
      run_id: fixture.runId,
      revision_id: fixture.revisionId,
      recipe_version: fixture.recipeVersion,
      input_hash: fixture.inputHash,
      state: options.state ?? 'preview_ready',
      error: null,
    },
    manifest_hash: options.manifestHash ?? FIXTURE_MANIFEST_HASH,
    read_instance: options.readInstance ?? FIXTURE_READ_INSTANCE,
    offset: options.offset,
    total_count: options.total,
    next_offset: options.nextOffset,
    complete: options.complete,
    cases: options.cases,
  };
}

/**
 * 按请求偏移构造应当返回的那一页：服务端固定页长 20。
 * overrides 用于构造协议异常（提前完成、错误偏移、错误摘要、缺项等）；
 * caseText 用于给案例正文换一个可辨识的文案。
 */
export function pageFor(
  fixture: BatchFixture,
  refs: CaseRefFixture[],
  body: { offset: number; read_instance: string | null },
  overrides: Partial<BatchPageOptions> = {},
  caseText?: (index: number) => string,
): Record<string, unknown> {
  const slice = refs.slice(body.offset, body.offset + 20);
  const isLast = body.offset + slice.length >= refs.length;
  return buildBatchPage(fixture, {
    offset: body.offset,
    total: refs.length,
    cases: slice.map((_, index) => buildCase(body.offset + index, caseText ? caseText(body.offset + index) : undefined)),
    complete: isLast,
    nextOffset: isLast ? null : body.offset + slice.length,
    readInstance: body.read_instance ?? FIXTURE_READ_INSTANCE,
    ...overrides,
  });
}

/** 本地保存记录：面板用它核对回执身份并作为原文来源。 */
export function buildSavedRecord(fixture: BatchFixture, revisionId = fixture.revisionId) {
  const request: Capture = {
    body: fixture.body, capture_mode: 'freeform', expected_version: 1,
    idempotency_key: 'fixture-idempotency-key', accepted_spans: [],
  };
  const receipt: Captured = {
    revision_id: revisionId, revision_no: 1, draft_version: 1, save_state: 'saved',
    processing: {
      run_id: fixture.runId, revision_id: revisionId, recipe_version: fixture.recipeVersion,
      input_hash: fixture.inputHash, state: 'preview_ready', error: null,
    },
  };
  return {
    diary: fixture.diary,
    request,
    receipt,
  };
}
