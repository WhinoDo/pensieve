import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  batchReviewRoutingCases,
  patchRoutingCase,
} from '../thinking/api';
import {
  inferPreferenceTier,
  previewIbisSoftProbabilities,
} from '../thinking/routingSampling';
import {
  MOVE_LABELS,
  PREFERENCE_TIER_OPTIONS,
  RAG_RELATION_LABELS,
  RAG_RELATION_ORDER,
  ROUTING_SIGNAL_LABELS,
  ROUTING_WORKFLOW_LABELS,
  type PreferenceTier,
  type RagRelation,
  type RoutingCaseItem,
  type RoutingCaseSummary,
  type RoutingQuestionSpec,
  type RoutingWorkflow,
  type ThinkingMove,
} from '../thinking/types';
import {
  extractRoutingCaseContextPreview,
  resolvePruneBoxMode,
} from './routingCaseInspector';

export interface RoutingCalibrationSectionProps {
  cases: RoutingCaseItem[];
  summary: RoutingCaseSummary | null;
  loading?: boolean;
  error?: string;
  compact?: boolean;
  reducedMotion?: boolean;
  onRefresh: () => void;
  onCaseUpdated: (updated: RoutingCaseItem) => void;
  onBatchUpdated: (updatedCases: RoutingCaseItem[]) => void;
}

const STATUS_META: Record<
  RoutingCaseItem['status'],
  { label: string; tone: string }
> = {
  draft: { label: '草稿', tone: 'is-pending' },
  needs_review: { label: '待核对', tone: 'is-pending' },
  approved: { label: '已确认', tone: 'is-approved' },
  rejected: { label: '已忽略', tone: 'is-muted' },
  revoked: { label: '已撤销', tone: 'is-muted' },
  source_stale: { label: '来源失效', tone: 'is-warn' },
};

const COMPLEXITY_SHORT = ['极简(1)', '常规(2)', '中等(3)', '复杂(4)', '深度(5)'];

function formatQuestionAnswerLabel(
  qid: string,
  question: RoutingQuestionSpec | undefined,
  rawAnswer: string | number | boolean,
): string {
  if (!question) return String(rawAnswer);
  if (question.type === 'noul') {
    if (qid === 'should_update') return rawAnswer ? '触发出卡' : '无需出卡';
    if (qid === 'need_rag') return rawAnswer ? '需要参考' : '无需参考';
    if (qid === 'rel') return rawAnswer ? '相关参考' : '无关参考';
    return rawAnswer ? '是' : '否';
  }
  if (question.type === 'score') {
    const idx = typeof rawAnswer === 'number' ? rawAnswer : Number(rawAnswer);
    return COMPLEXITY_SHORT[idx] ?? `档位 ${idx + 1}`;
  }
  const key = String(rawAnswer);
  if (qid === 'thinking_move' && key in MOVE_LABELS) {
    return MOVE_LABELS[key as ThinkingMove];
  }
  if (qid === 'tag' && key in RAG_RELATION_LABELS) {
    return RAG_RELATION_LABELS[key as RagRelation];
  }
  return question.criteria[key] ?? key;
}

function formatProbabilityKeyLabel(
  qid: string,
  question: RoutingQuestionSpec,
  key: string,
): string {
  if (question.type === 'noul') {
    if (qid === 'should_update') return key === 'true' ? '出卡' : '不出卡';
    if (qid === 'need_rag') return key === 'true' ? '需参考' : '免参考';
    if (qid === 'rel') return key === 'true' ? '相关' : '无关';
    return key === 'true' ? '是' : '否';
  }
  if (question.type === 'score') {
    const idx = Number(key);
    return COMPLEXITY_SHORT[idx] ?? `档${idx + 1}`;
  }
  if (qid === 'thinking_move' && key in MOVE_LABELS) {
    return MOVE_LABELS[key as ThinkingMove];
  }
  if (qid === 'tag' && key in RAG_RELATION_LABELS) {
    return RAG_RELATION_LABELS[key as RagRelation];
  }
  const raw = question.criteria[key] ?? key;
  return raw.length > 16 ? `${raw.slice(0, 15)}…` : raw;
}

