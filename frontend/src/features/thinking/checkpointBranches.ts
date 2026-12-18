import type {
  CardKind,
  CheckpointRecord,
  CheckpointTriggerKind,
  PinnedReference,
  ThinkingNode,
} from './types';

export const CHECKPOINT_TRIGGER_LABELS: Record<CheckpointTriggerKind, string> = {
  text_milestone: '写作推进',
  node_diverge: '节点发散',
  ref_attach: '引入参考',
  manual: '手动打点',
};

const NODE_KIND_PRIORITY: Record<CardKind, number> = {
  option: 1,
  issue: 2,
  action: 3,
  pro: 4,
  con: 5,
  fact: 6,
  source: 7,
  ghost_question: 8,
};

export interface CheckpointStepDelta {
  addedNodes: ThinkingNode[];
  updatedNodes: ThinkingNode[];
  removedNodeCount: number;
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

export function summarizeCheckpointDelta(
  item: CheckpointRecord,
  parent: CheckpointRecord | null,
): CheckpointStepDelta {
  const parentNodes = parent?.graph.nodes ?? [];
  const parentNodeById = new Map(parentNodes.map((n) => [n.id, n]));
  const currNodeIds = new Set(item.graph.nodes.map((n) => n.id));

  const addedRaw: ThinkingNode[] = [];
  const updatedRaw: ThinkingNode[] = [];
  for (const node of item.graph.nodes) {
    const prev = parentNodeById.get(node.id);
    if (!prev) {
      addedRaw.push(node);
    } else if (prev.label !== node.label || prev.kind !== node.kind || prev.stage !== node.stage) {
      updatedRaw.push(node);
    }
  }

  let removedNodeCount = 0;
  for (const prevNode of parentNodes) {
    if (!currNodeIds.has(prevNode.id)) {
      removedNodeCount += 1;
    }
  }

  const parentRefIds = new Set((parent?.pinned_rag ?? []).map((r) => r.ref_id));
  const addedPinnedRefs = (item.pinned_rag ?? []).filter((r) => !parentRefIds.has(r.ref_id));

  const addedNodes = sortHighlightNodes(addedRaw, item.focus_node_id);
  const updatedNodes = sortHighlightNodes(updatedRaw, item.focus_node_id);

  const textDiff = parent
    ? computeBodyTextDiff(parent.diary_body_snapshot ?? '', item.diary_body_snapshot ?? '')
    : {
        kind: (item.diary_body_snapshot ?? '').trim() ? ('added' as const) : ('unchanged' as const),
        snippet: truncateText(item.diary_body_snapshot ?? '', 108),
      };

  const triggerKind: CheckpointTriggerKind = item.trigger_kind ?? 'text_milestone';
  const triggerLabel = CHECKPOINT_TRIGGER_LABELS[triggerKind] ?? '写作推进';

  return {
    addedNodes,
    updatedNodes,
    removedNodeCount,
    addedPinnedRefs,
    textDiffKind: textDiff.kind,
    textSnippet: textDiff.snippet,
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
  const archivedList = checkpoints.filter((c) => c.status === 'archived');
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

    const branchDelta = summarizeCheckpointDelta(tip, forkParent);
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
