import {
  CARD_META,
  getCheckpointNodeCount,
  type BranchDiffField,
  type BranchDiffStatus,
  type BranchNodeDiffInfo,
  type CardKind,
  type CheckpointDeltaNodeDigest,
  type CheckpointRecord,
  type CheckpointTriggerKind,
  type PinnedReference,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export const CHECKPOINT_TRIGGER_LABELS: Record<CheckpointTriggerKind, string> = {
  text_milestone: '写作推进',
  node_diverge: '节点发散',
  ref_attach: '引入参考',
  manual: '手动打点',
};

const NODE_KIND_PRIORITY: Record<CardKind, number> = {
  option: 1,
  conclusion: 2,
  formula: 3,
  issue: 4,
  action: 5,
  pro: 6,
  con: 7,
  fact: 8,
  source: 9,
  ghost_question: 10,
};

export interface CheckpointStepDelta {
  addedNodes: ThinkingNode[];
  updatedNodes: ThinkingNode[];
  addedNodeCount: number;
  updatedNodeCount: number;
  removedNodeCount: number;
  reparentedNodeCount: number;
  addedPinnedRefs: PinnedReference[];
  textDiffKind: 'unchanged' | 'added' | 'modified' | 'deleted';
  textSnippet: string;
  triggerLabel: string;
}

export interface ArchivedStepView {
  ckpt: CheckpointRecord;
  stepNumber: number;
  delta: CheckpointStepDelta;
}

export interface ArchivedBranchGroup {
  branchKey: string;
  branchName: string;
  forkParentCkptId: string | null;
  activeForkCkptId: string | null;
  activeForkStep: number | null;
  isAfterHead: boolean;
  isSubFork: boolean;
  forkRelationLabel: string;
  headline: string;
  items: CheckpointRecord[];
  steps: ArchivedStepView[];
  branchDelta: CheckpointStepDelta;
  latestNote: string | null;
  createdAtRangeLabel: string;
}

export interface ArchivedBranchesModel {
  groups: ArchivedBranchGroup[];
  forkCountByActiveCkptId: Map<string, number>;
}

export function formatCheckpointTime(iso: string): string {
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  } catch {
    return '';
  }
}

function truncateText(raw: string, maxChars: number): string {
  const normalized = raw.replace(/\s+/g, ' ').trim();
  if (normalized.length <= maxChars) return normalized;
  return `${normalized.slice(0, Math.max(1, maxChars - 1)).trimEnd()}…`;
}

function sortHighlightNodes(nodes: ThinkingNode[], focusNodeId?: string | null): ThinkingNode[] {
  return [...nodes].sort((a, b) => {
    if (focusNodeId) {
      if (a.id === focusNodeId && b.id !== focusNodeId) return -1;
      if (b.id === focusNodeId && a.id !== focusNodeId) return 1;
    }
    const aCommitted = a.stage !== 'candidate' ? 0 : 1;
    const bCommitted = b.stage !== 'candidate' ? 0 : 1;
    if (aCommitted !== bCommitted) return aCommitted - bCommitted;
    return (NODE_KIND_PRIORITY[a.kind] ?? 99) - (NODE_KIND_PRIORITY[b.kind] ?? 99);
  });
}

export function computeBodyTextDiff(
  prevBody: string,
  currBody: string,
  maxChars = 108,
): { kind: 'unchanged' | 'added' | 'modified' | 'deleted'; snippet: string } {
  if (currBody === prevBody) {
    return { kind: 'unchanged', snippet: '' };
  }
  const minLen = Math.min(prevBody.length, currBody.length);
  let prefix = 0;
  while (prefix < minLen && prevBody.charCodeAt(prefix) === currBody.charCodeAt(prefix)) {
    prefix += 1;
  }
  let suffix = 0;
  const maxSuffix = minLen - prefix;
  while (
    suffix < maxSuffix &&
    prevBody.charCodeAt(prevBody.length - 1 - suffix) ===
      currBody.charCodeAt(currBody.length - 1 - suffix)
  ) {
    suffix += 1;
  }

  const inserted = currBody.slice(prefix, currBody.length - suffix).trim();
  const removed = prevBody.slice(prefix, prevBody.length - suffix).trim();

  if (inserted.length > 0) {
    return {
      kind: removed.length > 0 ? 'modified' : 'added',
      snippet: truncateText(inserted, maxChars),
    };
  }
  if (removed.length > 0) {
    return {
      kind: 'deleted',
      snippet: truncateText(removed, maxChars),
    };
  }
  // 仅空白字符变化
  return { kind: 'unchanged', snippet: '' };
}

function digestToPreviewNode(digest: CheckpointDeltaNodeDigest): ThinkingNode {
  const safeKind: CardKind = Object.prototype.hasOwnProperty.call(CARD_META, digest.kind)
    ? digest.kind
    : 'fact';
  return {
    id: digest.id,
    kind: safeKind,
    label: digest.label,
    parent_id: null,
    tag: digest.tag ?? undefined,
    icon: digest.icon ?? undefined,
    stage: digest.stage ?? 'committed',
  };
}

