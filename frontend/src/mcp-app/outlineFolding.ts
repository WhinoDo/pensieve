import type { ThinkingNode } from '../features/thinking/types';

export interface OutlineTreeRow {
  node: ThinkingNode;
  depth: number;
  childCount: number;
  descendantCount: number;
}

export interface OutlineFoldToggleResult {
  nextCollapsedNodeIds: Set<string>;
  nextFoldedCardIds: Set<string>;
  nowCompact: boolean;
}

export interface OutlineFoldAllState {
  targetCardIds: string[];
  targetBranchIds: string[];
  allCompact: boolean;
}

/**
 * 构建大纲视图的有序树行，同时计算直接子节点数与完整后代节点总数。
 * 当启用筛选或搜索时自动穿透已折叠分支，避免隐藏命中的卡点/搜索结果。
 */
export function buildOutlineTreeRows(params: {
  nodes: readonly ThinkingNode[];
  collapsedNodeIds: ReadonlySet<string>;
  ignoreBranchCollapse?: boolean;
}): OutlineTreeRow[] {
  const { nodes, collapsedNodeIds, ignoreBranchCollapse = false } = params;
  const byId = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const childrenMap = new Map<string | null, ThinkingNode[]>();

  for (const node of nodes) {
    const pid = node.parent_id && byId.has(node.parent_id) ? node.parent_id : null;
    const bucket = childrenMap.get(pid);
    if (bucket) bucket.push(node);
    else childrenMap.set(pid, [node]);
  }

  const descendantCountCache = new Map<string, number>();
  const countDescendants = (id: string, stack: Set<string>): { count: number; hitCycle: boolean } => {
    const cached = descendantCountCache.get(id);
    if (cached !== undefined) return { count: cached, hitCycle: false };
    if (stack.has(id)) return { count: 0, hitCycle: true };
    stack.add(id);
    let total = 0;
    let sawCycle = false;
    for (const child of childrenMap.get(id) ?? []) {
      if (stack.has(child.id)) {
        sawCycle = true;
        continue;
      }
      const sub = countDescendants(child.id, stack);
      total += 1 + sub.count;
      if (sub.hitCycle) sawCycle = true;
    }
    stack.delete(id);
    if (!sawCycle) {
      descendantCountCache.set(id, total);
    }
    return { count: total, hitCycle: sawCycle };
  };

  const ordered: OutlineTreeRow[] = [];
  const visited = new Set<string>();
  const hiddenByCollapse = new Set<string>();

  const markHiddenDescendants = (parentId: string) => {
    for (const child of childrenMap.get(parentId) ?? []) {
      if (hiddenByCollapse.has(child.id) || visited.has(child.id)) continue;
      hiddenByCollapse.add(child.id);
      markHiddenDescendants(child.id);
    }
  };

  const walk = (parentKey: string | null, depth: number) => {
    for (const child of childrenMap.get(parentKey) ?? []) {
      if (visited.has(child.id)) continue;
      visited.add(child.id);
      const directKids = childrenMap.get(child.id) ?? [];
      ordered.push({
        node: child,
        depth,
        childCount: directKids.length,
        descendantCount: countDescendants(child.id, new Set<string>()).count,
      });
      if (ignoreBranchCollapse || !collapsedNodeIds.has(child.id)) {
        walk(child.id, depth + 1);
      } else {
        markHiddenDescendants(child.id);
      }
    }
  };

  walk(null, 0);
  // 仅兜底孤立环路节点，绝不把被父节点折叠隐藏的子孙误当孤儿重新挂到列表末尾
  for (const orphan of nodes) {
    if (!visited.has(orphan.id) && !hiddenByCollapse.has(orphan.id)) {
      walk(orphan.parent_id ?? null, 0);
      if (!visited.has(orphan.id) && !hiddenByCollapse.has(orphan.id)) {
        visited.add(orphan.id);
        const directKids = childrenMap.get(orphan.id) ?? [];
        ordered.push({
          node: orphan,
          depth: 0,
          childCount: directKids.length,
          descendantCount: countDescendants(orphan.id, new Set<string>()).count,
        });
        if (ignoreBranchCollapse || !collapsedNodeIds.has(orphan.id)) {
          walk(orphan.id, 1);
        } else {
          markHiddenDescendants(orphan.id);
        }
      }
    }
  }
  return ordered;
}

