import { getCardDisplayMeta, type ThinkingGraphState, type ThinkingNode } from './types.ts';

export type CanvasFilterPreset =
  | 'all'
  | 'issue'
  | 'conclusion'
  | 'action'
  | 'formula'
  | 'candidate'
  | 'ghost';

export interface CanvasFilterPresetOption {
  id: CanvasFilterPreset;
  label: string;
}

export const CANVAS_FILTER_PRESETS: readonly CanvasFilterPresetOption[] = [
  { id: 'all', label: '全部' },
  { id: 'issue', label: '🎯 议题' },
  { id: 'conclusion', label: '💡 结论' },
  { id: 'action', label: '✅ 行动' },
  { id: 'formula', label: '∑ 公式' },
  { id: 'candidate', label: '🌱 候选' },
  { id: 'ghost', label: '❓ 盲点' },
];

export function matchesCanvasFilterPreset(
  node: ThinkingNode,
  preset: CanvasFilterPreset,
): boolean {
  switch (preset) {
    case 'all':
      return true;
    case 'issue':
      return node.kind === 'issue';
    case 'conclusion':
      return node.kind === 'conclusion';
    case 'action':
      return node.kind === 'action';
    case 'formula':
      return node.kind === 'formula' || Boolean(node.latex && node.latex.trim());
    case 'candidate':
      return node.stage === 'candidate';
    case 'ghost':
      return node.kind === 'ghost_question';
    default:
      return true;
  }
}

export function filterAndSearchGraphNodes(
  graph: ThinkingGraphState,
  query: string,
  preset: CanvasFilterPreset,
): ThinkingNode[] {
  const q = query.trim().toLocaleLowerCase();
  const hasFilter = Boolean(q) || preset !== 'all';
  if (!hasFilter) return [];

  const matches: ThinkingNode[] = [];
  for (const node of graph.nodes) {
    if (!matchesCanvasFilterPreset(node, preset)) continue;
    if (!q) {
      matches.push(node);
      continue;
    }
    const display = getCardDisplayMeta(node);
    const haystack = [
      node.label,
      node.tag ?? '',
      display.badge,
      node.note ?? '',
      node.latex ?? '',
      node.evidence?.quote ?? '',
      node.ai_review ?? '',
    ]
      .join('\n')
      .toLocaleLowerCase();
    if (haystack.includes(q)) {
      matches.push(node);
    }
  }
  return matches;
}

export interface LineageSpotlightResult {
  nodeIds: ReadonlySet<string>;
  edgeIds: ReadonlySet<string>;
}

/**
 * 计算选中节点的完整上下游因果闭包：
 * 1) 根议题 -> 当前节点的全部祖先链；
 * 2) 当前节点向下的全部实线子孙树；
 * 3) 与当前节点直接双向相连的跨分支 reference_link 节点及连线。
 */
export function computeLineageSpotlight(
  graph: ThinkingGraphState,
  focalNodeId: string | null | undefined,
): LineageSpotlightResult | null {
  if (!focalNodeId) return null;
  const byId = new Map<string, ThinkingNode>();
  const childrenByParent = new Map<string, string[]>();
  for (const node of graph.nodes) {
    byId.set(node.id, node);
    if (node.parent_id) {
      const list = childrenByParent.get(node.parent_id);
      if (list) list.push(node.id);
      else childrenByParent.set(node.parent_id, [node.id]);
    }
  }
  const focal = byId.get(focalNodeId);
  if (!focal) return null;

  const lineageNodes = new Set<string>([focal.id]);

  // 1) 向上追溯至根
  let cursor: string | null = focal.parent_id;
  const seenUp = new Set<string>([focal.id]);
  while (cursor && !seenUp.has(cursor)) {
    seenUp.add(cursor);
    const parent = byId.get(cursor);
    if (!parent) break;
    lineageNodes.add(parent.id);
    cursor = parent.parent_id;
  }

  // 2) 向下 BFS 收集子树
  const queue: string[] = [focal.id];
  while (queue.length > 0) {
    const cur = queue.shift()!;
    const kids = childrenByParent.get(cur);
    if (!kids) continue;
    for (const kid of kids) {
      if (!lineageNodes.has(kid) && byId.has(kid)) {
        lineageNodes.add(kid);
        queue.push(kid);
      }
    }
  }

  // 3) 收集树结构边 + 与焦点卡直接双向关联的 reference_link
  const lineageEdges = new Set<string>();
  const refPeerIds: string[] = [];
  for (const edge of graph.edges) {
    if (edge.edge_kind === 'reference_link') {
      if (edge.from === focal.id && byId.has(edge.to)) {
        refPeerIds.push(edge.to);
        lineageEdges.add(edge.id);
      } else if (edge.to === focal.id && byId.has(edge.from)) {
        refPeerIds.push(edge.from);
        lineageEdges.add(edge.id);
      }
    } else if (lineageNodes.has(edge.from) && lineageNodes.has(edge.to)) {
      const dst = byId.get(edge.to);
      if (dst?.parent_id === edge.from) {
        lineageEdges.add(edge.id);
      }
    }
  }
  for (const peerId of refPeerIds) {
    lineageNodes.add(peerId);
  }

  return { nodeIds: lineageNodes, edgeIds: lineageEdges };
}