function describeGatePrediction(item: RoutingCaseItem): string | null {
  const pred = item.gate_prediction;
  if (!pred || typeof pred !== 'object') return null;

  if (item.signal_kind === 'wheel_noise_prune') {
    if (typeof pred.should_update === 'boolean') {
      return pred.should_update ? '网关原判：需要出卡' : '网关原判：无需出卡';
    }
    return '网关原判：已触发出卡';
  }
  if (item.signal_kind === 'wheel_diverge_escalation') {
    const parts: string[] = [];
    if (typeof pred.complexity === 'number') {
      const idx = Math.max(0, Math.min(4, Math.round(pred.complexity) - 1));
      parts.push(`复杂度 ${COMPLEXITY_SHORT[idx]}`);
    }
    if (typeof pred.thinking_move === 'string' && pred.thinking_move in MOVE_LABELS) {
      parts.push(MOVE_LABELS[pred.thinking_move as ThinkingMove]);
    }
    return parts.length > 0 ? `网关原判：${parts.join(' · ')}` : null;
  }
  if (item.workflow === 'thinking_gate' && 'need_rag' in item.questions) {
    if (typeof pred.need_rag === 'boolean') {
      return pred.need_rag ? '网关原判：需要参考' : '网关原判：无需参考';
    }
    return null;
  }
  if (item.workflow === 'sidecar_rag') {
    const relVal =
      typeof pred.predicted_relation === 'string'
        ? pred.predicted_relation
        : typeof pred.relation === 'string'
          ? pred.relation
          : null;
    const conf = typeof pred.confidence === 'number' ? `${Math.round(pred.confidence * 100)}%` : null;
    const relLabel =
      relVal && relVal in RAG_RELATION_LABELS
        ? RAG_RELATION_LABELS[relVal as RagRelation]
        : null;
    if (relLabel && conf) return `网关原判：${relLabel}（${conf}）`;
    if (relLabel) return `网关原判：${relLabel}`;
    if (conf) return `网关原判：相关度 ${conf}`;
  }
  return null;
}

function describeUserAction(item: RoutingCaseItem): string {
  const parts: string[] = [];
  for (const [qid, goldEntry] of Object.entries(item.gold)) {
    const q = item.questions[qid];
    const label = formatQuestionAnswerLabel(qid, q, goldEntry.answer);
    const maxProb = Math.max(...Object.values(goldEntry.probabilities), 0);
    parts.push(`${label}（${Math.round(maxProb * 100)}%）`);
  }
  return parts.length > 0 ? `你的动作：${parts.join(' · ')}` : '待确认';
}

interface ParsedGraphOption {
  optionId: string;
  text: string;
  proCount: number;
  conCount: number;
}

function parseGraphChoiceOptions(item: RoutingCaseItem): ParsedGraphOption[] {
  const rawOptions = item.state.options;
  if (!Array.isArray(rawOptions)) return [];
  const result: ParsedGraphOption[] = [];
  for (const entry of rawOptions) {
    if (!entry || typeof entry !== 'object') continue;
    const obj = entry as Record<string, unknown>;
    const optionId = typeof obj.option_id === 'string' ? obj.option_id : '';
    const text = typeof obj.text === 'string' ? obj.text : '';
    if (!optionId || !text) continue;
    const pros = Array.isArray(obj.pros_summary) ? obj.pros_summary.length : 0;
    const cons = Array.isArray(obj.cons_summary) ? obj.cons_summary.length : 0;
    result.push({ optionId, text, proCount: pros, conCount: cons });
  }
  return result;
}

interface RoutingCaseCardProps {
  item: RoutingCaseItem;
  selectedForBatch: boolean;
  batchTrainingAuthorized: boolean;
  busy: boolean;
  onToggleSelect: (caseId: string) => void;
  onPatch: (
    item: RoutingCaseItem,
    payload: Parameters<typeof patchRoutingCase>[1],
  ) => Promise<void>;
}

