import { isPersonalEligibleNode } from './routingSampling.ts';
import { getCardDisplayMeta, type CardKind, type ThinkingGraphState, type ThinkingNode } from './types.ts';

export type CanvasFilterPreset =
  | 'all'
  | 'spine'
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
  { id: 'spine', label: '⚖️ 判断链' },
  { id: 'issue', label: '议题' },
  { id: 'conclusion', label: '结论' },
  { id: 'action', label: '行动' },
  { id: 'formula', label: '∑ 公式' },
  { id: 'candidate', label: '候选' },
  { id: 'ghost', label: '❓ 盲点' },
];

/** 是否属于思考判断链的一级主干语义类型（议题 → 备选分支 → 判断结论）。 */
export function isJudgmentSpineKind(kind: CardKind): boolean {
  return kind === 'issue' || kind === 'option' || kind === 'conclusion';
}

/** 是否属于外部资料/文献参考节点（未经本人转化前与个人思维链显式隔离）。 */
export function isExternalReferenceNode(node: ThinkingNode): boolean {
  return (
    node.kind === 'source' ||
    node.origin === 'reference' ||
    node.personal_eligible === false
  );
}

export function matchesCanvasFilterPreset(
  node: ThinkingNode,
  preset: CanvasFilterPreset,
): boolean {
  switch (preset) {
    case 'all':
      return true;
    case 'spine':
      return isJudgmentSpineKind(node.kind);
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

export interface JudgmentBranchProjection {
  /** 挂载了 >= 2 个已确认个人 option 子节点的个人 issue 及其备选分支数量 */
  weighableIssueOptionCounts: ReadonlyMap<string, number>;
  /** 已在当前会话完成拍板倾向选择的 issue 节点集合 */
  decidedIssueIds: ReadonlySet<string>;
  /** 已在正文中形成非推翻态 conclusion 子卡的分叉 issue 节点集合 */
  concludedIssueIds: ReadonlySet<string>;
  /** 已拍板主选路径上的核心节点（含拍板 issue、主选 option 及其下游判断链主干） */
  selectedPathNodeIds: ReadonlySet<string>;
  /** 已拍板主选路径上的树连线 ID */
  selectedPathEdgeIds: ReadonlySet<string>;
  /** 同一已拍板 issue 下未选中的兄弟 option 根节点（用于展示「未选分支」留痕标签） */
  unselectedOptionRootIds: ReadonlySet<string>;
  /** 未选中兄弟 option 及其下游完整子树节点（低饱和留痕保留，不删除） */
  unselectedBranchNodeIds: ReadonlySet<string>;
  /** 未选中分支上的树连线 ID */
  unselectedBranchEdgeIds: ReadonlySet<string>;
}

function isOptionInWeighedSet(
  optionId: string,
  weighedOptionNodeIds?: ReadonlySet<string>,
): boolean {
  if (!weighedOptionNodeIds || weighedOptionNodeIds.size === 0) return false;
  return weighedOptionNodeIds.has(optionId) || weighedOptionNodeIds.has(`opt_${optionId}`);
}

/**
 * 计算画布判断分叉与「主选点亮 / 落选留痕淡化」投影：
 * - 识别所有含 >= 2 个个人 option 的分叉议题；
 * - 当某议题已有主选倾向时，点亮主选路径并将落选兄弟分支标记为低饱和留痕对照态。
 */
export function computeJudgmentBranchProjection(
  graph: ThinkingGraphState,
  weighedOptionNodeIds?: ReadonlySet<string>,
): JudgmentBranchProjection {
  const byId = new Map<string, ThinkingNode>();
  const childrenByParent = new Map<string, ThinkingNode[]>();
  for (const node of graph.nodes) {
    byId.set(node.id, node);
    if (node.parent_id) {
      const list = childrenByParent.get(node.parent_id);
      if (list) list.push(node);
      else childrenByParent.set(node.parent_id, [node]);
    }
  }

  const weighableIssueOptionCounts = new Map<string, number>();
  const decidedIssueIds = new Set<string>();
  const concludedIssueIds = new Set<string>();
  const selectedPathNodeIds = new Set<string>();
  const unselectedOptionRootIds = new Set<string>();
  const unselectedBranchNodeIds = new Set<string>();

  for (const node of graph.nodes) {
    if (node.kind !== 'issue' || !isPersonalEligibleNode(node)) continue;
    const children = childrenByParent.get(node.id) ?? [];
    const personalOptions = children.filter(
      (child) => child.kind === 'option' && isPersonalEligibleNode(child),
    );
    if (personalOptions.length < 2) continue;

    weighableIssueOptionCounts.set(node.id, personalOptions.length);
    const hasCommittedConclusion = children.some(
      (child) => child.kind === 'conclusion' && isPersonalEligibleNode(child),
    );
    if (hasCommittedConclusion) {
      concludedIssueIds.add(node.id);
    }
    const chosenOptions = personalOptions.filter((opt) =>
      isOptionInWeighedSet(opt.id, weighedOptionNodeIds),
    );
    if (chosenOptions.length === 0) continue;

    decidedIssueIds.add(node.id);
    selectedPathNodeIds.add(node.id);

    for (const chosen of chosenOptions) {
      selectedPathNodeIds.add(chosen.id);
      // 向下遍历主选子树：凡遇到个人判断主干节点（conclusion / 子 issue / 已选子 option），连同其回溯至 chosen 的中间桥梁节点一并点亮
      const queue: string[] = [chosen.id];
      const visited = new Set<string>([chosen.id]);
      while (queue.length > 0) {
        const cur = queue.shift()!;
        for (const kid of childrenByParent.get(cur) ?? []) {
          if (visited.has(kid.id) || !isPersonalEligibleNode(kid)) continue;
          visited.add(kid.id);
          queue.push(kid.id);
          if (isJudgmentSpineKind(kid.kind)) {
            let bridge: string | null = kid.id;
            const seenUp = new Set<string>();
            while (bridge && !seenUp.has(bridge)) {
              seenUp.add(bridge);
              selectedPathNodeIds.add(bridge);
              if (bridge === chosen.id) break;
              bridge = byId.get(bridge)?.parent_id ?? null;
            }
          }
        }
      }
    }

    for (const opt of personalOptions) {
      if (isOptionInWeighedSet(opt.id, weighedOptionNodeIds)) continue;
      unselectedOptionRootIds.add(opt.id);
      const queue: string[] = [opt.id];
      const visited = new Set<string>([opt.id]);
      while (queue.length > 0) {
        const cur = queue.shift()!;
        unselectedBranchNodeIds.add(cur);
        for (const kid of childrenByParent.get(cur) ?? []) {
          if (visited.has(kid.id) || isOptionInWeighedSet(kid.id, weighedOptionNodeIds)) {
            continue;
          }
          visited.add(kid.id);
          queue.push(kid.id);
        }
      }
    }
  }

  // 主选节点优先于落选标记（防止嵌套子议题误伤）
  for (const id of selectedPathNodeIds) {
    unselectedBranchNodeIds.delete(id);
    unselectedOptionRootIds.delete(id);
  }

  const selectedPathEdgeIds = new Set<string>();
  const unselectedBranchEdgeIds = new Set<string>();
  for (const edge of graph.edges) {
    if (edge.edge_kind === 'reference_link') continue;
    const dst = byId.get(edge.to);
    if (!dst || dst.parent_id !== edge.from) continue;
    if (selectedPathNodeIds.has(edge.from) && selectedPathNodeIds.has(edge.to)) {
      selectedPathEdgeIds.add(edge.id);
    } else if (
      unselectedBranchNodeIds.has(edge.to) &&
      (unselectedBranchNodeIds.has(edge.from) || decidedIssueIds.has(edge.from))
    ) {
      unselectedBranchEdgeIds.add(edge.id);
    }
  }

  return {
    weighableIssueOptionCounts,
    decidedIssueIds,
    concludedIssueIds,
    selectedPathNodeIds,
    selectedPathEdgeIds,
    unselectedOptionRootIds,
    unselectedBranchNodeIds,
    unselectedBranchEdgeIds,
  };
}

export interface SpineFocusProjection {
  /** 判断主干及连通根节点的必保祖先路径（外加待思考盲点卡） */
  spineNodeIds: ReadonlySet<string>;
  /** 连通判断主干的树连线 */
  spineEdgeIds: ReadonlySet<string>;
  /** 在「判断主干」聚焦视图下应退居背景的辅助卡片（纯背景事实/论据/文献叶子） */
  supportMutedNodeIds: ReadonlySet<string>;
  /** 在「判断主干」聚焦视图下应退居背景的辅助连线 */
  supportMutedEdgeIds: ReadonlySet<string>;
}

/**
 * 计算「判断主干」聚焦投影（零坐标重排，仅通过视觉明度剥离支撑细节）：
 * - 核心保留：issue / option / conclusion 及 ghost_question，外加它们回溯到根节点的全部祖先（杜绝断链孤岛）；
 * - 其余无判断子孙的支撑卡片（fact / pro / con / action / source / formula）归入 supportMutedNodeIds。
 */
export function computeSpineFocusProjection(
  graph: ThinkingGraphState,
): SpineFocusProjection {
  const byId = new Map<string, ThinkingNode>();
  for (const node of graph.nodes) {
    byId.set(node.id, node);
  }

  const spineNodeIds = new Set<string>();
  for (const node of graph.nodes) {
    if (!isJudgmentSpineKind(node.kind) && node.kind !== 'ghost_question') {
      continue;
    }
    spineNodeIds.add(node.id);
    let cursor = node.parent_id;
    const seen = new Set<string>([node.id]);
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      const parent = byId.get(cursor);
      if (!parent) break;
      spineNodeIds.add(parent.id);
      cursor = parent.parent_id;
    }
  }

  // 若当前整张画布尚无任何议题/方案/结论节点（例如纯公式或纯事实草稿），不做全灰退隐
  if (spineNodeIds.size === 0) {
    for (const node of graph.nodes) {
      spineNodeIds.add(node.id);
    }
  }

  const supportMutedNodeIds = new Set<string>();
  for (const node of graph.nodes) {
    if (!spineNodeIds.has(node.id)) {
      supportMutedNodeIds.add(node.id);
    }
  }

  const spineEdgeIds = new Set<string>();
  const supportMutedEdgeIds = new Set<string>();
  for (const edge of graph.edges) {
    const dst = byId.get(edge.to);
    const isTreeEdge = edge.edge_kind !== 'reference_link' && dst?.parent_id === edge.from;
    if (isTreeEdge && spineNodeIds.has(edge.from) && spineNodeIds.has(edge.to)) {
      spineEdgeIds.add(edge.id);
    } else {
      supportMutedEdgeIds.add(edge.id);
    }
  }

  return {
    spineNodeIds,
    spineEdgeIds,
    supportMutedNodeIds,
    supportMutedEdgeIds,
  };
}

const EMPTY_ID_SET: ReadonlySet<string> = new Set();

export interface CanvasMaskStateInput {
  graph: ThinkingGraphState;
  previewDimmedNodeIds?: ReadonlySet<string>;
  previewTargetNodeIds?: ReadonlySet<string>;
  navHasFilter: boolean;
  navMatches: ReadonlyArray<{ id: string }>;
  lineageNodeIds?: ReadonlySet<string> | null;
}

export interface CanvasMaskState {
  /** 仅检查点回滚预览使用的待归档遮罩节点（触发虚线边与「将归档」徽标） */
  archiveDimmedIds: ReadonlySet<string>;
  /** 检查点回滚预览保留的目标节点 */
  archiveTargetIds: ReadonlySet<string>;
  /** 检索筛选与因果聚光使用的独立淡化节点（绝不触发「将归档」徽标） */
  filterDimmedIds: ReadonlySet<string>;
  /** 检索筛选与因果聚光的命中高亮节点 */
  filterTargetIds: ReadonlySet<string>;
  /** 全景雷达高亮目标（优先回滚预览目标，否则取检索/聚光命中） */
  radarHighlightedIds: ReadonlySet<string>;
}

/**
 * 将检查点回滚归档预览遮罩与检索筛选/因果聚光淡化严格拆分为两组独立状态，
 * 避免正常活跃卡片在寻卡检索或聚光态下被误标为「将归档」。
 */
export function computeCanvasMaskState(
  input: CanvasMaskStateInput,
): CanvasMaskState {
  const archiveDimmed = input.previewDimmedNodeIds ?? EMPTY_ID_SET;
  const archiveTarget = input.previewTargetNodeIds ?? EMPTY_ID_SET;
  if (archiveDimmed.size > 0) {
    return {
      archiveDimmedIds: archiveDimmed,
      archiveTargetIds: archiveTarget,
      filterDimmedIds: EMPTY_ID_SET,
      filterTargetIds: EMPTY_ID_SET,
      radarHighlightedIds: archiveTarget,
    };
  }

  const targetSet = new Set<string>();
  let activeFilterMask = false;
  if (input.navHasFilter) {
    activeFilterMask = true;
    for (const match of input.navMatches) {
      targetSet.add(match.id);
    }
  }
  if (input.lineageNodeIds) {
    if (!activeFilterMask) {
      activeFilterMask = true;
      for (const id of input.lineageNodeIds) {
        targetSet.add(id);
      }
    } else {
      for (const id of Array.from(targetSet)) {
        if (!input.lineageNodeIds.has(id)) {
          targetSet.delete(id);
        }
      }
    }
  }

  if (!activeFilterMask) {
    return {
      archiveDimmedIds: EMPTY_ID_SET,
      archiveTargetIds: archiveTarget,
      filterDimmedIds: EMPTY_ID_SET,
      filterTargetIds: EMPTY_ID_SET,
      radarHighlightedIds: archiveTarget,
    };
  }

  const dimmed = new Set<string>();
  for (const node of input.graph.nodes) {
    if (!targetSet.has(node.id)) {
      dimmed.add(node.id);
    }
  }
  return {
    archiveDimmedIds: EMPTY_ID_SET,
    archiveTargetIds: EMPTY_ID_SET,
    filterDimmedIds: dimmed,
    filterTargetIds: targetSet,
    radarHighlightedIds: targetSet,
  };
}
