import {
  verifyCodePointEvidence,
  type CheckpointRecord,
  type EvidenceSpan,
  type MirrorPrediction,
  type PreferenceTier,
  type RoutingCaseItem,
  type RoutingCaseStatus,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export interface WeighedIssueSelection {
  selectedOptionId: string;
  confidenceTier: PreferenceTier;
  primaryProb: number | null;
  caseId?: string;
  caseVersion?: number;
  status?: RoutingCaseStatus;
  trainingAuthorized?: boolean;
  mirrorPrediction?: MirrorPrediction | null;
  rationaleNote?: string;
}

const ACTIVE_WEIGHED_STATUSES: ReadonlySet<RoutingCaseStatus> = new Set([
  'draft',
  'needs_review',
  'approved',
]);
const RATIONALE_LINE_PREFIX = '拍板理由：';

export interface WeighableOptionInfo {
  optionId: string;
  nodeId: string;
  text: string;
  prosSummary: string[];
  consSummary: string[];
  proCount: number;
  conCount: number;
  archived: boolean;
}

export interface WeighableIssueContext {
  issueNode: ThinkingNode;
  options: WeighableOptionInfo[];
  defaultSelectedOptionId: string;
}

export interface RollbackOptionContrast {
  issueLabel: string;
  activeOptionLabels: string[];
  archivedOptionLabels: string[];
}

/**
 * 与后端 server/routing_dataset.py::is_personal_eligible_node 完全同构的防污染围栏：
 * 硬性拒绝外部 source 文献节点、未采纳 candidate 卡片、ghost_question、
 * personal_eligible === false 以及未授权的 reference 文献派生卡片。
 */
export function isPersonalEligibleNode(
  node: ThinkingNode | null | undefined,
): node is ThinkingNode {
  if (!node) return false;
  if (node.kind === 'source' || node.kind === 'ghost_question') return false;
  if (node.stage && node.stage !== 'committed') return false;
  if (node.personal_eligible === false) return false;
  const origin = node.origin ?? 'body';
  if (origin === 'reference' && node.personal_eligible !== true) return false;
  return true;
}

/** 沿父链查找所属 issue 根节点 ID（用于 30s 删废卡交互自抵消与方案权衡归属）。 */
export function resolveRootIssueId(
  graph: ThinkingGraphState,
  node: ThinkingNode,
): string | null {
  if (node.kind === 'issue') return node.id;
  if (!node.parent_id) return null;
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  let cursor: string | null = node.parent_id;
  const seen = new Set<string>();
  let lastValid: string | null = node.parent_id;
  while (cursor && !seen.has(cursor)) {
    seen.add(cursor);
    const cur = byId.get(cursor);
    if (!cur) break;
    lastValid = cursor;
    if (cur.kind === 'issue') return cursor;
    cursor = cur.parent_id;
  }
  return lastValid;
}

/**
 * 校验并对齐日记正文中的 Unicode code point 原文切片：
 * - 先走原有半开区间强校验；
 * - 若删卡后 3 秒内用户在别处插字导致偏移微移但原句仍完整留在正文中，重新定位其 code point 区间；
 * - 若原句已被删除则返回 null（不触发 wheel_noise_prune）。
 */
export function resolveBodyEvidenceForQuote(
  rawText: string,
  evidence: EvidenceSpan | undefined,
): EvidenceSpan | null {
  if (!evidence || !rawText) return null;
  if (evidence.source_type && evidence.source_type !== 'diary_body') return null;
  const quote = evidence.quote?.trim();
  if (!quote) return null;

  const exact = verifyCodePointEvidence(rawText, evidence);
  if (exact) {
    return {
      start: exact.cpStart,
      end: exact.cpEnd,
      quote: exact.quote,
      source_type: 'diary_body',
    };
  }

  const rawQuote = evidence.quote;
  const utf16Idx = rawText.indexOf(rawQuote);
  if (utf16Idx < 0) return null;
  const prefixChars = Array.from(rawText.slice(0, utf16Idx)).length;
  const quoteChars = Array.from(rawQuote).length;
  const candidate: EvidenceSpan = {
    start: prefixChars,
    end: prefixChars + quoteChars,
    quote: rawQuote,
    source_type: 'diary_body',
  };
  return verifyCodePointEvidence(rawText, candidate) ? candidate : null;
}

/** 仅允许已确认的 origin === 'body' 正文实线卡片且具备有效正文证据的节点进入删废卡采样。 */
export function isNoisePruneEligibleNode(
  node: ThinkingNode | null | undefined,
  rawText: string,
): node is ThinkingNode {
  if (!isPersonalEligibleNode(node)) return false;
  const origin = node.origin ?? 'body';
  if (origin !== 'body') return false;
  return resolveBodyEvidenceForQuote(rawText, node.evidence) !== null;
}

/**
 * 检查当前选中/聚焦的节点是否处于含 >= 2 个已确认个人备选方案（option）的 IBIS 决策子树：
 * - 支持直接选中 issue 节点，或选中其下属任一已确认个人 option 节点；
 * - 外部 source、candidate 或未授权 reference 节点严格排除，绝不混入拍板选项。
 */
export function findWeighableIssueContext(
  graph: ThinkingGraphState,
  targetNode: ThinkingNode | null | undefined,
): WeighableIssueContext | null {
  if (!isPersonalEligibleNode(targetNode)) return null;
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));

  let issueNode: ThinkingNode | null = null;
  let preselectedNodeId: string | null = null;
  if (targetNode.kind === 'issue') {
    issueNode = targetNode;
  } else if (targetNode.kind === 'option' && targetNode.parent_id) {
    const parent = byId.get(targetNode.parent_id);
    if (parent && parent.kind === 'issue' && isPersonalEligibleNode(parent)) {
      issueNode = parent;
      preselectedNodeId = targetNode.id;
    }
  }
  if (!issueNode) return null;

  const seenLabels = new Set<string>();
  const options: WeighableOptionInfo[] = [];
  for (const node of graph.nodes) {
    if (node.kind !== 'option' || node.parent_id !== issueNode.id) continue;
    if (!isPersonalEligibleNode(node)) continue;
    const text = node.label.replace(/\s+/g, ' ').trim().slice(0, 120);
    if (!text || seenLabels.has(text)) continue;
    seenLabels.add(text);

    const prosSummary: string[] = [];
    const consSummary: string[] = [];
    let proCount = 0;
    let conCount = 0;
    for (const child of graph.nodes) {
      if (child.parent_id !== node.id || !isPersonalEligibleNode(child)) continue;
      const cText = child.label.replace(/\s+/g, ' ').trim().slice(0, 60);
      if (child.kind === 'pro') {
        proCount += 1;
        if (cText && prosSummary.length < 2) prosSummary.push(cText);
      } else if (child.kind === 'con') {
        conCount += 1;
        if (cText && consSummary.length < 2) consSummary.push(cText);
      }
    }
    const optionId = node.id.startsWith('opt_') ? node.id : `opt_${node.id}`;
    options.push({
      optionId,
      nodeId: node.id,
      text,
      prosSummary,
      consSummary,
      proCount,
      conCount,
      archived: false,
    });
    if (options.length >= 6) break;
  }

  const firstOption = options[0];
  if (options.length < 2 || !firstOption) return null;
  const matchedPreselected = preselectedNodeId
    ? options.find((opt) => opt.nodeId === preselectedNodeId)
    : undefined;
  return {
    issueNode,
    options,
    defaultSelectedOptionId: matchedPreselected?.optionId ?? firstOption.optionId,
  };
}

