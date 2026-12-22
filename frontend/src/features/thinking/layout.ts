import { hierarchy, tree, type HierarchyPointNode } from 'd3-hierarchy';
import type {
  CardKind,
  LayoutMode,
  NodeSize,
  PinnedPositionMap,
  Point2D,
  SiblingOrderMode,
  ThinkingGraphState,
  ThinkingNode,
  ViewportTransform,
} from './types';

export const CARD_WIDTH = 248;
export const CARD_HEIGHT = 96;
export const FOREST_TREE_GAP = 104;
export const FOREST_RADIAL_GAP = 128;
export const FOREST_HORIZONTAL_V_GAP = 88;
const MAX_MEASURED_HEIGHT = 760;
const VERTICAL_H_GAP = 24;
const VERTICAL_V_GAP = 52;
const HORIZONTAL_H_GAP = 68;
const HORIZONTAL_V_GAP = 22;
const RADIAL_RING_STEP = 225;

export interface SafeViewportPadding {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

export interface FocusViewportOptions {
  minZoom?: number;
  maxZoom?: number;
  readableMinZoom?: number;
  latestNodeId?: string | null;
  anchorNodeId?: string | null;
}

interface TreeDatum {
  id: string;
  kind: CardKind;
  children: TreeDatum[];
}

interface LocalTreeProjection {
  coords: Map<string, Point2D>;
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

export interface AutoForestLayout {
  autoCoords: Map<string, Point2D>;
  parentById: Map<string, string | null>;
}

const KIND_ORDER: Record<CardKind, number> = {
  issue: 0,
  conclusion: 1,
  formula: 2,
  source: 3,
  fact: 4,
  action: 5,
  option: 6,
  pro: 7,
  con: 8,
  ghost_question: 9,
};

export interface VisibleGraphProjection {
  graph: ThinkingGraphState;
  hiddenDescendantCount: Record<string, number>;
}

/**
 * 过滤被折叠节点隐藏的子孙子树，并统计每张折叠卡片下方隐藏的子孙节点总数，
 * 防止深层节点发散导致画布过载（Spec v2 不变量 #2）。
 */
export function filterVisibleGraph(
  graph: ThinkingGraphState,
  collapsedIds: ReadonlySet<string>,
): VisibleGraphProjection {
  if (!graph.nodes.length || collapsedIds.size === 0) {
    return { graph, hiddenDescendantCount: {} };
  }
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const hiddenIds = new Set<string>();
  const hiddenDescendantCount: Record<string, number> = {};

  for (const node of graph.nodes) {
    let cursor = node.parent_id;
    const guard = new Set<string>([node.id]);
    let nearestCollapsed: string | null = null;
    while (cursor && !guard.has(cursor)) {
      guard.add(cursor);
      if (collapsedIds.has(cursor)) {
        nearestCollapsed = cursor;
        break;
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
    if (nearestCollapsed) {
      hiddenIds.add(node.id);
      hiddenDescendantCount[nearestCollapsed] = (hiddenDescendantCount[nearestCollapsed] ?? 0) + 1;
    }
  }

  if (hiddenIds.size === 0) {
    return { graph, hiddenDescendantCount: {} };
  }

  const visibleNodes = graph.nodes.filter((n) => !hiddenIds.has(n.id));
  const visibleEdges = graph.edges.filter((e) => !hiddenIds.has(e.from) && !hiddenIds.has(e.to));
  return {
    graph: { nodes: visibleNodes, edges: visibleEdges },
    hiddenDescendantCount,
  };
}

function roundCoord(value: number): number {
  return Math.round(value * 10) / 10;
}

function clampMeasuredHeight(size: NodeSize | undefined): number {
  if (!size || !Number.isFinite(size.height) || size.height <= 0) {
    return CARD_HEIGHT;
  }
  // 量化到 4px 阶梯，避免亚像素测量波动触发频繁重算
  const quantized = Math.ceil(size.height / 4) * 4;
  return Math.max(CARD_HEIGHT, Math.min(MAX_MEASURED_HEIGHT, quantized));
}

function buildForestTrees(
  graph: ThinkingGraphState,
  siblingOrder: SiblingOrderMode = 'semantic_kind',
): {
  trees: TreeDatum[];
  parentById: Map<string, string | null>;
} {
  const nodes = graph.nodes;
  const byId = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const parentById = new Map<string, string | null>();

  // 1. 优先采纳节点的 parent_id，缺失时仅对非 issue 节点从 edges 补齐，
  //    避免跨主题关联边把独立的顶层 issue 根节点错误降级为另一棵树的子节点
  for (const node of nodes) {
    if (node.parent_id && node.parent_id !== node.id && byId.has(node.parent_id)) {
      parentById.set(node.id, node.parent_id);
    } else {
      parentById.set(node.id, null);
    }
  }
  for (const edge of graph.edges) {
    if (edge.edge_kind === 'reference_link') {
      // 跨分支虚线文献引用边不参与主树父子层级排版（Spec v2 不变量 #2）
      continue;
    }
    const targetNode = byId.get(edge.to);
    if (
      edge.from !== edge.to &&
      byId.has(edge.from) &&
      targetNode &&
      targetNode.kind !== 'issue' &&
      targetNode.kind !== 'source' &&
      parentById.get(edge.to) === null
    ) {
      parentById.set(edge.to, edge.from);
    }
  }

  // 破环检查：确保任意节点向上追溯都能收敛到 null
  for (const node of nodes) {
    const seen = new Set<string>([node.id]);
    let cursor = parentById.get(node.id) ?? null;
    while (cursor !== null) {
      if (seen.has(cursor)) {
        parentById.set(node.id, null);
        break;
      }
      seen.add(cursor);
      cursor = parentById.get(cursor) ?? null;
    }
  }

  const childrenMap = new Map<string, ThinkingNode[]>();
  const roots: ThinkingNode[] = [];
  for (const node of nodes) {
    const pid = parentById.get(node.id) ?? null;
    if (pid === null) {
      roots.push(node);
    } else {
      const bucket = childrenMap.get(pid);
      if (bucket) bucket.push(node);
      else childrenMap.set(pid, [node]);
    }
  }

  // 树内同级排序：
  // - semantic_kind（默认/权衡/复盘）：issue → conclusion → source → fact → action → option → pro → con → ghost_question
  // - document_order（概念拆解/公式推导）：实线卡按 evidence.start 原文顺序升序（缺省保原始插入序），ghost_question 置末
  // 顶层多个根节点则严格保持首次出现顺序，避免后写的新议题跳到先写主题的左侧
  const nodeIndexById = new Map<string, number>();
  nodes.forEach((node, idx) => {
    nodeIndexById.set(node.id, idx);
  });

  const sortSiblings = (list: ThinkingNode[]): ThinkingNode[] => {
    if (siblingOrder === 'document_order') {
      return [...list].sort((a, b) => {
        const aGhost = a.kind === 'ghost_question';
        const bGhost = b.kind === 'ghost_question';
        if (aGhost !== bGhost) return aGhost ? 1 : -1;
        const aStart =
          typeof a.evidence?.start === 'number' && Number.isFinite(a.evidence.start)
            ? a.evidence.start
            : Number.POSITIVE_INFINITY;
        const bStart =
          typeof b.evidence?.start === 'number' && Number.isFinite(b.evidence.start)
            ? b.evidence.start
            : Number.POSITIVE_INFINITY;
        if (aStart !== bStart) return aStart - bStart;
        return (nodeIndexById.get(a.id) ?? 0) - (nodeIndexById.get(b.id) ?? 0);
      });
    }
    return [...list].sort((a, b) => KIND_ORDER[a.kind] - KIND_ORDER[b.kind]);
  };

  const toDatum = (node: ThinkingNode): TreeDatum => {
    const kids = sortSiblings(childrenMap.get(node.id) ?? []);
    return {
      id: node.id,
      kind: node.kind,
      children: kids.map(toDatum),
    };
  };

  return {
    trees: roots.map(toDatum),
    parentById,
  };
}

function projectVerticalTree(
  treeDatum: TreeDatum,
  measuredSizes?: Record<string, NodeSize>,
): LocalTreeProjection {
  const h = hierarchy<TreeDatum>(treeDatum, (d) => d.children);
  const layout = tree<TreeDatum>()
    .nodeSize([CARD_WIDTH + VERTICAL_H_GAP, CARD_HEIGHT + VERTICAL_V_GAP])
    .separation((a, b) => (a.parent === b.parent ? 1.02 : 1.18));
  const positioned = layout(h);

  // 每棵独立主题树单独统计各层真实渲染高度，防止右侧新树高卡撑开左侧旧树层距，也防止仅底层为默认高度时漏算层级偏移
  let maxLevel = 0;
  const maxHeightByLevel = new Map<number, number>();
  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    if (d.depth > maxLevel) maxLevel = d.depth;
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    const prev = maxHeightByLevel.get(d.depth) ?? 0;
    if (nodeH > prev) maxHeightByLevel.set(d.depth, nodeH);
  });

  const levelTopY = new Map<number, number>();
  let accY = 0;
  for (let lvl = 0; lvl <= maxLevel; lvl += 1) {
    levelTopY.set(lvl, accY);
    accY += (maxHeightByLevel.get(lvl) ?? CARD_HEIGHT) + VERTICAL_V_GAP;
  }

  const coords = new Map<string, Point2D>();
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    const leftX = d.x - CARD_WIDTH / 2;
    const topY = levelTopY.get(d.depth) ?? d.y;
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    coords.set(d.data.id, { x: leftX, y: topY });
    if (leftX < minX) minX = leftX;
    if (leftX + CARD_WIDTH > maxX) maxX = leftX + CARD_WIDTH;
    if (topY < minY) minY = topY;
    if (topY + nodeH > maxY) maxY = topY + nodeH;
  });