export function summarizeCheckpointDelta(
  item: CheckpointRecord,
  parent: CheckpointRecord | null,
): CheckpointStepDelta {
  const triggerKind: CheckpointTriggerKind = item.trigger_kind ?? 'text_milestone';
  const triggerLabel = CHECKPOINT_TRIGGER_LABELS[triggerKind] ?? '写作推进';
  const parentRefIds = new Set((parent?.pinned_rag ?? []).map((r) => r.ref_id));
  const addedPinnedRefs = (item.pinned_rag ?? []).filter((r) => !parentRefIds.has(r.ref_id));

  const itemSummaryOnly = Boolean(item.summary_only);
  const parentSummaryOnly = Boolean(parent?.summary_only);

  // 当任一端仍处于 summary_only 时，严禁将已水合图谱与空数组直接做差（避免产生 +180 张卡的伪爆炸差异）
  if (itemSummaryOnly || parentSummaryOnly) {
    const isDirectParent = (parent?.ckpt_id ?? null) === (item.parent_ckpt_id ?? null);
    const ds = isDirectParent ? item.delta_summary : null;
    if (ds) {
      const addedNodes = sortHighlightNodes(
        ds.added_nodes.map(digestToPreviewNode),
        item.focus_node_id,
      );
      const updatedNodes = sortHighlightNodes(
        ds.updated_nodes.map(digestToPreviewNode),
        item.focus_node_id,
      );
      return {
        addedNodes,
        updatedNodes,
        addedNodeCount: Math.max(addedNodes.length, ds.added_count ?? 0),
        updatedNodeCount: Math.max(updatedNodes.length, ds.updated_count ?? 0),
        removedNodeCount: Math.max(0, ds.removed_count ?? 0),
        reparentedNodeCount: Math.max(0, ds.reparented_count ?? 0),
        addedPinnedRefs,
        textDiffKind: ds.text_diff_kind ?? 'unchanged',
        textSnippet: ds.text_snippet ?? '',
        triggerLabel,
      };
    }

    const currCount = getCheckpointNodeCount(item);
    const prevCount = parent ? getCheckpointNodeCount(parent) : 0;
    const netAdded = Math.max(0, currCount - prevCount);
    const netRemoved = Math.max(0, prevCount - currCount);
    const previewSnippet = truncateText(item.body_preview ?? '', 108);
    return {
      addedNodes: [],
      updatedNodes: [],
      addedNodeCount: netAdded,
      updatedNodeCount: 0,
      removedNodeCount: netRemoved,
      reparentedNodeCount: 0,
      addedPinnedRefs,
      textDiffKind: !parent && previewSnippet ? 'added' : 'unchanged',
      textSnippet: !parent ? previewSnippet : '',
      triggerLabel,
    };
  }

  const parentNodes = parent?.graph.nodes ?? [];
  const parentNodeById = new Map(parentNodes.map((n) => [n.id, n]));
  const currNodeIds = new Set(item.graph.nodes.map((n) => n.id));

  const addedRaw: ThinkingNode[] = [];
  const updatedRaw: ThinkingNode[] = [];
  let reparentedNodeCount = 0;
  for (const node of item.graph.nodes) {
    const prev = parentNodeById.get(node.id);
    if (!prev) {
      addedRaw.push(node);
    } else {
      const contentChanged =
        prev.label !== node.label ||
        prev.kind !== node.kind ||
        prev.stage !== node.stage ||
        (prev.tag ?? '') !== (node.tag ?? '') ||
        (prev.icon ?? '') !== (node.icon ?? '') ||
        (prev.latex ?? '') !== (node.latex ?? '');
      const parentChanged = (prev.parent_id ?? null) !== (node.parent_id ?? null);
      if (parentChanged) {
        reparentedNodeCount += 1;
      }
      if (contentChanged || parentChanged) {
        updatedRaw.push(node);
      }
    }
  }

  let removedNodeCount = 0;
  for (const prevNode of parentNodes) {
    if (!currNodeIds.has(prevNode.id)) {
      removedNodeCount += 1;
    }
  }

  const addedNodes = sortHighlightNodes(addedRaw, item.focus_node_id);
  const updatedNodes = sortHighlightNodes(updatedRaw, item.focus_node_id);

  const textDiff = parent
    ? computeBodyTextDiff(parent.diary_body_snapshot ?? '', item.diary_body_snapshot ?? '')
    : {
        kind: (item.diary_body_snapshot ?? '').trim() ? ('added' as const) : ('unchanged' as const),
        snippet: truncateText(item.diary_body_snapshot ?? '', 108),
      };

  return {
    addedNodes,
    updatedNodes,
    addedNodeCount: addedNodes.length,
    updatedNodeCount: updatedNodes.length,
    removedNodeCount,
    reparentedNodeCount,
    addedPinnedRefs,
    textDiffKind: textDiff.kind,
    textSnippet: textDiff.snippet,
    triggerLabel,
  };
}

function summarizeBranchDeltaAcrossSteps(
  steps: ArchivedStepView[],
  tip: CheckpointRecord,
  forkParent: CheckpointRecord | null,
): CheckpointStepDelta {
  if (!tip.summary_only && (!forkParent || !forkParent.summary_only)) {
    return summarizeCheckpointDelta(tip, forkParent);
  }
  if (steps.length === 1 && steps[0]) {
    return steps[0].delta;
  }
  const addedMap = new Map<string, ThinkingNode>();
  const updatedMap = new Map<string, ThinkingNode>();
  let totalAdded = 0;
  let totalUpdated = 0;
  let totalRemoved = 0;
  let totalReparented = 0;
  let latestTextKind: CheckpointStepDelta['textDiffKind'] = 'unchanged';
  let latestTextSnippet = '';

  for (const step of steps) {
    const d = step.delta;
    totalAdded += d.addedNodeCount;
    totalUpdated += d.updatedNodeCount;
    totalRemoved += d.removedNodeCount;
    totalReparented += d.reparentedNodeCount;
    for (const n of d.addedNodes) {
      addedMap.set(n.id, n);
      updatedMap.delete(n.id);
    }
    for (const n of d.updatedNodes) {
      if (!addedMap.has(n.id)) {
        updatedMap.set(n.id, n);
      }
    }
    if (d.textDiffKind !== 'unchanged' && d.textSnippet) {
      latestTextKind = d.textDiffKind;
      latestTextSnippet = d.textSnippet;
    }
  }

  const parentRefIds = new Set((forkParent?.pinned_rag ?? []).map((r) => r.ref_id));
  const addedPinnedRefs = (tip.pinned_rag ?? []).filter((r) => !parentRefIds.has(r.ref_id));
  const triggerKind: CheckpointTriggerKind = tip.trigger_kind ?? 'text_milestone';
  const triggerLabel = CHECKPOINT_TRIGGER_LABELS[triggerKind] ?? '写作推进';
  const addedNodes = sortHighlightNodes(Array.from(addedMap.values()), tip.focus_node_id);
  const updatedNodes = sortHighlightNodes(Array.from(updatedMap.values()), tip.focus_node_id);

  return {
    addedNodes,
    updatedNodes,
    addedNodeCount: Math.max(addedNodes.length, totalAdded),
    updatedNodeCount: Math.max(updatedNodes.length, totalUpdated),
    removedNodeCount: totalRemoved,
    reparentedNodeCount: totalReparented,
    addedPinnedRefs,
    textDiffKind: latestTextKind,
    textSnippet: latestTextSnippet,
    triggerLabel,
  };
}