/**
 * 解析画布底部「拍板倾向」浮条上下文：
 * 只读分支对比（comparePair）、时间轴预演态（scrubCkpt）或已打开节点聚焦栏时严禁弹出可写拍板条。
 */
export function resolveCanvasWeighableContext(params: {
  graph: ThinkingGraphState;
  selectedNode: ThinkingNode | null | undefined;
  focusedNode: ThinkingNode | null | undefined;
  isComparingBranches: boolean;
  isScrubbingTimeline: boolean;
}): WeighableIssueContext | null {
  if (params.focusedNode || params.isComparingBranches || params.isScrubbingTimeline) {
    return null;
  }
  return findWeighableIssueContext(params.graph, params.selectedNode);
}

/**
 * 与后端 compute_ibis_soft_probabilities 同构的前端软倾向实时预览公式（Spec §4.1）。
 */
export function previewIbisSoftProbabilities(
  options: ReadonlyArray<{
    optionId: string;
    proCount: number;
    conCount: number;
    archived?: boolean;
  }>,
  selectedOptionId: string,
  tier: PreferenceTier = 'clear',
  primaryProb?: number | null,
): Record<string, number> {
  const k = options.length;
  if (k < 2) return {};
  let alpha: number;
  if (typeof primaryProb === 'number' && Number.isFinite(primaryProb)) {
    const minAlpha = Math.max(Math.round((1 / k + 0.02) * 10000) / 10000, 0.36);
    alpha = Math.min(0.99, Math.max(minAlpha, primaryProb));
  } else if (tier === 'close_call') {
    alpha = Math.max(0.52, 1 / k + 0.04);
  } else if (tier === 'slight') {
    alpha = 0.7;
  } else if (tier === 'decisive') {
    alpha = 0.95;
  } else {
    alpha = 0.85;
  }

  const others = options.filter((o) => o.optionId !== selectedOptionId);
  if (others.length === 0) return { [selectedOptionId]: 1 };

  const logits = new Map<string, number>();
  let maxLogit = -Infinity;
  for (const opt of others) {
    const score = 0.35 * (opt.proCount - opt.conCount - (opt.archived ? 1 : 0));
    logits.set(opt.optionId, score);
    if (score > maxLogit) maxLogit = score;
  }
  const weights = new Map<string, number>();
  for (const [oid, score] of logits.entries()) {
    weights.set(oid, Math.exp(score - maxLogit));
  }

  const cap = alpha - 0.01;
  let remainingMass = 1 - alpha;
  const assigned = new Map<string, number>();
  let freeIds = Array.from(logits.keys());

  while (freeIds.length > 0) {
    const totalWeight = freeIds.reduce((sum, oid) => sum + (weights.get(oid) ?? 0), 0) || 1;
    const proposals = new Map<string, number>();
    for (const oid of freeIds) {
      proposals.set(oid, remainingMass * ((weights.get(oid) ?? 0) / totalWeight));
    }
    if (k < 3) {
      for (const [oid, val] of proposals.entries()) assigned.set(oid, val);
      break;
    }
    const over = freeIds.filter((oid) => (proposals.get(oid) ?? 0) >= cap);
    if (over.length === 0) {
      for (const [oid, val] of proposals.entries()) assigned.set(oid, val);
      break;
    }
    for (const oid of over) {
      assigned.set(oid, cap);
      remainingMass -= cap;
    }
    freeIds = freeIds.filter((oid) => !assigned.has(oid));
  }

  const rounded: Record<string, number> = {};
  let otherSum = 0;
  for (const opt of options) {
    if (opt.optionId === selectedOptionId) continue;
    const v = Math.round((assigned.get(opt.optionId) ?? 0) * 10000) / 10000;
    rounded[opt.optionId] = v;
    otherSum += v;
  }
  rounded[selectedOptionId] = Math.round((1 - otherSum) * 10000) / 10000;
  return rounded;
}