  return {
    coords,
    minX: Number.isFinite(minX) ? minX : -CARD_WIDTH / 2,
    maxX: Number.isFinite(maxX) ? maxX : CARD_WIDTH / 2,
    minY: Number.isFinite(minY) ? minY : 0,
    maxY: Number.isFinite(maxY) ? maxY : CARD_HEIGHT,
  };
}

function projectHorizontalTree(
  treeDatum: TreeDatum,
  measuredSizes?: Record<string, NodeSize>,
): LocalTreeProjection {
  const h = hierarchy<TreeDatum>(treeDatum, (d) => d.children);
  const unitY = CARD_HEIGHT + HORIZONTAL_V_GAP;
  const layout = tree<TreeDatum>()
    .nodeSize([unitY, CARD_WIDTH + HORIZONTAL_H_GAP])
    .separation((a, b) => {
      const hA = clampMeasuredHeight(measuredSizes?.[a.data.id]);
      const hB = clampMeasuredHeight(measuredSizes?.[b.data.id]);
      const minCenterDist = (hA + hB) / 2 + HORIZONTAL_V_GAP;
      const ratio = Math.max(1, minCenterDist / unitY);
      return ratio * (a.parent === b.parent ? 1.02 : 1.16);
    });
  const positioned = layout(h);

  const coords = new Map<string, Point2D>();
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    const leftX = d.depth * (CARD_WIDTH + HORIZONTAL_H_GAP);
    const topY = d.x - nodeH / 2;
    coords.set(d.data.id, { x: leftX, y: topY });
    if (leftX < minX) minX = leftX;
    if (leftX + CARD_WIDTH > maxX) maxX = leftX + CARD_WIDTH;
    if (topY < minY) minY = topY;
    if (topY + nodeH > maxY) maxY = topY + nodeH;
  });

  return {
    coords,
    minX: Number.isFinite(minX) ? minX : 0,
    maxX: Number.isFinite(maxX) ? maxX : CARD_WIDTH,
    minY: Number.isFinite(minY) ? minY : -CARD_HEIGHT / 2,
    maxY: Number.isFinite(maxY) ? maxY : CARD_HEIGHT / 2,
  };
}