export function resolveActiveChain(
  checkpoints: CheckpointRecord[],
  activeCkptId: string | null,
  byId?: ReadonlyMap<string, CheckpointRecord>,
): CheckpointRecord[] {
  if (!checkpoints.length) return [];
  const lookup = byId ?? new Map(checkpoints.map((c) => [c.ckpt_id, c]));
  const activeRows = checkpoints.filter((c) => c.status === 'active');
  const head =
    (activeCkptId ? lookup.get(activeCkptId) : undefined) ??
    activeRows[activeRows.length - 1];
  if (!head) return [];
  const chain: CheckpointRecord[] = [];
  const seen = new Set<string>();
  let cursor: CheckpointRecord | undefined = head;
  while (cursor && !seen.has(cursor.ckpt_id)) {
    seen.add(cursor.ckpt_id);
    chain.push(cursor);
    cursor = cursor.parent_ckpt_id ? lookup.get(cursor.parent_ckpt_id) : undefined;
  }
  chain.reverse();
  return chain;
}

function buildBranchHeadline(
  latestNote: string | null,
  branchDelta: CheckpointStepDelta,
  steps: ArchivedStepView[],
): string {
  const primaryCard = branchDelta.addedNodes[0] ?? branchDelta.updatedNodes[0];
  if (primaryCard) {
    return truncateText(primaryCard.label, 34);
  }
  // 若末步因中途回删抵消了首步新卡，回看各步首个新增实心卡片
  for (const step of steps) {
    const stepCard = step.delta.addedNodes[0] ?? step.delta.updatedNodes[0];
    if (stepCard) {
      return truncateText(stepCard.label, 34);
    }
  }
  if (branchDelta.addedPinnedRefs.length > 0) {
    const refTitle = branchDelta.addedPinnedRefs[0]?.title?.trim();
    if (refTitle) return truncateText(`引入：${refTitle}`, 34);
  }
  if (branchDelta.textDiffKind !== 'unchanged' && branchDelta.textSnippet) {
    const prefix = branchDelta.textDiffKind === 'deleted' ? '删减：' : '';
    return truncateText(`${prefix}${branchDelta.textSnippet}`, 34);
  }
  for (const step of steps) {
    if (step.delta.textDiffKind !== 'unchanged' && step.delta.textSnippet) {
      return truncateText(step.delta.textSnippet, 34);
    }
  }
  if (latestNote) {
    return truncateText(latestNote, 36);
  }
  if (branchDelta.removedNodeCount > 0) {
    return `收拢了 ${branchDelta.removedNodeCount} 张卡片`;
  }
  return `${branchDelta.triggerLabel}快照`;
}