/** 根据主选概率反推最接近的 4 档把握度胶囊。 */
export function inferPreferenceTier(primaryProb: number, optionCount: number): PreferenceTier {
  const closeCallAlpha = Math.max(0.52, 1 / Math.max(2, optionCount) + 0.04);
  if (primaryProb <= (closeCallAlpha + 0.7) / 2) return 'close_call';
  if (primaryProb <= 0.775) return 'slight';
  if (primaryProb <= 0.9) return 'clear';
  return 'decisive';
}

/**
 * 预判回退到 targetCkpt 时，被归档分支与目标检查点是否在同一父 issue 下存在不同个人 option，
 * 用于在 CheckpointTimeline 中给出温和的方案对比采样提示（不泄露任何隐私）。
 */
export function detectRollbackOptionContrast(
  targetCkpt: CheckpointRecord | null,
  headCkpt: CheckpointRecord | null,
): RollbackOptionContrast | null {
  if (!targetCkpt || !headCkpt || targetCkpt.ckpt_id === headCkpt.ckpt_id) return null;

  const collect = (graph: ThinkingGraphState) => {
    const eligible = graph.nodes.filter((n) => isPersonalEligibleNode(n));
    const issues = new Map<string, { label: string; options: string[] }>();
    for (const n of eligible) {
      if (n.kind === 'issue') {
        issues.set(n.id, { label: n.label.trim(), options: [] });
      }
    }
    for (const n of eligible) {
      if (n.kind === 'option' && n.parent_id && issues.has(n.parent_id)) {
        const text = n.label.trim();
        const bucket = issues.get(n.parent_id);
        if (bucket && text && !bucket.options.includes(text)) {
          bucket.options.push(text);
        }
      }
    }
    return issues;
  };

  const targetIssues = collect(targetCkpt.graph);
  const headIssues = collect(headCkpt.graph);

  for (const [issueId, targetBucket] of targetIssues.entries()) {
    const headBucket = headIssues.get(issueId);
    if (!headBucket || targetBucket.options.length === 0) continue;
    const activeSet = new Set(targetBucket.options);
    const archivedOnly = headBucket.options.filter((label) => !activeSet.has(label));
    if (archivedOnly.length > 0) {
      return {
        issueLabel: targetBucket.label,
        activeOptionLabels: targetBucket.options,
        archivedOptionLabels: archivedOnly,
      };
    }
  }
  return null;
}