function projectRadialTree(
  treeDatum: TreeDatum,
  measuredSizes?: Record<string, NodeSize>,
): LocalTreeProjection {
  const h = hierarchy<TreeDatum>(treeDatum, (d) => d.children);
  const maxDepth = Math.max(1, h.height);
  let maxCardH = CARD_HEIGHT;
  h.each((d) => {
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    if (nodeH > maxCardH) maxCardH = nodeH;
  });
  const ringStep = Math.max(RADIAL_RING_STEP, maxCardH + 140);
  const radius = Math.max(ringStep, maxDepth * ringStep);
  const layout = tree<TreeDatum>()
    .size([2 * Math.PI, radius])
    .separation((a, b) => (a.parent === b.parent ? 1.25 : 1.75) / Math.max(1, a.depth));
  const positioned = layout(h);

  const coords = new Map<string, Point2D>();
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    const r = d.depth === 0 ? 0 : d.depth * ringStep;
    const theta = d.x - Math.PI / 2;
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    const leftX = r * Math.cos(theta) - CARD_WIDTH / 2;
    const topY = r * Math.sin(theta) - nodeH / 2;
    coords.set(d.data.id, { x: leftX, y: topY });
    if (leftX < minX) minX = leftX;
    if (leftX + CARD_WIDTH > maxX) maxX = leftX + CARD_WIDTH;
    if (topY < minY) minY = topY;
    if (topY + nodeH > maxY) maxY = topY + nodeH;
  });

  return {
    coords,
    minX: Number.isFinite(minX) ? minX : -CARD_WIDTH / 2,
    maxX: Number.isFinite(maxX) ? maxX : CARD_WIDTH / 2,
    minY: Number.isFinite(minY) ? minY : -CARD_HEIGHT / 2,
    maxY: Number.isFinite(maxY) ? maxY : CARD_HEIGHT / 2,
  };
}