export function buildArchivedBranchesModel(
  checkpoints: CheckpointRecord[],
  activeChain: CheckpointRecord[],
  byId?: ReadonlyMap<string, CheckpointRecord>,
): ArchivedBranchesModel {
  const forkCountByActiveCkptId = new Map<string, number>();
  const activeChainIds = new Set(activeChain.map((c) => c.ckpt_id));
  // 兼容旧库中可能残留的孤儿 active 根链：所有不在当前活跃主链上的检查点均纳入可切换/对比的归档视图
  const archivedList = checkpoints.filter(
    (c) => c.status === 'archived' || !activeChainIds.has(c.ckpt_id),
  );
  if (!archivedList.length) {
    return { groups: [], forkCountByActiveCkptId };
  }

  const lookup = byId ?? new Map(checkpoints.map((c) => [c.ckpt_id, c]));
  const orderIndexById = new Map(checkpoints.map((c, idx) => [c.ckpt_id, idx]));
  const activeStepById = new Map(activeChain.map((c, idx) => [c.ckpt_id, idx + 1]));
  const archivedIdSet = new Set(archivedList.map((c) => c.ckpt_id));

  const archivedChildren = new Map<string, CheckpointRecord[]>();
  for (const item of archivedList) {
    if (item.parent_ckpt_id && archivedIdSet.has(item.parent_ckpt_id)) {
      const list = archivedChildren.get(item.parent_ckpt_id);
      if (list) list.push(item);
      else archivedChildren.set(item.parent_ckpt_id, [item]);
    }
  }

  const resolveActiveForkAncestor = (startParentId: string | null): string | null => {
    let cursorId = startParentId;
    const seen = new Set<string>();
    while (cursorId && !seen.has(cursorId)) {
      if (activeStepById.has(cursorId)) return cursorId;
      seen.add(cursorId);
      cursorId = lookup.get(cursorId)?.parent_ckpt_id ?? null;
    }
    return null;
  };

  const entryRoots = archivedList.filter(
    (item) => !item.parent_ckpt_id || !archivedIdSet.has(item.parent_ckpt_id),
  );

  interface RawChain {
    items: CheckpointRecord[];
    forkParentCkptId: string | null;
    activeForkCkptId: string | null;
    isSubFork: boolean;
    tipOrderIndex: number;
  }

  const rawChains: RawChain[] = [];
  const visited = new Set<string>();

  const extractChainsFromNode = (
    startNode: CheckpointRecord,
    activeForkCkptId: string | null,
    isSubFork: boolean,
  ) => {
    if (visited.has(startNode.ckpt_id)) return;
    const chainItems: CheckpointRecord[] = [];
    const deferredSubRoots: CheckpointRecord[] = [];

    let curr: CheckpointRecord | undefined = startNode;
    while (curr && !visited.has(curr.ckpt_id)) {
      visited.add(curr.ckpt_id);
      chainItems.push(curr);
      const kids: CheckpointRecord[] = (archivedChildren.get(curr.ckpt_id) ?? []).filter(
        (k) => !visited.has(k.ckpt_id),
      );
      if (kids.length === 0) {
        curr = undefined;
      } else if (kids.length === 1) {
        curr = kids[0];
      } else {
        // 多子分叉：最新一条延续当前分支主链，其余早期子分叉拆为独立子分支以便清晰对比
        for (let i = 0; i < kids.length - 1; i += 1) {
          const earlyKid = kids[i];
          if (earlyKid) deferredSubRoots.push(earlyKid);
        }
        curr = kids[kids.length - 1];
      }
    }

    const tip = chainItems[chainItems.length - 1];
    if (tip) {
      rawChains.push({
        items: chainItems,
        forkParentCkptId: startNode.parent_ckpt_id,
        activeForkCkptId,
        isSubFork,
        tipOrderIndex: orderIndexById.get(tip.ckpt_id) ?? 0,
      });
    }

    for (const subRoot of deferredSubRoots) {
      extractChainsFromNode(subRoot, activeForkCkptId, true);
    }
  };

  for (const root of entryRoots) {
    const activeForkCkptId = resolveActiveForkAncestor(root.parent_ckpt_id);
    extractChainsFromNode(root, activeForkCkptId, false);
  }
  // 兜底：防止历史异常孤儿环遗漏
  for (const item of archivedList) {
    if (!visited.has(item.ckpt_id)) {
      const activeForkCkptId = resolveActiveForkAncestor(item.parent_ckpt_id);
      extractChainsFromNode(item, activeForkCkptId, false);
    }
  }

  // 按最新归档末端倒序排列，最近回退放弃的分支排在最前
  rawChains.sort((a, b) => b.tipOrderIndex - a.tipOrderIndex);

  const headStep = activeChain.length;
  const groups: ArchivedBranchGroup[] = [];
  for (const chain of rawChains) {
    const first = chain.items[0];
    const tip = chain.items[chain.items.length - 1];
    if (!first || !tip) continue;
    const forkParent = chain.forkParentCkptId
      ? lookup.get(chain.forkParentCkptId) ?? null
      : null;

    const activeForkStep = chain.activeForkCkptId
      ? activeStepById.get(chain.activeForkCkptId) ?? null
      : null;
    const isAfterHead =
      activeForkStep !== null && headStep > 0 && activeForkStep === headStep;

    if (chain.activeForkCkptId) {
      forkCountByActiveCkptId.set(
        chain.activeForkCkptId,
        (forkCountByActiveCkptId.get(chain.activeForkCkptId) ?? 0) + 1,
      );
    }

    let forkRelationLabel: string;
    if (activeForkStep === null) {
      forkRelationLabel = '起点分叉';
    } else if (isAfterHead && !chain.isSubFork) {
      forkRelationLabel = `#${activeForkStep} 后续归档`;
    } else if (chain.isSubFork) {
      forkRelationLabel = `自 #${activeForkStep} 子分叉`;
    } else {
      forkRelationLabel = `自 #${activeForkStep} 分叉`;
    }

    const steps: ArchivedStepView[] = chain.items.map((ckpt, idx) => {
      const stepParent = idx === 0 ? forkParent : (chain.items[idx - 1] ?? null);
      return {
        ckpt,
        stepNumber: idx + 1,
        delta: summarizeCheckpointDelta(ckpt, stepParent),
      };
    });

    const branchDelta = summarizeBranchDeltaAcrossSteps(steps, tip, forkParent);
    const latestNote =
      [...chain.items].reverse().find((i) => i.archive_note?.trim())?.archive_note?.trim() ??
      null;
    const headline = buildBranchHeadline(latestNote, branchDelta, steps);

    const startClock = formatCheckpointTime(first.created_at);
    const endClock = formatCheckpointTime(tip.created_at);
    const createdAtRangeLabel =
      startClock && endClock && startClock !== endClock
        ? `${startClock}–${endClock}`
        : endClock || startClock;

    groups.push({
      branchKey: `archived-${first.ckpt_id}-${tip.ckpt_id}`,
      branchName: tip.branch_name,
      forkParentCkptId: chain.forkParentCkptId,
      activeForkCkptId: chain.activeForkCkptId,
      activeForkStep,
      isAfterHead,
      isSubFork: chain.isSubFork,
      forkRelationLabel,
      headline,
      items: chain.items,
      steps,
      branchDelta,
      latestNote,
      createdAtRangeLabel,
    });
  }

  return { groups, forkCountByActiveCkptId };
}

export interface BranchGraphRow {
  ckpt: CheckpointRecord;
  rowIndex: number;
  lane: number;
  isActiveChain: boolean;
  isHead: boolean;
  activeStepNumber: number | null;
  activeForkCkptId: string | null;
  isForkPoint: boolean;
  delta: CheckpointStepDelta;
  headline: string;
  branchTag: string | null;
}

export interface BranchGraphEdge {
  key: string;
  fromRow: number;
  toRow: number;
  fromLane: number;
  toLane: number;
  routeLane: number;
  isActiveEdge: boolean;
}

export interface BranchGraphTopology {
  rows: BranchGraphRow[];
  edges: BranchGraphEdge[];
  laneCount: number;
  branchCount: number;
}