/** 将当前画布个人合规节点压缩成简短摘要，供通道 B 样本 state.graph_summary 使用。 */
export function buildCompactGraphSummary(graph: ThinkingGraphState, maxNodes = 12): string {
  const parts: string[] = [];
  for (const node of graph.nodes) {
    if (!isPersonalEligibleNode(node)) continue;
    const label = node.label.replace(/\s+/g, ' ').trim().slice(0, 36);
    if (!label) continue;
    parts.push(`[${node.kind}]${label}`);
    if (parts.length >= maxNodes) break;
  }
  return parts.join('；');
}

function stripStaleCaseBinding<T extends { selectedOptionId: string }>(selection: T): T {
  const copy = { ...selection } as Record<string, unknown>;
  delete copy.caseId;
  delete copy.caseVersion;
  delete copy.status;
  delete copy.trainingAuthorized;
  return copy as T;
}

function resolveAliveIssueKeyForOption(
  optNode: ThinkingNode,
  nodeById: ReadonlyMap<string, ThinkingNode>,
  aliveNodeIds: ReadonlySet<string>,
): string {
  let cursor = optNode.parent_id;
  const seen = new Set<string>([optNode.id]);
  while (cursor && !seen.has(cursor) && aliveNodeIds.has(cursor)) {
    seen.add(cursor);
    const parent = nodeById.get(cursor);
    if (!parent) break;
    if (parent.kind === 'issue') return parent.id;
    cursor = parent.parent_id;
  }
  return optNode.id;
}

/**
 * 剪枝、删卡或切换检查点后清理已失效的会话拍板倾向记录：
 * - 未传 survivingGraph 时，父议题或所选方案任一不在 aliveNodeIds 中即移除（保持旧契约）；
 * - 传入 survivingGraph 时，若原正文父议题被剪枝但已设为倾向的非正文（如 ai_diverged）备选方案卡
 *   仍存活于画布且满足个人合规条件，则剥离旧 case 绑定并重新归属到存活父议题或自身节点 ID，
 *   避免存活卡片丢失「★ 已倾向」标记且保证后续「取消倾向」可准确删除。
 */
export function pruneWeighedIssueSelections<T extends { selectedOptionId: string }>(
  selections: Record<string, T>,
  aliveNodeIds: ReadonlySet<string>,
  survivingGraph?: ThinkingGraphState,
): Record<string, T> {
  const entries = Object.entries(selections);
  if (entries.length === 0) return selections;
  const nodeById = survivingGraph
    ? new Map(survivingGraph.nodes.map((n) => [n.id, n]))
    : null;
  let changed = false;
  const next: Record<string, T> = {};
  const rehomed: Array<[string, T]> = [];
  for (const [issueKey, sel] of entries) {
    const rawOptId = sel.selectedOptionId.startsWith('opt_')
      ? sel.selectedOptionId.slice(4)
      : sel.selectedOptionId;
    const hasIssue = aliveNodeIds.has(issueKey);
    const hasOption =
      aliveNodeIds.has(sel.selectedOptionId) || aliveNodeIds.has(rawOptId);
    if (hasIssue && hasOption) {
      next[issueKey] = sel;
      continue;
    }
    changed = true;
    if (!hasIssue && hasOption && nodeById) {
      const optNode = nodeById.get(rawOptId) ?? nodeById.get(sel.selectedOptionId);
      if (
        optNode &&
        optNode.kind === 'option' &&
        isPersonalEligibleNode(optNode) &&
        (optNode.origin ?? 'body') !== 'body'
      ) {
        const nextIssueKey = resolveAliveIssueKeyForOption(optNode, nodeById, aliveNodeIds);
        if (aliveNodeIds.has(nextIssueKey)) {
          rehomed.push([nextIssueKey, stripStaleCaseBinding(sel)]);
        }
      }
    }
  }
  for (const [nextIssueKey, sel] of rehomed) {
    if (!(nextIssueKey in next)) {
      next[nextIssueKey] = sel;
    }
  }
  return changed ? next : selections;
}