/**
 * 将多棵独立主题树按包围盒从左到右拼接为森林：
 * - 第 1 棵树固定锚定在原局部坐标系（根节点居中于 x = 0），右侧新树生长时左树零漂移；
 * - 后续每棵树严格以 treeGap 间隔排在前一棵树包围盒右侧，兼顾纵向森林与放射多星系布局。
 */
function packForestProjections(
  projections: readonly LocalTreeProjection[],
  treeGap: number,
): Map<string, Point2D> {
  const merged = new Map<string, Point2D>();
  let cursorRightX = 0;

  for (let i = 0; i < projections.length; i += 1) {
    const proj = projections[i];
    if (!proj) continue;
    const shiftX = i === 0 ? 0 : cursorRightX + treeGap - proj.minX;
    for (const [id, pt] of proj.coords.entries()) {
      merged.set(id, {
        x: roundCoord(pt.x + shiftX),
        y: roundCoord(pt.y),
      });
    }
    cursorRightX = proj.maxX + shiftX;
  }

  return merged;
}

function packHorizontalForestProjections(
  projections: readonly LocalTreeProjection[],
  treeGapY: number,
): Map<string, Point2D> {
  const merged = new Map<string, Point2D>();
  let cursorBottomY = 0;

  for (let i = 0; i < projections.length; i += 1) {
    const proj = projections[i];
    if (!proj) continue;
    const shiftY = i === 0 ? 0 : cursorBottomY + treeGapY - proj.minY;
    for (const [id, pt] of proj.coords.entries()) {
      merged.set(id, {
        x: roundCoord(pt.x),
        y: roundCoord(pt.y + shiftY),
      });
    }
    cursorBottomY = proj.maxY + shiftY;
  }

  return merged;
}

