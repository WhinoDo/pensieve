import type {
  RoutingCaseItem,
  RoutingCaseStatus,
  RoutingCaseSummary,
  RoutingWorkflow,
} from '../thinking/types.ts';

export interface RoutingCaseContextPreview {
  kindLabel: string;
  primaryQuote: string | null;
  secondaryMeta: string | null;
  constraints: string[];
}

export interface MergedExclusionBucket {
  reasonCode: string;
  label: string;
  count: number;
  sampleCaseIds: string[];
}

export interface AgentJevSamplePreview {
  id: string;
  groupId: string;
  workflow: string;
  formattedJson: string;
}

export type PruneBoxMode =
  | 'disambiguate'
  | 'auto_retracted_rewrite'
  | 'bad_model_output'
  | null;

/**
 * 计算删废卡纠偏提示容器（.rc-prune-box）的渲染模式；
 * 返回 null 时跳过挂载外层虚线框，避免已确认样本出现空白琥珀色容器。
 */
export function resolvePruneBoxMode(
  item: Pick<
    RoutingCaseItem,
    'status' | 'review_mode' | 'signal_kind' | 'retract_reason' | 'prune_resolution'
  >,
): PruneBoxMode {
  const isPruneDisambiguate =
    item.review_mode === 'prune_disambiguate' || item.signal_kind === 'wheel_noise_prune';
  if (!isPruneDisambiguate) return null;
  if (item.status === 'draft' || item.status === 'needs_review') return 'disambiguate';
  if (item.retract_reason === 'auto_retracted_rewrite') return 'auto_retracted_rewrite';
  if (item.prune_resolution === 'bad_model_output') return 'bad_model_output';
  return null;
}

const ALL_STATUSES: readonly RoutingCaseStatus[] = [
  'approved',
  'draft',
  'needs_review',
  'rejected',
  'revoked',
  'source_stale',
];

const ALL_WORKFLOWS: readonly RoutingWorkflow[] = [
  'graph_choice',
  'sidecar_rag',
  'thinking_gate',
];

const EXCLUSION_REASON_LABELS: Record<string, string> = {
  training_not_authorized: '已确认但未开启「训练授权」',
  status_needs_review: '待本人核对确认',
  status_draft: '草稿尚未核对确认',
  status_rejected: '已忽略样本',
  status_revoked: '已撤回或交互自抵消样本',
  status_source_stale: '来源正文已变更失效',
  needs_user_label: '原生判断尚未确认或未允许训练',
  source_withdrawn: '来源日记已撤回',
  source_changed: '来源正文已变化',
  duplicate_state_across_groups: '跨日记组相同情境防泄漏去重',
  duplicate_case_id: '重复案例 ID 去重',
  training_input_too_long: '超出 2048 UTF-8 字节窗口预算',
  invalid_label_or_schema: '标签或回答证据校验未通过',
  invalid_routing_case: '软概率或题型结构校验未通过',
  group_id_mismatch: '日记组标识不匹配',
};

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null && !Array.isArray(val);
}

function cleanExcerpt(raw: unknown, maxChars = 160): string | null {
  if (typeof raw !== 'string') return null;
  const normalized = raw.replace(/\s+/g, ' ').trim();
  if (!normalized) return null;
  return normalized.length > maxChars ? `${normalized.slice(0, maxChars - 1)}…` : normalized;
}

/**
 * 与后端 `_compute_routing_summary` 逐字段同构的前端即时汇总计算器：
 * 单条确认、微调软权重或批量开启训练授权后直接在内存 O(N) 更新统计，消除整表 300 条重拉与滚动跳动。
 */