/**
 * 构建多泳道 Checkpoint 分支拓扑图（供 CheckpointBranchGraph 渲染）：
 * - 泳道 0 固定为主活动链（activeChain），已归档分支按不重叠行区间贪心分配泳道 1..N；
 * - 行序保证子检查点始终位于父检查点上方，使所有连线自上而下自然汇入分叉锚点。
 */
export function buildBranchGraphTopology(
  checkpoints: CheckpointRecord[],
  activeChain: CheckpointRecord[],
  archivedGroups: ArchivedBranchGroup[],
  byId?: ReadonlyMap<string, CheckpointRecord>,
): BranchGraphTopology {
  if (checkpoints.length === 0) {
    return { rows: [], edges: [], laneCount: 1, branchCount: 0 };
  }

  const lookup = byId ?? new Map(checkpoints.map((c) => [c.ckpt_id, c]));
  const activeStepById = new Map(activeChain.map((c, idx) => [c.ckpt_id, idx + 1]));
  const headId = activeChain[activeChain.length - 1]?.ckpt_id ?? null;

  const groupMetaByCkptId = new Map<
    string,
    { groupIdx: number; group: ArchivedBranchGroup; isTip: boolean }
  >();
  archivedGroups.forEach((group, groupIdx) => {
    group.items.forEach((item, idx) => {
      groupMetaByCkptId.set(item.ckpt_id, {
        groupIdx,
        group,
        isTip: idx === group.items.length - 1,
      });
    });
  });

  // 统计每个节点的子节点数量以识别分叉锚点
  const childCountById = new Map<string, number>();
  for (const ckpt of checkpoints) {
    if (ckpt.parent_ckpt_id && lookup.has(ckpt.parent_ckpt_id)) {
      childCountById.set(
        ckpt.parent_ckpt_id,
        (childCountById.get(ckpt.parent_ckpt_id) ?? 0) + 1,
      );
    }
  }

  // 收集参与展示的去重检查点（主活动链 + 所有归档组）
  const includedIds = new Set<string>();
  for (const c of activeChain) includedIds.add(c.ckpt_id);
  for (const g of archivedGroups) {
    for (const c of g.items) includedIds.add(c.ckpt_id);
  }
  const orderIndex = new Map(checkpoints.map((c, idx) => [c.ckpt_id, idx]));

  // 按时间倒序（新在前、旧在后），并用 Kahn 拓扑修正保证子永远在父上方
  const candidates = checkpoints.filter((c) => includedIds.has(c.ckpt_id));
  const inDegree = new Map<string, number>();
  const parentOf = new Map<string, string | null>();
  for (const c of candidates) {
    inDegree.set(c.ckpt_id, 0);
    const pid = c.parent_ckpt_id && includedIds.has(c.parent_ckpt_id) ? c.parent_ckpt_id : null;
    parentOf.set(c.ckpt_id, pid);
  }
  for (const pid of parentOf.values()) {
    if (pid !== null) {
      inDegree.set(pid, (inDegree.get(pid) ?? 0) + 1);
    }
  }

  const ready: CheckpointRecord[] = candidates.filter((c) => (inDegree.get(c.ckpt_id) ?? 0) === 0);
  const sortReady = () => {
    ready.sort((a, b) => {
      // 活跃头节点最顶置，其余按原始顺序倒序（最新在前）
      if (a.ckpt_id === headId && b.ckpt_id !== headId) return -1;
      if (b.ckpt_id === headId && a.ckpt_id !== headId) return 1;
      return (orderIndex.get(b.ckpt_id) ?? 0) - (orderIndex.get(a.ckpt_id) ?? 0);
    });
  };
  sortReady();

  const ordered: CheckpointRecord[] = [];
  const emitted = new Set<string>();
  while (ready.length > 0) {
    const next = ready.shift();
    if (!next || emitted.has(next.ckpt_id)) continue;
    emitted.add(next.ckpt_id);
    ordered.push(next);
    const pid = parentOf.get(next.ckpt_id) ?? null;
    if (pid && !emitted.has(pid)) {
      const rem = (inDegree.get(pid) ?? 1) - 1;
      inDegree.set(pid, rem);
      if (rem === 0) {
        const pRec = lookup.get(pid);
        if (pRec) {
          ready.push(pRec);
          sortReady();
        }
      }
    }
  }
  // 兜底防环
  for (const c of [...candidates].reverse()) {
    if (!emitted.has(c.ckpt_id)) ordered.push(c);
  }

  const rowById = new Map(ordered.map((c, idx) => [c.ckpt_id, idx]));

  // 为每条归档分支计算行覆盖区间 [minRow, maxRow]（延伸到父节点行）并贪心分配泳道 >= 1
  const groupLane = new Map<number, number>();
  const laneIntervals: Array<Array<[number, number]>> = [[]]; // lane 0 专供主链
  const groupBounds = archivedGroups.map((g, idx) => {
    let minR = ordered.length;
    let maxR = 0;
    for (const item of g.items) {
      const r = rowById.get(item.ckpt_id);
      if (r !== undefined) {
        if (r < minR) minR = r;
        if (r > maxR) maxR = r;
      }
    }
    if (g.forkParentCkptId) {
      const pr = rowById.get(g.forkParentCkptId);
      if (pr !== undefined && pr > maxR) maxR = pr;
    }
    return { idx, minR, maxR };
  });

  for (const b of groupBounds) {
    let assigned = -1;
    for (let lane = 1; lane < laneIntervals.length; lane += 1) {
      const occupied = laneIntervals[lane] ?? [];
      const overlaps = occupied.some(([s, e]) => !(b.maxR < s || b.minR > e));
      if (!overlaps) {
        assigned = lane;
        occupied.push([b.minR, b.maxR]);
        break;
      }
    }
    if (assigned < 0) {
      assigned = laneIntervals.length;
      laneIntervals.push([[b.minR, b.maxR]]);
    }
    groupLane.set(b.idx, assigned);
  }

  const rows: BranchGraphRow[] = ordered.map((ckpt, rowIndex) => {
    const activeStep = activeStepById.get(ckpt.ckpt_id) ?? null;
    const isActiveChain = activeStep !== null;
    const isHead = ckpt.ckpt_id === headId;
    const gMeta = groupMetaByCkptId.get(ckpt.ckpt_id);
    const lane = isActiveChain ? 0 : (gMeta ? (groupLane.get(gMeta.groupIdx) ?? 1) : 1);
    const parent = ckpt.parent_ckpt_id ? (lookup.get(ckpt.parent_ckpt_id) ?? null) : null;
    const delta = summarizeCheckpointDelta(ckpt, parent);
    const isForkPoint = (childCountById.get(ckpt.ckpt_id) ?? 0) > 1;
    const headline = buildBranchHeadline(
      ckpt.archive_note?.trim() || null,
      delta,
      [{ ckpt, stepNumber: activeStep ?? 1, delta }],
    );

    let branchTag: string | null = null;
    if (isHead) {
      branchTag = '当前主线';
    } else if (gMeta?.isTip) {
      branchTag = gMeta.group.forkRelationLabel;
    } else if (activeStep === 1) {
      branchTag = '#1 起点';
    }

    return {
      ckpt,
      rowIndex,
      lane,
      isActiveChain,
      isHead,
      activeStepNumber: activeStep,
      activeForkCkptId: isActiveChain ? ckpt.ckpt_id : (gMeta?.group.activeForkCkptId ?? null),
      isForkPoint,
      delta,
      headline,
      branchTag,
    };
  });

  const rowMap = new Map(rows.map((r) => [r.ckpt.ckpt_id, r]));
  const edges: BranchGraphEdge[] = [];
  for (const r of rows) {
    const pid = r.ckpt.parent_ckpt_id;
    if (!pid) continue;
    const pRow = rowMap.get(pid);
    if (!pRow) continue;
    const routeLane = r.lane !== 0 ? r.lane : pRow.lane;
    edges.push({
      key: `${r.ckpt.ckpt_id}->${pRow.ckpt.ckpt_id}`,
      fromRow: r.rowIndex,
      toRow: pRow.rowIndex,
      fromLane: r.lane,
      toLane: pRow.lane,
      routeLane,
      isActiveEdge: r.isActiveChain && pRow.isActiveChain,
    });
  }

  return {
    rows,
    edges,
    laneCount: Math.max(1, laneIntervals.length),
    branchCount: archivedGroups.length + (activeChain.length > 0 ? 1 : 0),
  };
}