/**
 * 计算父卡片发散出口相对卡片左上角的折合锚点坐标（供新卡萌发与折叠收拢共用，确保视觉端口严丝合缝）。
 */
export function computeOutgoingPortCollapseTarget(
  parentPos: Point2D,
  mode: LayoutMode,
  parentSize?: NodeSize,
): Point2D {
  const parentH = clampMeasuredHeight(parentSize);
  if (mode === 'horizontal') {
    return {
      x: roundCoord(parentPos.x + CARD_WIDTH * 0.42),
      y: roundCoord(parentPos.y + (parentH - CARD_HEIGHT) * 0.5),
    };
  }
  if (mode === 'radial') {
    return {
      x: roundCoord(parentPos.x),
      y: roundCoord(parentPos.y),
    };
  }
  return {
    x: roundCoord(parentPos.x),
    y: roundCoord(parentPos.y + Math.max(12, parentH * 0.36)),
  };
}

/**
 * 纯自动森林拓扑坐标计算（不依赖 pinnedPositions，使得单卡高频拖拽期间完全跳过 d3-hierarchy 重排）。
 */
export function computeAutoForestLayout(
  graph: ThinkingGraphState,
  mode: LayoutMode,
  measuredSizes?: Record<string, NodeSize>,
  siblingOrder: SiblingOrderMode = 'semantic_kind',
): AutoForestLayout {
  if (!graph.nodes.length) {
    return { autoCoords: new Map(), parentById: new Map() };
  }
  const { trees, parentById } = buildForestTrees(graph, siblingOrder);
  const projections = trees.map((treeDatum) => {
    if (mode === 'horizontal') return projectHorizontalTree(treeDatum, measuredSizes);
    if (mode === 'radial') return projectRadialTree(treeDatum, measuredSizes);
    return projectVerticalTree(treeDatum, measuredSizes);
  });
  const autoCoords =
    mode === 'horizontal'
      ? packHorizontalForestProjections(projections, FOREST_HORIZONTAL_V_GAP)
      : packForestProjections(
          projections,
          mode === 'radial' ? FOREST_RADIAL_GAP : FOREST_TREE_GAP,
        );
  return { autoCoords, parentById };
}

/**
 * 将用户手动锚定的 pinnedPositions 与其未锁定子节点的跟随偏移以 O(N) 叠加到自动森林布局之上。
 */
export function applyPinnedPositions(
  nodes: readonly ThinkingNode[],
  forest: AutoForestLayout,
  pinnedPositions: PinnedPositionMap,
): Record<string, Point2D> {
  if (!nodes.length) return {};
  const { autoCoords, parentById } = forest;
  const resolved: Record<string, Point2D> = {};

  const findNearestPinnedOffset = (nodeId: string): Point2D => {
    let cursor = parentById.get(nodeId) ?? null;
    const guard = new Set<string>();
    while (cursor !== null && !guard.has(cursor)) {
      guard.add(cursor);
      const pinned = pinnedPositions[cursor];
      const autoParent = autoCoords.get(cursor);
      if (pinned && autoParent) {
        return {
          x: pinned.x - autoParent.x,
          y: pinned.y - autoParent.y,
        };
      }
      cursor = parentById.get(cursor) ?? null;
    }
    return { x: 0, y: 0 };
  };

  for (const node of nodes) {
    const pinned = pinnedPositions[node.id];
    if (pinned) {
      resolved[node.id] = { x: pinned.x, y: pinned.y };
      continue;
    }
    const autoPos = autoCoords.get(node.id) ?? { x: 0, y: 0 };
    const parentShift = findNearestPinnedOffset(node.id);
    resolved[node.id] = {
      x: Math.round((autoPos.x + parentShift.x) * 10) / 10,
      y: Math.round((autoPos.y + parentShift.y) * 10) / 10,
    };
  }

  return resolved;
}