export function computeClientRoutingSummary(
  cases: readonly RoutingCaseItem[],
): RoutingCaseSummary {
  const byStatus: Record<string, number> = {};
  for (const s of ALL_STATUSES) byStatus[s] = 0;
  const byWorkflow: Record<string, number> = {};
  for (const w of ALL_WORKFLOWS) byWorkflow[w] = 0;

  const questionTypes: Record<string, number> = { choice: 0, score: 0, noul: 0 };
  const authorizedQuestionTypes: Record<string, number> = { choice: 0, score: 0, noul: 0 };
  const groups = new Set<string>();
  const authorizedGroups = new Set<string>();
  let authorizedCount = 0;
  let highDisagreementCount = 0;
  let alignedCount = 0;
  let noisePrunePendingCount = 0;
  let weakGeneratorCount = 0;

  for (const item of cases) {
    byStatus[item.status] = (byStatus[item.status] ?? 0) + 1;
    byWorkflow[item.workflow] = (byWorkflow[item.workflow] ?? 0) + 1;
    groups.add(item.group_id);

    const isAuthorized = item.status === 'approved' && Boolean(item.training_authorized);
    if (isAuthorized) {
      authorizedCount += 1;
      authorizedGroups.add(item.group_id);
    }
    if (item.disagreement_score >= 0.15) {
      highDisagreementCount += 1;
    } else {
      alignedCount += 1;
    }
    if (
      item.signal_kind === 'wheel_noise_prune' &&
      (item.status === 'draft' || item.status === 'needs_review')
    ) {
      noisePrunePendingCount += 1;
    }
    if (item.generator_tier === 'weak') {
      weakGeneratorCount += 1;
    }
    for (const q of Object.values(item.questions ?? {})) {
      if (q && (q.type === 'choice' || q.type === 'score' || q.type === 'noul')) {
        questionTypes[q.type] = (questionTypes[q.type] ?? 0) + 1;
        if (isAuthorized) {
          authorizedQuestionTypes[q.type] = (authorizedQuestionTypes[q.type] ?? 0) + 1;
        }
      }
    }
  }

  return {
    total: cases.length,
    group_count: groups.size,
    authorized_count: authorizedCount,
    authorized_group_count: authorizedGroups.size,
    high_disagreement_count: highDisagreementCount,
    aligned_count: alignedCount,
    noise_prune_pending_count: noisePrunePendingCount,
    weak_generator_count: weakGeneratorCount,
    by_status: byStatus,
    by_workflow: byWorkflow,
    question_types: questionTypes,
    authorized_question_types: authorizedQuestionTypes,
  };
}

/**
 * 提取样本采集时刻锁定的原文证据切片与决策前情境快照，帮助本人快速判断：
 * - 删废卡样本是「确实不用出卡」还是「弱模型提炼质量差」；
 * - 旁路参考引入/忽略时对应的历史卡片摘要与当前写作语境；
 * - 方案权衡时的约束条件列表。
 */
export function extractRoutingCaseContextPreview(
  item: RoutingCaseItem,
): RoutingCaseContextPreview {
  const firstEv = Array.isArray(item.evidence) && item.evidence.length > 0 ? item.evidence[0] : null;
  const evQuote = isRecord(firstEv) ? cleanExcerpt(firstEv.quote, 170) : null;
  const evRange =
    isRecord(firstEv) && typeof firstEv.start === 'number' && typeof firstEv.end === 'number'
      ? `原文切片 [${firstEv.start}..${firstEv.end})`
      : null;

  if (item.workflow === 'sidecar_rag') {
    const candidate = isRecord(item.state.candidate) ? item.state.candidate : null;
    const candTitle = candidate ? cleanExcerpt(candidate.title, 56) : null;
    const candSnippet = candidate ? cleanExcerpt(candidate.snippet, 150) : null;
    const queryExcerpt = cleanExcerpt(item.state.query, 96);
    const primary = candSnippet
      ? candTitle
        ? `📎 ${candTitle}：${candSnippet}`
        : `📎 ${candSnippet}`
      : evQuote;
    return {
      kindLabel: '旁路对照快照',
      primaryQuote: primary,
      secondaryMeta: queryExcerpt ? `触发语境：${queryExcerpt}` : evRange,
      constraints: [],
    };
  }

  if (item.workflow === 'graph_choice') {
    const ctx = isRecord(item.state.context) ? item.state.context : null;
    const rawConstraints = ctx && Array.isArray(ctx.constraints) ? ctx.constraints : [];
    const constraints = rawConstraints
      .map((c) => cleanExcerpt(c, 42))
      .filter((c): c is string => Boolean(c));
    const energy = ctx ? cleanExcerpt(ctx.energy, 24) : null;
    return {
      kindLabel: '决策情境与约束',
      primaryQuote: evQuote,
      secondaryMeta: energy ? `记录状态：${energy}` : evRange,
      constraints,
    };
  }

  // thinking_gate（删废卡 / 轮盘深挖升级 / need_rag）
  const addedText = cleanExcerpt(item.state.added_text, 160);
  const bodyTail = cleanExcerpt(item.state.body, 160);
  return {
    kindLabel: item.signal_kind === 'wheel_noise_prune' ? '删卡对应原文证据' : '门控触发段落',
    primaryQuote: evQuote ?? addedText ?? bodyTail,
    secondaryMeta: evRange,
    constraints: [],
  };
}