export interface CheckpointGraphDiffSummaryCounts {
  totalDiffs: number;
  added: number;
  removed: number;
  modified: number;
  reparented: number;
  unchanged: number;
}

export interface CheckpointGraphDiffResult {
  mergedGraph: ThinkingGraphState;
  diffByNodeId: ReadonlyMap<string, BranchNodeDiffInfo>;
  orderedDiffNodeIds: string[];
  counts: CheckpointGraphDiffSummaryCounts;
}

const DIFF_STATUS_SORT_RANK: Record<Exclude<BranchDiffStatus, 'unchanged'>, number> = {
  added: 1,
  modified: 2,
  reparented: 3,
  removed: 4,
};

/**
 * 计算任意两条分支/检查点图谱 (Base A ↔ Target B) 的只读结构并集 Diff：
 * - `added`：仅存在于目标分支 B 的新卡，按其在 B 中的父节点并入同一棵布局树，与主线同父分支并排对照；
 * - `removed`：仅存在于基线 A（如当前主线）而在 B 中缺失的卡片，原位保留并标为基线独有；
 * - `modified`：A 与 B 均存在但文案、公式、类型、阶段或批注发生演进的卡片（展示 B 新值并附带 A 原值摘要）；
 * - `reparented`：文案内容一致但挂载父节点发生迁移的卡片；
 * - `unchanged`：A 与 B 完全一致的公共骨架卡。
 */