/** 从已选方案节点备注中提取最近一次拍板理由（供刷新水合与检查点对齐复用）。 */
export function extractRationaleNoteFromGraph(
  graph: ThinkingGraphState | null | undefined,
  selectedOptionId: string,
): string | undefined {
  if (!graph || !selectedOptionId) return undefined;
  const rawOptId = selectedOptionId.startsWith('opt_')
    ? selectedOptionId.slice(4)
    : selectedOptionId;
  const chosenNode = graph.nodes.find(
    (n) =>
      n.id === selectedOptionId ||
      n.id === rawOptId ||
      `opt_${n.id}` === selectedOptionId,
  );
  const note = chosenNode?.note;
  if (!note) return undefined;
  for (const line of note.split('\n')) {
    const trimmed = line.trim();
    if (trimmed.startsWith(RATIONALE_LINE_PREFIX)) {
      const value = trimmed.slice(RATIONALE_LINE_PREFIX.length).trim();
      if (value) return value;
    }
  }
  return undefined;
}

function resolveIssueNodeIdFromRoutingCase(item: RoutingCaseItem): string {
  const metaIssue = item.context_meta?.issue_node_id;
  if (typeof metaIssue === 'string' && metaIssue.trim()) {
    return metaIssue.trim();
  }
  const prefix = `ibis:${item.diary_id}:`;
  if (item.dedup_key && item.dedup_key.startsWith(prefix)) {
    return item.dedup_key.slice(prefix.length).trim();
  }
  return '';
}

/**
 * 将后端已持久化的 graph_choice / ibis_option_weighing 路由案例水合为会话拍板映射：
 * - 仅采纳活跃状态（draft / needs_review / approved），忽略已驳回/撤销/失效记录；
 * - 同一议题存在多条时保留 updated_at 最新的一条；
 * - 传入 graph 时一并从所选方案 note 恢复「拍板理由：...」，传入 aliveNodeIds 时过滤已删节点。
 */
export function hydrateWeighedIssueSelections(
  cases: readonly RoutingCaseItem[],
  options?: {
    graph?: ThinkingGraphState | null;
    aliveNodeIds?: ReadonlySet<string>;
  },
): Record<string, WeighedIssueSelection> {
  const latestUpdatedAt = new Map<string, string>();
  const hydrated: Record<string, WeighedIssueSelection> = {};

  for (const item of cases) {
    if (item.signal_kind !== 'ibis_option_weighing') continue;
    if (!ACTIVE_WEIGHED_STATUSES.has(item.status)) continue;

    const issueNodeId = resolveIssueNodeIdFromRoutingCase(item);
    const goldEntry = item.gold?.endorsed_option;
    const selectedOptionId =
      typeof goldEntry?.answer === 'string' ? goldEntry.answer.trim() : '';
    if (!issueNodeId || !selectedOptionId) continue;

    const prevUpdatedAt = latestUpdatedAt.get(issueNodeId);
    const itemUpdatedAt = typeof item.updated_at === 'string' ? item.updated_at : '';
    if (prevUpdatedAt !== undefined && itemUpdatedAt < prevUpdatedAt) {
      continue;
    }

    const probs = goldEntry?.probabilities;
    const rawProb = probs && typeof probs[selectedOptionId] === 'number'
      ? probs[selectedOptionId]
      : null;
    const primaryProb =
      typeof rawProb === 'number' && Number.isFinite(rawProb) ? rawProb : null;

    const spec = item.questions?.endorsed_option;
    const optionCount =
      spec && spec.type === 'choice'
        ? Math.max(2, Object.keys(spec.criteria).length)
        : Math.max(2, Object.keys(probs ?? {}).length || 2);
    const confidenceTier =
      primaryProb !== null ? inferPreferenceTier(primaryProb, optionCount) : 'clear';
    const rationaleNote = extractRationaleNoteFromGraph(options?.graph, selectedOptionId);

    latestUpdatedAt.set(issueNodeId, itemUpdatedAt);
    hydrated[issueNodeId] = {
      selectedOptionId,
      confidenceTier,
      primaryProb,
      caseId: item.case_id,
      caseVersion: item.case_version,
      status: item.status,
      trainingAuthorized: Boolean(item.training_authorized),
      ...(rationaleNote ? { rationaleNote } : {}),
    };
  }

  if (options?.aliveNodeIds) {
    return pruneWeighedIssueSelections(hydrated, options.aliveNodeIds);
  }
  return hydrated;
}