/**
 * 可插拔布局计算入口（Spec §4.1 + 多主题森林扩展）：
 * - 支持 vertical（自上而下纵向推演流）、horizontal（自左向右思维导图流）与 radial（放射星图布局）；
 * - 支持同一画布并存多个独立根节点（多主题森林）；
 * - 严格锁定用户手动微调过的 pinnedPositions（增量重排绝对坐标纹丝不动）；
 * - 挂载在已锁定父卡片下的新未锁定子节点，自动继承父卡片位移偏移量从父卡出口顺滑萌发。
 */
export function computeTargetPositions(
  graph: ThinkingGraphState,
  mode: LayoutMode,
  pinnedPositions: PinnedPositionMap,
  measuredSizes?: Record<string, NodeSize>,
  siblingOrder: SiblingOrderMode = 'semantic_kind',
): Record<string, Point2D> {
  if (!graph.nodes.length) return {};
  const forest = computeAutoForestLayout(graph, mode, measuredSizes, siblingOrder);
  return applyPinnedPositions(graph.nodes, forest, pinnedPositions);
}

interface BoundsBox {
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
  width: number;
  height: number;
}

function resolveSafeBox(
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
): {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
  centerX: number;
  centerY: number;
} {
  const W = Math.max(320, containerSize.width);
  const H = Math.max(240, containerSize.height);
  const innerPad = 18;
  const rawLeft = safeInsets ? Math.round(safeInsets.left) + innerPad : 32;
  const rawRight = safeInsets ? Math.round(safeInsets.right) + innerPad : 32;
  const rawTop = safeInsets ? Math.round(safeInsets.top) + innerPad : 32;
  const rawBottom = safeInsets ? Math.round(safeInsets.bottom) + innerPad : 32;

  const padLeft = Math.min(Math.round(W * 0.62), Math.max(20, rawLeft));
  const padRight = Math.min(Math.round(W * 0.45), Math.max(20, rawRight));
  const padTop = Math.min(Math.round(H * 0.42), Math.max(20, rawTop));
  const padBottom = Math.min(Math.round(H * 0.52), Math.max(20, rawBottom));

  const safeW = Math.max(180, W - padLeft - padRight);
  const safeH = Math.max(150, H - padTop - padBottom);
  return {
    left: padLeft,
    top: padTop,
    right: padLeft + safeW,
    bottom: padTop + safeH,
    width: safeW,
    height: safeH,
    centerX: padLeft + safeW / 2,
    centerY: padTop + safeH / 2,
  };
}

function measureTargetBounds(
  nodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes?: Record<string, NodeSize>,
): BoundsBox | null {
  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  let count = 0;

  for (const id of nodeIds) {
    const pos = targetPositions[id];
    if (!pos) continue;
    const size = measuredSizes?.[id];
    const w = size && Number.isFinite(size.width) && size.width > 0 ? size.width : CARD_WIDTH;
    const h = clampMeasuredHeight(size);
    if (pos.x < minX) minX = pos.x;
    if (pos.y < minY) minY = pos.y;
    if (pos.x + w > maxX) maxX = pos.x + w;
    if (pos.y + h > maxY) maxY = pos.y + h;
    count += 1;
  }

  if (count === 0) return null;
  return {
    minX,
    minY,
    maxX,
    maxY,
    width: Math.max(CARD_WIDTH, maxX - minX),
    height: Math.max(CARD_HEIGHT, maxY - minY),
  };
}

/**
 * 判断一组节点在当前视口变换下是否已完整落在未被遮挡的安全视野内且缩放可读。
 */