export function computeCheckpointGraphDiff(
  baseGraph: ThinkingGraphState,
  targetGraph: ThinkingGraphState,
): CheckpointGraphDiffResult {
  const baseById = new Map<string, ThinkingNode>();
  for (const n of baseGraph.nodes) {
    baseById.set(n.id, n);
  }
  const targetById = new Map<string, ThinkingNode>();
  for (const n of targetGraph.nodes) {
    targetById.set(n.id, n);
  }

  const allAllowedIds = new Set<string>([...baseById.keys(), ...targetById.keys()]);
  const mergedNodes: ThinkingNode[] = [];
  const emittedIds = new Set<string>();
  const diffByNodeId = new Map<string, BranchNodeDiffInfo>();

  const counts: CheckpointGraphDiffSummaryCounts = {
    totalDiffs: 0,
    added: 0,
    removed: 0,
    modified: 0,
    reparented: 0,
    unchanged: 0,
  };

  const sanitizeParent = (pid: string | null | undefined, selfId: string): string | null => {
    if (!pid || pid === selfId) return null;
    return allAllowedIds.has(pid) ? pid : null;
  };

  // 先保持基线节点顺序以最小化进入对比视图时的画布视觉跳动，再追加目标分支新增节点
  for (const baseNode of baseGraph.nodes) {
    const targetNode = targetById.get(baseNode.id);
    emittedIds.add(baseNode.id);
    if (!targetNode) {
      const cleanParent = sanitizeParent(baseNode.parent_id, baseNode.id);
      mergedNodes.push({
        ...baseNode,
        parent_id: cleanParent,
        collapsed: false,
      });
      diffByNodeId.set(baseNode.id, {
        nodeId: baseNode.id,
        status: 'removed',
        changedFields: [],
      });
      counts.removed += 1;
      counts.totalDiffs += 1;
      continue;
    }

    const changedFields: BranchDiffField[] = [];
    if (baseNode.label !== targetNode.label) changedFields.push('label');
    if ((baseNode.latex ?? '') !== (targetNode.latex ?? '')) changedFields.push('formula');
    if (baseNode.kind !== targetNode.kind) changedFields.push('kind');
    if ((baseNode.stage ?? 'committed') !== (targetNode.stage ?? 'committed')) {
      changedFields.push('stage');
    }
    if ((baseNode.note ?? '') !== (targetNode.note ?? '')) changedFields.push('note');
    const basePid = baseNode.parent_id ?? null;
    const targetPid = targetNode.parent_id ?? null;
    if (basePid !== targetPid) {
      changedFields.push('parent');
    }

    let status: BranchDiffStatus = 'unchanged';
    const hasContentChange = changedFields.some((f) => f !== 'parent');
    if (hasContentChange) {
      status = 'modified';
      counts.modified += 1;
      counts.totalDiffs += 1;
    } else if (basePid !== targetPid) {
      status = 'reparented';
      counts.reparented += 1;
      counts.totalDiffs += 1;
    } else {
      counts.unchanged += 1;
    }

    const cleanTargetParent = sanitizeParent(targetNode.parent_id, targetNode.id);
    mergedNodes.push({
      ...targetNode,
      parent_id: cleanTargetParent,
      collapsed: false,
    });
    diffByNodeId.set(targetNode.id, {
      nodeId: targetNode.id,
      status,
      changedFields,
      baseLabel: baseNode.label !== targetNode.label ? baseNode.label : undefined,
      baseLatex:
        (baseNode.latex ?? '') !== (targetNode.latex ?? '')
          ? (baseNode.latex ?? '')
          : undefined,
      baseParentId: basePid !== targetPid ? basePid : undefined,
    });
  }

  for (const targetNode of targetGraph.nodes) {
    if (emittedIds.has(targetNode.id)) continue;
    emittedIds.add(targetNode.id);
    const cleanParent = sanitizeParent(targetNode.parent_id, targetNode.id);
    mergedNodes.push({
      ...targetNode,
      parent_id: cleanParent,
      collapsed: false,
    });
    diffByNodeId.set(targetNode.id, {
      nodeId: targetNode.id,
      status: 'added',
      changedFields: [],
    });
    counts.added += 1;
    counts.totalDiffs += 1;
  }

  // 构建合并边集：确保每个存在 parent_id 的节点拥有唯一树边，并保留双端跨分支 reference_link
  const mergedEdges: ThinkingEdge[] = [];
  const treeEdgeChildren = new Set<string>();
  const refEdgePairs = new Set<string>();

  const tryPushEdge = (edge: ThinkingEdge) => {
    if (!emittedIds.has(edge.from) || !emittedIds.has(edge.to) || edge.from === edge.to) {
      return;
    }
    const isRef = edge.edge_kind === 'reference_link';
    if (isRef) {
      const pairKey = `${edge.from}->${edge.to}:${edge.relation ?? ''}`;
      if (refEdgePairs.has(pairKey)) return;
      refEdgePairs.add(pairKey);
      mergedEdges.push(edge);
      return;
    }
    const childNode = mergedNodes.find((n) => n.id === edge.to);
    if (!childNode || childNode.parent_id !== edge.from) return;
    if (treeEdgeChildren.has(edge.to)) return;
    treeEdgeChildren.add(edge.to);
    mergedEdges.push(edge);
  };

  for (const edge of targetGraph.edges) {
    tryPushEdge(edge);
  }
  for (const edge of baseGraph.edges) {
    tryPushEdge(edge);
  }
  // 兜底补齐任何因重挂而缺省显式边记录的父子树边，保证布局树 100% 连通
  for (const node of mergedNodes) {
    if (node.parent_id && !treeEdgeChildren.has(node.id) && emittedIds.has(node.parent_id)) {
      treeEdgeChildren.add(node.id);
      mergedEdges.push({
        id: `diff_tree_${node.parent_id}_${node.id}`,
        from: node.parent_id,
        to: node.id,
        relation: '',
        edge_kind: 'tree',
      });
    }
  }

  const nodeById = new Map(mergedNodes.map((n) => [n.id, n]));
  const diffCandidates = mergedNodes.filter((n) => {
    const info = diffByNodeId.get(n.id);
    return Boolean(info && info.status !== 'unchanged');
  });
  diffCandidates.sort((a, b) => {
    const da = diffByNodeId.get(a.id)!;
    const db = diffByNodeId.get(b.id)!;
    const rankA = DIFF_STATUS_SORT_RANK[da.status as Exclude<BranchDiffStatus, 'unchanged'>] ?? 9;
    const rankB = DIFF_STATUS_SORT_RANK[db.status as Exclude<BranchDiffStatus, 'unchanged'>] ?? 9;
    if (rankA !== rankB) return rankA - rankB;
    const prioA = NODE_KIND_PRIORITY[nodeById.get(a.id)?.kind ?? 'fact'] ?? 99;
    const prioB = NODE_KIND_PRIORITY[nodeById.get(b.id)?.kind ?? 'fact'] ?? 99;
    return prioA - prioB;
  });

  return {
    mergedGraph: { nodes: mergedNodes, edges: mergedEdges },
    diffByNodeId,
    orderedDiffNodeIds: diffCandidates.map((n) => n.id),
    counts,
  };
}

export const TIMELINE_DOT_SIZE_PX = 24;
export const TIMELINE_CONNECTOR_WIDTH_PX = 14;
export const TIMELINE_STEP_PITCH_PX = TIMELINE_DOT_SIZE_PX + TIMELINE_CONNECTOR_WIDTH_PX;