function RoutingCaseCard({
  item,
  selectedForBatch,
  batchTrainingAuthorized,
  busy,
  onToggleSelect,
  onPatch,
}: RoutingCaseCardProps) {
  const isPending = item.status === 'draft' || item.status === 'needs_review';
  const isPruneDisambiguate =
    item.review_mode === 'prune_disambiguate' || item.signal_kind === 'wheel_noise_prune';
  const pruneBoxMode = resolvePruneBoxMode(item);
  const canBatchSelect = isPending && !isPruneDisambiguate && item.default_batch_selected;
  const isGraphChoice = item.workflow === 'graph_choice' && 'endorsed_option' in item.questions;
  const isSidecarTag = item.workflow === 'sidecar_rag' && 'tag' in item.questions;

  const graphOptions = useMemo(
    () => (isGraphChoice ? parseGraphChoiceOptions(item) : []),
    [isGraphChoice, item],
  );

  const currentChoiceAnswer = isGraphChoice
    ? String(item.gold.endorsed_option?.answer ?? graphOptions[0]?.optionId ?? '')
    : '';
  const currentChoicePrimaryProb = isGraphChoice
    ? Number(item.gold.endorsed_option?.probabilities?.[currentChoiceAnswer] ?? 0.85)
    : 0.85;

  const [draftOptionId, setDraftOptionId] = useState(currentChoiceAnswer);
  const [draftPrimaryPct, setDraftPrimaryPct] = useState(
    Math.round(currentChoicePrimaryProb * 100),
  );
  const [editingWeights, setEditingWeights] = useState(false);
  const [optimisticAuth, setOptimisticAuth] = useState<boolean | null>(null);

  useEffect(() => {
    setDraftOptionId(currentChoiceAnswer);
    setDraftPrimaryPct(Math.round(currentChoicePrimaryProb * 100));
    setEditingWeights(false);
    setOptimisticAuth(null);
  }, [item.case_id, item.case_version, currentChoiceAnswer, currentChoicePrimaryProb]);

  const minAlphaPct = useMemo(() => {
    const k = Math.max(2, graphOptions.length);
    return Math.ceil(Math.max(1 / k + 0.02, 0.36) * 100);
  }, [graphOptions.length]);

  const draftTier: PreferenceTier = inferPreferenceTier(
    draftPrimaryPct / 100,
    graphOptions.length,
  );

  const previewGraphProbs = useMemo(() => {
    const firstOpt = graphOptions[0];
    if (!isGraphChoice || graphOptions.length < 2 || !firstOpt) return null;
    return previewIbisSoftProbabilities(
      graphOptions,
      draftOptionId || firstOpt.optionId,
      draftTier,
      draftPrimaryPct / 100,
    );
  }, [isGraphChoice, graphOptions, draftOptionId, draftTier, draftPrimaryPct]);

  const disagreementPct = Math.round(item.disagreement_score * 100);
  const disagreementTone =
    item.disagreement_score >= 0.45
      ? 'is-high'
      : item.disagreement_score >= 0.15
        ? 'is-mid'
        : 'is-low';
  const statusInfo = STATUS_META[item.status];
  const gateSummary = describeGatePrediction(item);
  const userSummary = describeUserAction(item);
  const activeTag = isSidecarTag ? String(item.gold.tag?.answer ?? '') : '';

  const goalText =
    isGraphChoice &&
    item.state.context &&
    typeof item.state.context === 'object' &&
    typeof (item.state.context as Record<string, unknown>).goal === 'string'
      ? ((item.state.context as Record<string, unknown>).goal as string)
      : null;

  const contextPreview = useMemo(
    () => extractRoutingCaseContextPreview(item),
    [item],
  );
  const hasContextPreview =
    Boolean(contextPreview.primaryQuote) || contextPreview.constraints.length > 0;

  return (
    <article
      className={`rc-card${isPruneDisambiguate && isPending ? ' rc-card--prune' : ''}${
        item.status === 'approved' ? ' rc-card--approved' : ''
      }${item.status === 'rejected' || item.status === 'revoked' ? ' rc-card--muted' : ''}`}
      data-case-id={item.case_id}
      data-signal-kind={item.signal_kind}
      data-status={item.status}
      data-disagreement={item.disagreement_score.toFixed(2)}
    >
      <div className="rc-card-head">
        <div className="rc-card-head-left">
          {canBatchSelect ? (
            <input
              type="checkbox"
              className="rc-batch-checkbox"
              aria-label={`选择批量审核：${item.title}`}
              checked={selectedForBatch}
              disabled={busy}
              onChange={() => onToggleSelect(item.case_id)}
            />
          ) : null}
          <span className={`rc-badge rc-disagreement ${disagreementTone}`}>
            纠偏 {disagreementPct}%
          </span>
          <span className="rc-badge rc-badge--workflow">
            {ROUTING_SIGNAL_LABELS[item.signal_kind]}
          </span>
          {item.generator_model ? (
            <span
              className={`rc-badge${
                item.generator_tier === 'weak' ? ' rc-badge--weak-model' : ' rc-badge--model'
              }`}
              title={
                item.generator_tier === 'weak'
                  ? '该卡片由轻量模型生成，请留意区分「无需出卡」与「模型提炼质量差」'
                  : `生成模型：${item.generator_model}`
              }
            >
              {item.generator_tier === 'weak' ? '⚠ 弱模型 · ' : '模型 · '}
              {item.generator_model}
            </span>
          ) : null}
        </div>
        <div className="rc-card-head-right">
          {item.source_route ? (
            <Link
              to={item.source_route}
              className="rc-source-link"
              title={`定位回来源画布：${item.source_title ?? item.diary_id}`}
            >
              <span className="rc-source-link-title">{item.source_title ?? '溯源画布'}</span>
              <span className="rc-source-link-arrow" aria-hidden="true">↗</span>
            </Link>
          ) : null}
          <span className={`rc-status-pill ${statusInfo.tone}`}>
            {item.status === 'approved' && item.training_authorized
              ? '已授权训练'
              : statusInfo.label}
          </span>
        </div>
      </div>

      <h4 className="rc-card-title">{item.title}</h4>
      {goalText ? <p className="rc-card-sub">议题目标：{goalText}</p> : null}

      {hasContextPreview ? (
        <div className="rc-context-preview" aria-label={contextPreview.kindLabel}>
          <div className="rc-context-preview-head">
            <span>{contextPreview.kindLabel}</span>
            {contextPreview.secondaryMeta ? <span>{contextPreview.secondaryMeta}</span> : null}
          </div>
          {contextPreview.primaryQuote ? (
            <p className="rc-context-quote">“{contextPreview.primaryQuote}”</p>
          ) : null}
          {contextPreview.constraints.length > 0 ? (
            <div className="rc-context-constraints">
              {contextPreview.constraints.map((c) => (
                <span key={c} className="rc-badge">
                  约束 · {c}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="rc-compare-row">
        {gateSummary ? <span className="rc-compare-gate">{gateSummary}</span> : null}
        {gateSummary ? <span className="rc-compare-arrow" aria-hidden="true">→</span> : null}
        <span className="rc-compare-user">{userSummary}</span>
      </div>

      {/* 软概率分布可视化权重条 */}
      <div className="rc-prob-blocks">
        {Object.entries(item.questions).map(([qid, q]) => {
          const probs =
            isGraphChoice && editingWeights && qid === 'endorsed_option' && previewGraphProbs
              ? previewGraphProbs
              : item.gold[qid]?.probabilities ?? {};
          const entries = Object.entries(probs).sort((a, b) => b[1] - a[1]);
          return (
            <div key={qid} className="rc-prob-group">
              <div className="rc-prob-bars">
                {entries.slice(0, 4).map(([k, val]) => {
                  const pct = Math.round(val * 100);
                  const isTop = entries[0]?.[0] === k;
                  return (
                    <div
                      key={k}
                      className={`rc-prob-chip${isTop ? ' is-top' : ''}`}
                      title={`${formatProbabilityKeyLabel(qid, q, k)}: ${pct}%`}
                    >
                      <span className="rc-prob-chip-label">
                        {formatProbabilityKeyLabel(qid, q, k)}
                      </span>
                      <span className="rc-prob-chip-bar" aria-hidden="true">
                        <span style={{ width: `${Math.max(4, pct)}%` }} />
                      </span>
                      <span className="rc-prob-chip-val">{pct}%</span>
                    </div>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>

      {/* 通道 A：IBIS 软倾向微调控件 */}
      {isGraphChoice && graphOptions.length >= 2 && item.status !== 'revoked' && item.status !== 'source_stale' ? (
        <div className="rc-inline-editor">
          {!editingWeights ? (
            <button
              type="button"
              className="rc-link-btn"
              disabled={busy}
              onClick={() => setEditingWeights(true)}
            >
              微调方案与软倾向权重
            </button>
          ) : (
            <div className="rc-weight-panel">
              <div className="rc-weight-options" role="radiogroup" aria-label="调整认可方案">
                {graphOptions.map((opt) => (
                  <label
                    key={opt.optionId}
                    className={`rc-weight-opt${draftOptionId === opt.optionId ? ' is-selected' : ''}`}
                  >
                    <input
                      type="radio"
                      name={`rc-opt-${item.case_id}`}
                      checked={draftOptionId === opt.optionId}
                      onChange={() => setDraftOptionId(opt.optionId)}
                    />
                    <span>{opt.text}</span>
                  </label>
                ))}
              </div>
              <div className="rc-tier-btns" role="group" aria-label="快速把握度档位">
                {PREFERENCE_TIER_OPTIONS.map((t) => {
                  const targetPct =
                    t.tier === 'close_call'
                      ? Math.round(Math.max(0.52, 1 / graphOptions.length + 0.04) * 100)
                      : t.tier === 'slight'
                        ? 70
                        : t.tier === 'clear'
                          ? 85
                          : 95;
                  return (
                    <button
                      key={t.tier}
                      type="button"
                      className={`rc-mini-pill${draftTier === t.tier ? ' is-active' : ''}`}
                      onClick={() => setDraftPrimaryPct(targetPct)}
                    >
                      {t.label}
                    </button>
                  );
                })}
              </div>
              <label className="rc-slider-row">
                <span>主选权重：{draftPrimaryPct}%</span>
                <input
                  type="range"
                  min={minAlphaPct}
                  max={99}
                  step={1}
                  value={Math.max(minAlphaPct, Math.min(99, draftPrimaryPct))}
                  onChange={(e) => setDraftPrimaryPct(Number(e.target.value))}
                />
              </label>
              <div className="rc-inline-actions">
                <button
                  type="button"
                  className="ps-btn ps-btn--primary ps-btn--sm"
                  disabled={busy}
                  onClick={() =>
                    void onPatch(item, {
                      expected_case_version: item.case_version,
                      selected_option_id: draftOptionId,
                      confidence_tier: draftTier,
                      primary_prob: draftPrimaryPct / 100,
                    })
                  }
                >
                  保存软权重
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  disabled={busy}
                  onClick={() => {
                    setDraftOptionId(currentChoiceAnswer);
                    setDraftPrimaryPct(Math.round(currentChoicePrimaryProb * 100));
                    setEditingWeights(false);
                  }}
                >
                  取消
                </button>
              </div>
            </div>
          )}
        </div>
      ) : null}

      {/* 通道 B：旁路参考关系胶囊快速修正 */}
      {isSidecarTag && item.status !== 'revoked' && item.status !== 'source_stale' ? (
        <div className="rc-rel-edit" role="group" aria-label="修正旁路参考关系">
          <span className="rc-rel-edit-label">关系标签：</span>
          {RAG_RELATION_ORDER.map((rel) => {
            const active = activeTag === rel;
            return (
              <button
                key={rel}
                type="button"
                className={`rc-mini-pill${active ? ' is-active' : ''}`}
                aria-pressed={active}
                disabled={busy}
                onClick={() => {
                  if (active) return;
                  void onPatch(item, {
                    expected_case_version: item.case_version,
                    selected_relation: rel,
                  });
                }}
              >
                {RAG_RELATION_LABELS[rel]}
              </button>
            );
          })}
        </div>
      ) : null}

      {/* 删废卡专项二选一防呆（绝不参与一键全选）；仅在存在待决策或说明文案时挂载 */}
      {pruneBoxMode ? (
        <div className="rc-prune-box">
          {pruneBoxMode === 'disambiguate' ? (
            <>
              <p className="rc-prune-note">
                删废卡默认<strong>不参与一键全选</strong>。请确认删除原因，避免把弱模型写差的卡片误训成「不需要出卡」：
              </p>
              <div className="rc-prune-actions">
                <button
                  type="button"
                  className="ps-btn ps-btn--primary ps-btn--sm"
                  disabled={busy}
                  onClick={() =>
                    void onPatch(item, {
                      expected_case_version: item.case_version,
                      prune_resolution: 'confirm_no_card',
                      action: 'approve',
                      training_authorized: batchTrainingAuthorized,
                    })
                  }
                >
                  确实不用出卡（采纳{batchTrainingAuthorized ? '并授权训练' : ''}）
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  disabled={busy}
                  onClick={() =>
                    void onPatch(item, {
                      expected_case_version: item.case_version,
                      prune_resolution: 'bad_model_output',
                    })
                  }
                >
                  只是模型写差了（忽略）
                </button>
              </div>
            </>
          ) : pruneBoxMode === 'auto_retracted_rewrite' ? (
            <p className="rc-prune-note">
              ✓ 删卡后 30 秒内检测到同句/同议题续写或手动建卡，已自动抵消撤销，不会进入训练。
            </p>
          ) : (
            <p className="rc-prune-note">已标为「只是模型写差了」，已安全排除出训练集。</p>
          )}
        </div>
      ) : null}

      {/* 单条状态与独立训练授权控制 */}
      <div className="rc-card-footer">
        <span className="rc-meta-wf">{ROUTING_WORKFLOW_LABELS[item.workflow]} · v{item.case_version}</span>
        <div className="rc-card-footer-actions">
          {isPending && !isPruneDisambiguate ? (
            <>
              <button
                type="button"
                className="rc-link-btn rc-link-btn--primary"
                disabled={busy}
                onClick={() =>
                  void onPatch(item, {
                    expected_case_version: item.case_version,
                    action: 'approve',
                    training_authorized: batchTrainingAuthorized,
                  })
                }
              >
                单条确认
              </button>
              <button
                type="button"
                className="rc-link-btn"
                disabled={busy}
                onClick={() =>
                  void onPatch(item, {
                    expected_case_version: item.case_version,
                    action: 'reject',
                  })
                }
              >
                忽略
              </button>
            </>
          ) : null}
          {item.status === 'approved' ? (
            <>
              <label className="rc-auth-inline">
                <input
                  type="checkbox"
                  checked={optimisticAuth ?? item.training_authorized}
                  disabled={busy}
                  onChange={() => {
                    const nextAuth = !(optimisticAuth ?? item.training_authorized);
                    setOptimisticAuth(nextAuth);
                    void onPatch(item, {
                      expected_case_version: item.case_version,
                      training_authorized: nextAuth,
                    }).catch(() => {
                      setOptimisticAuth(null);
                    });
                  }}
                />
                <span>允许训练</span>
              </label>
              <button
                type="button"
                className="rc-link-btn rc-link-btn--danger"
                disabled={busy}
                onClick={() =>
                  void onPatch(item, {
                    expected_case_version: item.case_version,
                    action: 'revoke',
                  })
                }
              >
                撤回确认
              </button>
            </>
          ) : null}
        </div>
      </div>
    </article>
  );
}

/**
 * 思考图谱认知校准与方案偏好审核面板（Spec S2）：
 * - 按纠偏价值分（disagreement_score）降序置顶；已对齐常规样本折叠展示；
 * - 弱模型来源清晰标识；删废卡严格排除出一键全选并强制二选一；
 * - 本人核对确认与独立「训练授权」物理分离（训练授权默认关闭，严禁静默入训）。
 */
export function RoutingCalibrationSection({
  cases,
  summary,
  loading = false,
  error = '',
  compact = false,
  onRefresh,
  onCaseUpdated,
  onBatchUpdated,
}: RoutingCalibrationSectionProps) {
  const [selectedIds, setSelectedIds] = useState<ReadonlySet<string>>(() => new Set());
  const [batchTrainingAuthorized, setBatchTrainingAuthorized] = useState(false);
  const [workflowFilter, setWorkflowFilter] = useState<'all' | RoutingWorkflow>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState('');
  const [actionFeedback, setActionFeedback] = useState('');

  const visibleCases = useMemo(() => {
    const cleanQ = searchQuery.trim().toLocaleLowerCase();
    return cases.filter((c) => {
      if (workflowFilter !== 'all' && c.workflow !== workflowFilter) return false;
      if (!cleanQ) return true;
      const preview = extractRoutingCaseContextPreview(c);
      const hay = `${c.title} ${c.source_title ?? ''} ${c.generator_model ?? ''} ${preview.primaryQuote ?? ''} ${preview.constraints.join(' ')}`.toLocaleLowerCase();
      return hay.includes(cleanQ);
    });
  }, [cases, workflowFilter, searchQuery]);

  // 可参与一键批量审核的标准待审样本（硬性排除删废卡 wheel_noise_prune）
  const batchEligibleCases = useMemo(
    () =>
      visibleCases.filter(
        (c) =>
          (c.status === 'draft' || c.status === 'needs_review') &&
          c.signal_kind !== 'wheel_noise_prune' &&
          c.review_mode !== 'prune_disambiguate' &&
          c.default_batch_selected,
      ),
    [visibleCases],
  );

  // 已确认但尚未开启训练授权 / 已开启训练授权的样本集合（支持一键批量开关训练授权而无需逐条勾选）
  const approvedUnauthorizedCases = useMemo(
    () => visibleCases.filter((c) => c.status === 'approved' && !c.training_authorized),
    [visibleCases],
  );
  const approvedAuthorizedCases = useMemo(
    () => visibleCases.filter((c) => c.status === 'approved' && c.training_authorized),
    [visibleCases],
  );

  // 新到达的待审标准样本默认勾选（严禁包含删废卡）；已见过的样本保留用户的勾选状态，已离队的自动清理。
  // 以「是否见过」区分新样本，避免用户主动清空选择后，刷新列表又被整批重新勾上。
  const seenEligibleIdsRef = useRef<ReadonlySet<string>>(new Set());
  useEffect(() => {
    const eligibleIds = batchEligibleCases.map((c) => c.case_id);
    const seen = seenEligibleIdsRef.current;
    seenEligibleIdsRef.current = new Set(eligibleIds);
    setSelectedIds((prev) => {
      const next = new Set<string>();
      for (const cid of eligibleIds) {
        if (!seen.has(cid) || prev.has(cid)) next.add(cid);
      }
      return next;
    });
  }, [batchEligibleCases]);

  // 严格保持后端按 disagreement_score DESC 排序：高纠偏 + 删废卡置顶；低纠偏常规样本折叠
  const { priorityCases, alignedCases } = useMemo(() => {
    const priority: RoutingCaseItem[] = [];
    const aligned: RoutingCaseItem[] = [];
    for (const item of visibleCases) {
      if (item.signal_kind === 'wheel_noise_prune' || item.disagreement_score >= 0.15) {
        priority.push(item);
      } else {
        aligned.push(item);
      }
    }
    return { priorityCases: priority, alignedCases: aligned };
  }, [visibleCases]);

  const toggleSelect = (caseId: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(caseId)) next.delete(caseId);
      else next.add(caseId);
      return next;
    });
  };

  const allEligibleSelected =
    batchEligibleCases.length > 0 &&
    batchEligibleCases.every((c) => selectedIds.has(c.case_id));

  const toggleSelectAll = () => {
    if (allEligibleSelected) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(batchEligibleCases.map((c) => c.case_id)));
    }
  };

  const handlePatch = async (
    item: RoutingCaseItem,
    payload: Parameters<typeof patchRoutingCase>[1],
  ) => {
    setBusy(true);
    setActionError('');
    setActionFeedback('');
    try {
      const updated = await patchRoutingCase(item.case_id, payload);
      onCaseUpdated(updated);
      if (payload.prune_resolution === 'bad_model_output') {
        setActionFeedback('已标记为「模型写差了」并忽略该删废卡样本');
      } else if (payload.prune_resolution === 'confirm_no_card') {
        setActionFeedback(
          updated.training_authorized
            ? '已确认「确实不用出卡」并开启训练授权'
            : '已确认「确实不用出卡」（未开启训练授权）',
        );
      } else if (payload.action === 'approve') {
        setActionFeedback(
          updated.training_authorized ? '已确认并允许用于微调' : '已保存本人确认（未授权训练）',
        );
      } else if (payload.action === 'revoke') {
        setActionFeedback('已撤回确认与训练授权');
      } else if (payload.action === 'reject') {
        setActionFeedback('已忽略该条样本');
      } else if (payload.selected_relation) {
        setActionFeedback(`已修正关系为「${RAG_RELATION_LABELS[payload.selected_relation]}」`);
      } else if (typeof payload.training_authorized === 'boolean') {
        setActionFeedback(payload.training_authorized ? '已开启训练授权' : '已关闭训练授权');
      } else {
        setActionFeedback('已更新软概率权重');
      }
    } catch (cause: unknown) {
      setActionError(cause instanceof Error && cause.message ? cause.message : '更新样本失败');
      throw cause;
    } finally {
      setBusy(false);
    }
  };

  const handleBatch = async (action: 'approve' | 'reject') => {
    const targets = batchEligibleCases.filter((c) => selectedIds.has(c.case_id));
    if (targets.length === 0) return;
    setBusy(true);
    setActionError('');
    setActionFeedback('');
    try {
      const expectedVersions: Record<string, number> = {};
      for (const item of targets) {
        expectedVersions[item.case_id] = item.case_version;
      }
      const res = await batchReviewRoutingCases({
        case_ids: targets.map((t) => t.case_id),
        action,
        training_authorized: action === 'approve' ? batchTrainingAuthorized : false,
        expected_versions: expectedVersions,
        include_noise_prune: false,
      });
      onBatchUpdated(res.cases);
      setActionFeedback(
        action === 'approve'
          ? res.training_authorized
            ? `已一键确认 ${res.updated_count} 条并授权用于微调 0.6B 网关`
            : `已一键确认 ${res.updated_count} 条（仅保存确认，未开启训练授权）`
          : `已批量忽略 ${res.updated_count} 条待审样本`,
      );
    } catch (cause: unknown) {
      setActionError(cause instanceof Error && cause.message ? cause.message : '批量操作失败');
    } finally {
      setBusy(false);
    }
  };

  const handleBatchApprovedAuth = async (action: 'authorize_training' | 'revoke_training') => {
    const targets =
      action === 'authorize_training' ? approvedUnauthorizedCases : approvedAuthorizedCases;
    if (targets.length === 0) return;
    setBusy(true);
    setActionError('');
    setActionFeedback('');
    try {
      const expectedVersions: Record<string, number> = {};
      for (const item of targets) {
        expectedVersions[item.case_id] = item.case_version;
      }
      const res = await batchReviewRoutingCases({
        case_ids: targets.map((t) => t.case_id),
        action,
        expected_versions: expectedVersions,
      });
      onBatchUpdated(res.cases);
      setActionFeedback(
        action === 'authorize_training'
          ? `已批量为 ${res.updated_count} 条已确认样本开启 0.6B 网关训练授权`
          : `已批量撤回 ${res.updated_count} 条样本的训练授权（本人确认状态保留）`,
      );
    } catch (cause: unknown) {
      setActionError(cause instanceof Error && cause.message ? cause.message : '批量更新训练授权失败');
    } finally {
      setBusy(false);
    }
  };

  const selectedCount = batchEligibleCases.filter((c) => selectedIds.has(c.case_id)).length;
  const pendingNoiseCount = summary?.noise_prune_pending_count ?? 0;

  return (
    <section
      className={`rc-section${compact ? ' rc-section--compact' : ''}`}
      aria-label="认知网关与方案偏好校准"
    >
      <div className="rc-header">
        <div className="rc-header-title">
          <h3>认知网关纠偏与方案校准</h3>
          {summary ? (
            <div className="rc-summary-badges">
              <span className="rc-badge">共 {summary.total} 条</span>
              <span className="rc-badge rc-badge--auth">
                已授权训练 {summary.authorized_count} 条
              </span>
              {pendingNoiseCount > 0 ? (
                <span className="rc-badge rc-badge--weak-model">
                  删废卡待二选一 {pendingNoiseCount} 条
                </span>
              ) : null}
            </div>
          ) : null}
        </div>
        <button
          type="button"
          className="ps-btn ps-btn--ghost ps-btn--sm"
          disabled={loading || busy}
          onClick={onRefresh}
        >
          {loading ? '同步中…' : '刷新'}
        </button>
      </div>

      {summary && summary.total > 0 ? (
        <div className="rc-qtype-strip" aria-label="三题型分布统计">
          <span>
            多选 choice：<strong>{summary.authorized_question_types.choice ?? 0}</strong> /{' '}
            {summary.question_types.choice ?? 0}
          </span>
          <span>
            打分 score：<strong>{summary.authorized_question_types.score ?? 0}</strong> /{' '}
            {summary.question_types.score ?? 0}
          </span>
          <span>
            是非 boolean：<strong>{summary.authorized_question_types.noul ?? 0}</strong> /{' '}
            {summary.question_types.noul ?? 0}
          </span>
          <span>
            独立日记组：<strong>{summary.authorized_group_count}</strong> / {summary.group_count}
          </span>
        </div>
      ) : null}

      {error ? (
        <p className="rc-banner rc-banner--err" role="alert">
          {error}
        </p>
      ) : null}
      {actionError ? (
        <p className="rc-banner rc-banner--err" role="alert">
          {actionError}
        </p>
      ) : null}
      {actionFeedback ? (
        <p className="rc-banner rc-banner--ok" role="status">
          {actionFeedback}
        </p>
      ) : null}

      {!loading && cases.length === 0 ? (
        <p className="rc-empty">
          暂无画布伴随样本。在思考图谱中触发深挖/挑战、引入或忽略 📎 参考、删废卡，或在多方案议题上点击「拍板倾向」，样本会自动暂存到此待你核对。
        </p>
      ) : null}

      {cases.length > 0 ? (
        <div className="rc-filter-bar" role="region" aria-label="按认知通道或关键词筛选样本">
          <div className="rc-workflow-pills" role="group" aria-label="认知通道筛选">
            {(
              [
                ['all', `全部通道 (${cases.length})`],
                ['graph_choice', `方案权衡 (${cases.filter((c) => c.workflow === 'graph_choice').length})`],
                ['thinking_gate', `网关门控 (${cases.filter((c) => c.workflow === 'thinking_gate').length})`],
                ['sidecar_rag', `旁路参考 (${cases.filter((c) => c.workflow === 'sidecar_rag').length})`],
              ] as const
            ).map(([wf, label]) => (
              <button
                key={wf}
                type="button"
                className={`rc-mini-pill${workflowFilter === wf ? ' is-active' : ''}`}
                aria-pressed={workflowFilter === wf}
                onClick={() => setWorkflowFilter(wf)}
              >
                {label}
              </button>
            ))}
          </div>
          {!compact ? (
            <input
              type="search"
              className="ps-input"
              style={{ maxWidth: 230, padding: '4px 10px', fontSize: '12px' }}
              placeholder="搜标题、原文切片或来源画板…"
              aria-label="筛选路由校准样本"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          ) : null}
        </div>
      ) : null}

      {!loading && cases.length > 0 && visibleCases.length === 0 ? (
        <p className="rc-empty">当前筛选条件下没有匹配的校准样本。</p>
      ) : null}

      {approvedUnauthorizedCases.length > 0 || approvedAuthorizedCases.length > 0 ? (
        <div className="rc-approved-auth-bar" role="region" aria-label="已确认样本批量训练授权治理">
          <span>
            已确认样本训练授权：<strong>{approvedAuthorizedCases.length}</strong> 条已授权 ·{' '}
            <strong>{approvedUnauthorizedCases.length}</strong> 条仅确认未入训
          </span>
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            {approvedUnauthorizedCases.length > 0 ? (
              <button
                type="button"
                className="ps-btn ps-btn--primary ps-btn--sm"
                disabled={busy}
                onClick={() => void handleBatchApprovedAuth('authorize_training')}
              >
                ⚡ 批量开启训练授权（{approvedUnauthorizedCases.length}）
              </button>
            ) : null}
            {approvedAuthorizedCases.length > 0 ? (
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={busy}
                onClick={() => void handleBatchApprovedAuth('revoke_training')}
              >
                撤回训练授权（{approvedAuthorizedCases.length}）
              </button>
            ) : null}
          </div>
        </div>
      ) : null}

      {batchEligibleCases.length > 0 ? (
        <div className="rc-batch-bar" role="region" aria-label="一键批量审核与训练授权">
          <div className="rc-batch-toggles">
            <label className="rc-check-label">
              <input
                type="checkbox"
                checked={allEligibleSelected}
                disabled={busy}
                onChange={toggleSelectAll}
              />
              <span>
                全选标准待审样本（{selectedCount}/{batchEligibleCases.length}
                {pendingNoiseCount > 0 ? '，不含删废卡' : ''}）
              </span>
            </label>
            <label className="rc-check-label rc-check-label--auth">
              <input
                type="checkbox"
                checked={batchTrainingAuthorized}
                disabled={busy}
                onChange={(e) => setBatchTrainingAuthorized(e.target.checked)}
              />
              <span>允许用于微调个人 0.6B 网关（训练授权）</span>
            </label>
          </div>
          <div className="rc-batch-actions">
            <button
              type="button"
              className="ps-btn ps-btn--primary ps-btn--sm"
              disabled={busy || selectedCount === 0}
              onClick={() => void handleBatch('approve')}
            >
              一键确认入库（{selectedCount}）
            </button>
            <button
              type="button"
              className="ps-btn ps-btn--ghost ps-btn--sm"
              disabled={busy || selectedCount === 0}
              onClick={() => void handleBatch('reject')}
            >
              批量忽略
            </button>
          </div>
        </div>
      ) : null}

      {priorityCases.length > 0 ? (
        <div className="rc-list">
          {priorityCases.map((item) => (
            <RoutingCaseCard
              key={item.case_id}
              item={item}
              selectedForBatch={selectedIds.has(item.case_id)}
              batchTrainingAuthorized={batchTrainingAuthorized}
              busy={busy}
              onToggleSelect={toggleSelect}
              onPatch={handlePatch}
            />
          ))}
        </div>
      ) : null}

      {alignedCases.length > 0 ? (
        <details className="rc-aligned-group">
          <summary>
            模型已猜准的常规样本（{alignedCases.length} 条 · 纠偏分 &lt; 15%）
          </summary>
          <div className="rc-list rc-list--aligned">
            {alignedCases.map((item) => (
              <RoutingCaseCard
                key={item.case_id}
                item={item}
                selectedForBatch={selectedIds.has(item.case_id)}
                batchTrainingAuthorized={batchTrainingAuthorized}
                busy={busy}
                onToggleSelect={toggleSelect}
                onPatch={handlePatch}
              />
            ))}
          </div>
        </details>
      ) : null}
    </section>
  );
}