/**
 * 切换单张大纲卡片的缩起/展开态：
 * - 叶子卡：仅切换自身正文折叠（foldedCardIds），缩为单行紧凑摘要；
 * - 父卡片：同时联动自身正文折叠与子分支折叠（collapsedNodeIds），点击一次即可把整段冗长分支收成一行。
 */
export function toggleOutlineCardFold(params: {
  nodeId: string;
  hasChildren: boolean;
  collapsedNodeIds: ReadonlySet<string>;
  foldedCardIds: ReadonlySet<string>;
}): OutlineFoldToggleResult {
  const { nodeId, hasChildren, collapsedNodeIds, foldedCardIds } = params;
  const nextCollapsed = new Set<string>(collapsedNodeIds);
  const nextFolded = new Set<string>(foldedCardIds);
  const currentlyCompact = foldedCardIds.has(nodeId) || (hasChildren && collapsedNodeIds.has(nodeId));

  if (currentlyCompact) {
    nextFolded.delete(nodeId);
    if (hasChildren) {
      nextCollapsed.delete(nodeId);
    }
    return {
      nextCollapsedNodeIds: nextCollapsed,
      nextFoldedCardIds: nextFolded,
      nowCompact: false,
    };
  }

  nextFolded.add(nodeId);
  if (hasChildren) {
    nextCollapsed.add(nodeId);
  }
  return {
    nextCollapsedNodeIds: nextCollapsed,
    nextFoldedCardIds: nextFolded,
    nowCompact: true,
  };
}

/**
 * 计算「全部收起 / 全部展开」的目标集合与当前状态：
 * - 若存在非根节点（depth >= 1），全部收起时保持根节点子分支可见、把所有非根卡片与子分支全部缩起，
 *   让用户在一屏内纵览所有主干分支；
 * - 若整板只有顶层孤立卡片，则缩起全部顶层卡片自身正文。
 */
export function computeFoldAllOutlineState(params: {
  nodes: readonly ThinkingNode[];
  collapsedNodeIds: ReadonlySet<string>;
  foldedCardIds: ReadonlySet<string>;
}): OutlineFoldAllState {
  const { nodes, collapsedNodeIds, foldedCardIds } = params;
  const fullRows = buildOutlineTreeRows({
    nodes,
    collapsedNodeIds,
    ignoreBranchCollapse: true,
  });
  const nonRootRows = fullRows.filter((row) => row.depth >= 1);
  const effectiveRows = nonRootRows.length > 0 ? nonRootRows : fullRows;

  const targetCardIds = effectiveRows.map((row) => row.node.id);
  const targetBranchIds = nonRootRows
    .filter((row) => row.childCount > 0)
    .map((row) => row.node.id);

  if (targetCardIds.length === 0) {
    return {
      targetCardIds: [],
      targetBranchIds: [],
      allCompact: false,
    };
  }

  const allCardsFolded = targetCardIds.every((id) => foldedCardIds.has(id));
  const allBranchesCollapsed = targetBranchIds.every((id) => collapsedNodeIds.has(id));
  const anyRootBranchCollapsed = fullRows.some(
    (row) => row.depth === 0 && row.childCount > 0 && collapsedNodeIds.has(row.node.id),
  );

  return {
    targetCardIds,
    targetBranchIds,
    allCompact: (allCardsFolded && allBranchesCollapsed) || anyRootBranchCollapsed,
  };
}

/**
 * 执行「全部收起 / 全部展开」一键切换。
 */
export function applyFoldAllOutlineToggle(params: {
  nodes: readonly ThinkingNode[];
  collapsedNodeIds: ReadonlySet<string>;
  foldedCardIds: ReadonlySet<string>;
}): OutlineFoldToggleResult {
  const state = computeFoldAllOutlineState(params);
  if (state.allCompact) {
    return {
      nextCollapsedNodeIds: new Set<string>(),
      nextFoldedCardIds: new Set<string>(),
      nowCompact: false,
    };
  }
  return {
    nextCollapsedNodeIds: new Set<string>(state.targetBranchIds),
    nextFoldedCardIds: new Set<string>(state.targetCardIds),
    nowCompact: true,
  };
}