/** 收集目标节点所有处于折叠状态的祖先 ID，便于搜索或深链跳转时自动剥开折叠层。 */
export function collectCollapsedAncestorsToUnfold(
  graph: ThinkingGraphState,
  targetNodeId: string,
  collapsedIds: ReadonlySet<string>,
): string[] {
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const target = byId.get(targetNodeId);
  if (!target) return [];
  const toUnfold: string[] = [];
  let cursor = target.parent_id;
  const visited = new Set<string>([target.id]);
  while (cursor && !visited.has(cursor)) {
    visited.add(cursor);
    if (collapsedIds.has(cursor)) {
      toUnfold.push(cursor);
    }
    cursor = byId.get(cursor)?.parent_id ?? null;
  }
  return toUnfold;
}

function buildDepthAndChildrenMaps(graph: ThinkingGraphState): {
  depthById: Map<string, number>;
  parentsWithChildren: Set<string>;
} {
  const byId = new Map<string, ThinkingNode>();
  const parentsWithChildren = new Set<string>();
  for (const node of graph.nodes) {
    byId.set(node.id, node);
  }
  for (const node of graph.nodes) {
    if (node.parent_id && byId.has(node.parent_id)) {
      parentsWithChildren.add(node.parent_id);
    }
  }

  const depthById = new Map<string, number>();
  const resolveDepth = (id: string, stack: Set<string>): number => {
    const cached = depthById.get(id);
    if (cached !== undefined) return cached;
    const node = byId.get(id);
    if (!node || !node.parent_id || !byId.has(node.parent_id) || stack.has(node.parent_id)) {
      depthById.set(id, 0);
      return 0;
    }
    stack.add(id);
    const d = resolveDepth(node.parent_id, stack) + 1;
    stack.delete(id);
    depthById.set(id, d);
    return d;
  };
  for (const node of graph.nodes) {
    resolveDepth(node.id, new Set());
  }
  return { depthById, parentsWithChildren };
}

/**
 * 一键按最大可见层级生成折叠集合：
 * - maxVisibleDepth = 0：仅显示根议题（收至 1 层）；
 * - maxVisibleDepth = 1：显示根议题 + 第一级直接子卡（收至 2 层）。
 */
export function computeCollapsedIdsForMaxDepth(
  graph: ThinkingGraphState,
  maxVisibleDepth: number,
): Set<string> {
  const { depthById, parentsWithChildren } = buildDepthAndChildrenMaps(graph);
  const nextCollapsed = new Set<string>();
  for (const pid of parentsWithChildren) {
    const d = depthById.get(pid) ?? 0;
    if (d >= maxVisibleDepth) {
      nextCollapsed.add(pid);
    }
  }
  return nextCollapsed;
}

/**
 * 独奏展开指定节点所在分支：展开从根到 focalNode 及其整棵下游子树，
 * 同时将不在该分支路径上的其余有子节点兄弟分支全部收拢。
 */
export function computeSoloBranchCollapsedIds(
  graph: ThinkingGraphState,
  focalNodeId: string,
): Set<string> {
  const { parentsWithChildren } = buildDepthAndChildrenMaps(graph);
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  if (!byId.has(focalNodeId)) return new Set();

  const keepExpanded = new Set<string>();
  // 祖先路径全部展开
  let cursor: string | null = focalNodeId;
  const seen = new Set<string>();
  while (cursor && !seen.has(cursor)) {
    seen.add(cursor);
    keepExpanded.add(cursor);
    cursor = byId.get(cursor)?.parent_id ?? null;
  }

  // 下游子树全部展开
  const childrenByParent = new Map<string, string[]>();
  for (const node of graph.nodes) {
    if (node.parent_id) {
      const list = childrenByParent.get(node.parent_id);
      if (list) list.push(node.id);
      else childrenByParent.set(node.parent_id, [node.id]);
    }
  }
  const queue: string[] = [focalNodeId];
  while (queue.length > 0) {
    const cur = queue.shift()!;
    keepExpanded.add(cur);
    for (const kid of childrenByParent.get(cur) ?? []) {
      if (!keepExpanded.has(kid)) {
        keepExpanded.add(kid);
        queue.push(kid);
      }
    }
  }

  const nextCollapsed = new Set<string>();
  for (const pid of parentsWithChildren) {
    if (!keepExpanded.has(pid)) {
      nextCollapsed.add(pid);
    }
  }
  return nextCollapsed;
}