export interface TimelineClickSuppressor {
  /** 拖动跨越阈值时激活点击抑制，并取消任何残留延时释放定时器。 */
  activate: () => void;
  /** 拖动正常结束时在短窗口后自动释放抑制，仅覆盖紧随 pointerup 的同位 click。 */
  scheduleRelease: (delayMs?: number) => void;
  /** 通过 Esc 取消、新指针按下或卸载时立即同步复位点击抑制。 */
  reset: () => void;
  /** 节点 onClick 触发时消费一次抑制标记：若处于抑制态则复位并返回 true。 */
  consumeIfSuppressed: () => boolean;
}

export interface TimelineClickSuppressionTimers {
  setTimeout: (callback: () => void, delayMs: number) => ReturnType<typeof setTimeout>;
  clearTimeout: (timerId: ReturnType<typeof setTimeout>) => void;
}

const DEFAULT_CLICK_SUPPRESS_RELEASE_MS = 48;

/**
 * 创建绑定到 suppressNextClickRef 的时间轴拖拽防误触控制器：
 * 统一管理拖拽激活、松手延时释放、Esc/新按压同步复位与单次 click 消费，避免标志位永久卡死。
 */
export function createTimelineClickSuppressor(
  suppressNextClickRef: { current: boolean },
  timers: TimelineClickSuppressionTimers = globalThis,
): TimelineClickSuppressor {
  let releaseTimer: ReturnType<typeof setTimeout> | null = null;

  const clearReleaseTimer = () => {
    if (releaseTimer !== null) {
      timers.clearTimeout(releaseTimer);
      releaseTimer = null;
    }
  };

  const reset = () => {
    clearReleaseTimer();
    suppressNextClickRef.current = false;
  };

  const activate = () => {
    clearReleaseTimer();
    suppressNextClickRef.current = true;
  };

  const scheduleRelease = (delayMs = DEFAULT_CLICK_SUPPRESS_RELEASE_MS) => {
    clearReleaseTimer();
    if (!suppressNextClickRef.current) return;
    releaseTimer = timers.setTimeout(() => {
      releaseTimer = null;
      suppressNextClickRef.current = false;
    }, delayMs);
  };

  const consumeIfSuppressed = () => {
    if (!suppressNextClickRef.current) return false;
    reset();
    return true;
  };

  return {
    activate,
    scheduleRelease,
    reset,
    consumeIfSuppressed,
  };
}

/** 计算检查点时间轴轨道的最小滚动偏移，确保目标圆点及外环完整落在可视区内。 */
export function computeTimelineScrollLeft(params: {
  scrollLeft: number;
  clientWidth: number;
  scrollWidth: number;
  targetIndex: number;
  dotSizePx?: number;
  stepPitchPx?: number;
  trackPadLeftPx?: number;
  safeMarginPx?: number;
}): number {
  const {
    scrollLeft,
    clientWidth,
    scrollWidth,
    targetIndex,
    dotSizePx = TIMELINE_DOT_SIZE_PX,
    stepPitchPx = TIMELINE_STEP_PITCH_PX,
    trackPadLeftPx = 8,
    safeMarginPx = 8,
  } = params;
  if (clientWidth <= 0 || scrollWidth <= clientWidth) {
    return 0;
  }
  const maxScroll = scrollWidth - clientWidth;
  const clampedScroll = Math.max(0, Math.min(maxScroll, scrollLeft));
  const safeIdx = Math.max(0, targetIndex);
  const dotLeft = trackPadLeftPx + safeIdx * stepPitchPx;
  const dotRight = dotLeft + dotSizePx;
  const desiredLeft = dotLeft - safeMarginPx;
  const desiredRight = dotRight + safeMarginPx;

  if (desiredLeft < clampedScroll) {
    return Math.max(0, desiredLeft);
  }
  if (desiredRight > clampedScroll + clientWidth) {
    return Math.min(maxScroll, desiredRight - clientWidth);
  }
  return clampedScroll;
}

/** 计算图谱结构与卡片文本签名，供归档前后比对图谱是否发生变化。 */
export function computeGraphSignature(graph: ThinkingGraphState): string {
  const nodeSigs = graph.nodes
    .map(
      (n) =>
        `${n.id}|${n.kind}|${n.stage ?? 'committed'}|${n.origin ?? 'body'}|${n.tag ?? ''}|${n.icon ?? ''}|${n.label}|${n.latex ?? ''}|${n.note ?? ''}`,
    )
    .sort()
    .join(';');
  const edgeSigs = graph.edges
    .map((e) => `${e.from}->${e.to}:${e.edge_kind ?? 'tree'}`)
    .sort()
    .join(';');
  return `${nodeSigs}#${edgeSigs}`;
}

/** 计算包含正文的归档去重签名，防止正文改写但图谱未变时命中旧签名跳过归档。 */
export function computeArchiveSnapshotSignature(
  body: string,
  graph: ThinkingGraphState,
): string {
  return `${computeGraphSignature(graph)}#BODY:${body.length}:${body}`;
}

/** 判断清空或整篇重写前是否需要补存归档检查点：图谱或正文任一相对活跃检查点分叉即需归档。 */
export function shouldArchiveBeforeReset(params: {
  body: string;
  graph: ThinkingGraphState;
  activeCheckpoint: CheckpointRecord | null | undefined;
  lastArchivedSignature?: string;
}): boolean {
  const { body, graph, activeCheckpoint, lastArchivedSignature } = params;
  if (graph.nodes.length === 0 && body.trim().length === 0) {
    return false;
  }
  const nextSig = computeArchiveSnapshotSignature(body, graph);
  if (lastArchivedSignature && nextSig === lastArchivedSignature) {
    return false;
  }
  if (!activeCheckpoint || activeCheckpoint.summary_only) {
    return true;
  }
  if (computeGraphSignature(activeCheckpoint.graph) !== computeGraphSignature(graph)) {
    return true;
  }
  return activeCheckpoint.diary_body_snapshot !== body;
}