export function areNodesReadableInSafeViewport(
  nodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  currentViewport: ViewportTransform,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
  readableMinZoom = 0.68,
): boolean {
  if (currentViewport.zoom < readableMinZoom || currentViewport.zoom > 1.3) {
    return false;
  }
  const bounds = measureTargetBounds(nodeIds, targetPositions, measuredSizes);
  if (!bounds) return true;
  const safe = resolveSafeBox(containerSize, safeInsets);
  const screenLeft = bounds.minX * currentViewport.zoom + currentViewport.x;
  const screenTop = bounds.minY * currentViewport.zoom + currentViewport.y;
  const screenRight = bounds.maxX * currentViewport.zoom + currentViewport.x;
  const screenBottom = bounds.maxY * currentViewport.zoom + currentViewport.y;
  const tolerance = 14;
  return (
    screenLeft >= safe.left - tolerance &&
    screenTop >= safe.top - tolerance &&
    screenRight <= safe.right + tolerance &&
    screenBottom <= safe.bottom + tolerance
  );
}

/**
 * 计算生成态局部聚焦视口：
 * - 始终围绕当前正在生成的节点组（父锚点 + 本批流式长出的子节点）在未遮挡安全视口内居中对焦，
 *   不再对整张大图做全局 fitView，避免深层子节点发散时画面被无关远端分支拉伸缩小；
 * - 若本批同层子节点过多导致包围盒缩放低于可读下限（默认 0.68），自动收紧到「父锚点 + 最新生成节点」或单节点，
 *   保证正在生成的卡片文字始终清晰可读。
 */
export function computeFocusViewport(
  focusNodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
  options: FocusViewportOptions = {},
): ViewportTransform | null {
  if (containerSize.width <= 0 || containerSize.height <= 0) return null;

  const minZoom = options.minZoom ?? 0.28;
  const maxZoom = options.maxZoom ?? 1.04;
  const readableMinZoom = Math.max(minZoom, Math.min(maxZoom, options.readableMinZoom ?? 0.68));
  const safe = resolveSafeBox(containerSize, safeInsets);

  const uniqueFocus = Array.from(new Set(focusNodeIds.filter((id) => Boolean(targetPositions[id]))));
  if (uniqueFocus.length === 0) return null;

  let chosenBounds = measureTargetBounds(uniqueFocus, targetPositions, measuredSizes);
  if (!chosenBounds) return null;

  let fitZoom = Math.min(safe.width / chosenBounds.width, safe.height / chosenBounds.height);

  // 若整批候选节点跨度过大导致缩放低于可读阈值，自动收紧到「直接父节点 + 最新生成节点」或最新单节点
  const latestId =
    options.latestNodeId && targetPositions[options.latestNodeId]
      ? options.latestNodeId
      : uniqueFocus[uniqueFocus.length - 1] ?? null;
  const anchorId =
    options.anchorNodeId && targetPositions[options.anchorNodeId]
      ? options.anchorNodeId
      : null;

  if (fitZoom < readableMinZoom && latestId && uniqueFocus.length > 1) {
    const pairIds = anchorId && anchorId !== latestId ? [anchorId, latestId] : [latestId];
    const pairBounds = measureTargetBounds(pairIds, targetPositions, measuredSizes);
    if (pairBounds) {
      const pairZoom = Math.min(safe.width / pairBounds.width, safe.height / pairBounds.height);
      if (pairZoom >= readableMinZoom && pairIds.length > 1) {
        chosenBounds = pairBounds;
        fitZoom = pairZoom;
      } else {
        const singleBounds = measureTargetBounds([latestId], targetPositions, measuredSizes);
        if (singleBounds) {
          chosenBounds = singleBounds;
          fitZoom = Math.min(safe.width / singleBounds.width, safe.height / singleBounds.height);
        }
      }
    }
  }

  const zoom = Math.round(Math.max(minZoom, Math.min(maxZoom, fitZoom)) * 1000) / 1000;
  const boundsCenterX = (chosenBounds.minX + chosenBounds.maxX) / 2;
  const boundsCenterY = (chosenBounds.minY + chosenBounds.maxY) / 2;

  return {
    x: roundCoord(safe.centerX - boundsCenterX * zoom),
    y: roundCoord(safe.centerY - boundsCenterY * zoom),
    zoom,
  };
}