/**
 * 将双通道合流导出的 `manifest.exclusions` 按可读原因聚合统计，让用户一眼看清哪些样本为何未进入训练集。
 */
export function summarizeMergedExportExclusions(
  manifest: Record<string, unknown>,
): MergedExclusionBucket[] {
  const rawList = manifest.exclusions;
  if (!Array.isArray(rawList)) return [];

  const buckets = new Map<string, { count: number; sampleCaseIds: string[] }>();
  for (const entry of rawList) {
    if (!isRecord(entry)) continue;
    const caseId = typeof entry.case_id === 'string' ? entry.case_id : '';
    const reasons = Array.isArray(entry.reasons)
      ? entry.reasons.filter((r): r is string => typeof r === 'string' && r.length > 0)
      : [];
    const primaryReason = reasons[0] ?? 'other';
    const existing = buckets.get(primaryReason) ?? { count: 0, sampleCaseIds: [] };
    existing.count += 1;
    if (caseId && existing.sampleCaseIds.length < 4) {
      existing.sampleCaseIds.push(caseId);
    }
    buckets.set(primaryReason, existing);
  }

  return Array.from(buckets.entries())
    .map(([reasonCode, data]) => ({
      reasonCode,
      label: EXCLUSION_REASON_LABELS[reasonCode] ?? `其他过滤条件（${reasonCode}）`,
      count: data.count,
      sampleCaseIds: data.sampleCaseIds,
    }))
    .sort((a, b) => b.count - a.count || a.reasonCode.localeCompare(b.reasonCode));
}

function safeParseJsonField(raw: string | undefined): unknown {
  if (typeof raw !== 'string' || !raw.trim()) return raw ?? null;
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

/**
 * 解析合流导出的前 N 条 AgentJev 样本，将其内嵌的 `state / questions / gold` JSON 字符串展开为易读结构供用户检视。
 */
export function parseAgentJevPreviewSamples(
  cases: ReadonlyArray<Record<string, string>>,
  limit = 5,
): AgentJevSamplePreview[] {
  const cap = Math.max(1, Math.min(20, limit));
  return cases.slice(0, cap).map((row, idx) => {
    const id = typeof row.id === 'string' && row.id ? row.id : `sample-${idx + 1}`;
    const groupId = typeof row.group_id === 'string' ? row.group_id : '';
    const workflow = typeof row.workflow === 'string' ? row.workflow : 'unknown';
    const structured = {
      id,
      group_id: groupId,
      workflow,
      state: safeParseJsonField(row.state),
      questions: safeParseJsonField(row.questions),
      gold: safeParseJsonField(row.gold),
    };
    return {
      id,
      groupId,
      workflow,
      formattedJson: JSON.stringify(structured, null, 2),
    };
  });
}
