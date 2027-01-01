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
export const RADAR_MIN_NODES = 12;
export const RADAR_W = 166;
export const RADAR_H = 104;
export const RADAR_HEADER_EST_H = 32;
export const RADAR_OFFSET_RIGHT = 14;
export const RADAR_OFFSET_BOTTOM = 84;
export const RADAR_CLEARANCE_GAP = 16;
export const RADAR_MOBILE_BREAKPOINT = 680;
export const AUTO_READABLE_MIN_ZOOM = 0.6;
const MAX_MEASURED_WIDTH = 520;
const MAX_MEASURED_HEIGHT = 760;
const VERTICAL_H_GAP = 24;
const VERTICAL_V_GAP = 52;
const HORIZONTAL_H_GAP = 68;
const HORIZONTAL_V_GAP = 22;
const RADIAL_RING_MIN_STEP = 216;
const RADIAL_RING_CLEARANCE = 44;
const RADIAL_SIBLING_GAP = 26;
const RADIAL_COLLISION_GAP = 18;
const RADIAL_ELLIPSE_MIN_ASPECT = 1.18;
const RADIAL_ELLIPSE_MAX_ASPECT = 1.42;
const RADIAL_TWO_BRANCH_TILT = Math.PI / 4;
const RADIAL_TWO_BRANCH_MIN_BOTTOM_GAP = Math.PI / 3;
const RADIAL_FOREST_TARGET_ASPECT = 1.55;
const FOREST_GRID_TARGET_ASPECT = 1.55;
const RADIAL_RELAX_PASSES = 6;
const RADIAL_COLLISION_MAX_ITERS = 28;

export interface SafeViewportPadding {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

export const DEFAULT_FULLSCREEN_SAFE_INSETS: SafeViewportPadding = {
  top: 68,
  right: 24,
  bottom: 52,
  left: 24,
};

export interface FullscreenChromeRects {
  paneTop: number;
  paneBottom: number;
  chromeBottom: number | null;
  chromeHeight: number;
  dockTop: number | null;
  dockHeight: number;
}

/** 根据全屏舞台内实测的悬浮顶栏与底栏边界，推导未遮挡安全内边距。 */
export function computeFullscreenSafeInsets(
  rects: FullscreenChromeRects,
): SafeViewportPadding {
  const top =
    rects.chromeBottom !== null && rects.chromeHeight > 0
      ? Math.max(56, Math.ceil(rects.chromeBottom - rects.paneTop + 10))
      : DEFAULT_FULLSCREEN_SAFE_INSETS.top;
  const bottom =
    rects.dockTop !== null && rects.dockHeight > 0
      ? Math.max(48, Math.ceil(rects.paneBottom - rects.dockTop + 10))
      : DEFAULT_FULLSCREEN_SAFE_INSETS.bottom;
  return {
    top,
    right: DEFAULT_FULLSCREEN_SAFE_INSETS.right,
    bottom,
    left: DEFAULT_FULLSCREEN_SAFE_INSETS.left,
  };
}

export interface ExclusionRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface FocusViewportOptions {
  minZoom?: number;
  maxZoom?: number;
  readableMinZoom?: number;
  latestNodeId?: string | null;
  anchorNodeId?: string | null;
  exclusionRects?: readonly ExclusionRect[];
}

export interface BalancedAutoViewportInput {
  graph: ThinkingGraphState;
  allNodeIds: readonly string[];
  targetPositions: Record<string, Point2D>;
  measuredSizes?: Record<string, NodeSize>;
  containerSize: NodeSize;
  safeInsets?: SafeViewportPadding;
  focusAnchorIds?: readonly string[];
  exclusionRects?: readonly ExclusionRect[];
  minReadableZoom?: number;
  maxZoom?: number;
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
  fact: 2,
  option: 3,
  pro: 4,
  con: 5,
  formula: 6,
  action: 7,
  source: 8,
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

function clampMeasuredWidth(size: NodeSize | undefined): number {
  if (!size || !Number.isFinite(size.width) || size.width <= 0) {
    return CARD_WIDTH;
  }
  const quantized = Math.ceil(size.width / 4) * 4;
  return Math.max(CARD_WIDTH, Math.min(MAX_MEASURED_WIDTH, quantized));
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
    return [...list].sort((a, b) => (KIND_ORDER[a.kind] ?? 99) - (KIND_ORDER[b.kind] ?? 99));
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

  // 每棵独立主题树单独统计各层真实渲染高度与单父节点最大横向扇出跨度：
  // 1~2 窄分支保持 52px 紧凑层距；3+ 宽分支按扇出跨度温和补充垂直呼吸空间（上限 +48px），消除扁平“水平蜘蛛腿”贴顶感
  let maxLevel = 0;
  const maxHeightByLevel = new Map<number, number>();
  const maxFanSpanByLevel = new Map<number, number>();
  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    if (d.depth > maxLevel) maxLevel = d.depth;
    const nodeH = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    const prev = maxHeightByLevel.get(d.depth) ?? 0;
    if (nodeH > prev) maxHeightByLevel.set(d.depth, nodeH);
    if (d.children && d.children.length >= 3) {
      let minChildX = Number.POSITIVE_INFINITY;
      let maxChildX = Number.NEGATIVE_INFINITY;
      for (const child of d.children) {
        if (child.x < minChildX) minChildX = child.x;
        if (child.x > maxChildX) maxChildX = child.x;
      }
      const span = maxChildX - minChildX;
      const prevSpan = maxFanSpanByLevel.get(d.depth) ?? 0;
      if (span > prevSpan) maxFanSpanByLevel.set(d.depth, span);
    }
  });

  const levelTopY = new Map<number, number>();
  let accY = 0;
  for (let lvl = 0; lvl <= maxLevel; lvl += 1) {
    levelTopY.set(lvl, accY);
    const fanSpan = maxFanSpanByLevel.get(lvl) ?? 0;
    const extraFanGap =
      fanSpan > 360 ? Math.min(48, Math.round((fanSpan - 360) * 0.045)) : 0;
    accY += (maxHeightByLevel.get(lvl) ?? CARD_HEIGHT) + VERTICAL_V_GAP + extraFanGap;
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

interface RadialPlacement {
  id: string;
  parentId: string | null;
  depth: number;
  isLeaf: boolean;
  width: number;
  height: number;
  rawX: number;
  theta: number;
  cx: number;
  cy: number;
}

const TWO_PI = Math.PI * 2;

function normalizeAngle(rad: number): number {
  const m = rad % TWO_PI;
  return m < 0 ? m + TWO_PI : m;
}

function positiveAngleDiff(from: number, to: number): number {
  const diff = normalizeAngle(to - from);
  return diff === 0 ? TWO_PI : diff;
}

function signedAngleDiff(from: number, to: number): number {
  let diff = (to - from) % TWO_PI;
  if (diff > Math.PI) diff -= TWO_PI;
  if (diff < -Math.PI) diff += TWO_PI;
  return diff;
}

/**
 * 单位椭圆 (α cos θ, sin θ) 上，位于中点角 midTheta 的相邻两张矩形卡片所需的切向弧长权重：
 * 精确反映「上下弧段按卡片宽度占位、左右弧段按卡片高度占位」的非对称矩形几何。
 */
function radialPairAngularDemand(
  a: RadialPlacement,
  b: RadialPlacement,
  midTheta: number,
  ellipseAspect: number,
): number {
  const gap = a.parentId === b.parentId ? RADIAL_SIBLING_GAP : RADIAL_SIBLING_GAP + 12;
  const reqX = (a.width + b.width) / 2 + gap;
  const reqY = (a.height + b.height) / 2 + gap;
  const sinAbs = Math.abs(Math.sin(midTheta));
  const cosAbs = Math.abs(Math.cos(midTheta));
  const byX = sinAbs > 1e-4 ? reqX / (ellipseAspect * sinAbs) : Number.POSITIVE_INFINITY;
  const byY = cosAbs > 1e-4 ? reqY / cosAbs : Number.POSITIVE_INFINITY;
  return Math.min(byX, byY);
}

/**
 * 单位椭圆上任意同环两张卡片满足零重叠（净间距 >= gap）所需的精确最小基准半径 r。
 */
function radialPairMinRadius(
  a: RadialPlacement,
  b: RadialPlacement,
  ellipseAspect: number,
  gap: number,
): number {
  const dux = Math.abs(ellipseAspect * (Math.cos(b.theta) - Math.cos(a.theta)));
  const duy = Math.abs(Math.sin(b.theta) - Math.sin(a.theta));
  const reqX = (a.width + b.width) / 2 + gap;
  const reqY = (a.height + b.height) / 2 + gap;
  const rByX = dux > 1e-4 ? reqX / dux : Number.POSITIVE_INFINITY;
  const rByY = duy > 1e-4 ? reqY / duy : Number.POSITIVE_INFINITY;
  const needed = Math.min(rByX, rByY);
  return Number.isFinite(needed) ? needed : 0;
}

/**
 * 放射星图三层确定性防重叠布局：
 * 1) 按层自适应椭圆半径（同时满足层间径向高度清障与同环任意对矩形周长零重叠）；
 * 2) 保序切向弧度重分配（把左右富余弧度让渡给上下宽卡，且不打乱同级顺序与父子扇区）；
 * 3) 径向优先 AABB 碰撞消解兜底（消除超高卡与跨层对角擦边，根节点锚定原点不动）。
 */
function projectRadialTree(
  treeDatum: TreeDatum,
  measuredSizes?: Record<string, NodeSize>,
): LocalTreeProjection {
  const h = hierarchy<TreeDatum>(treeDatum, (d) => d.children);
  const sizeById = new Map<string, { width: number; height: number }>();
  let totalW = 0;
  let totalH = 0;
  let nodeCount = 0;
  h.each((d) => {
    const width = clampMeasuredWidth(measuredSizes?.[d.data.id]);
    const height = clampMeasuredHeight(measuredSizes?.[d.data.id]);
    sizeById.set(d.data.id, { width, height });
    totalW += width;
    totalH += height;
    nodeCount += 1;
  });

  // 单节点树快速返回：根节点居中于 (0, 0)
  if (nodeCount <= 1) {
    const rootSize = sizeById.get(treeDatum.id) ?? { width: CARD_WIDTH, height: CARD_HEIGHT };
    const leftX = -rootSize.width / 2;
    const topY = -rootSize.height / 2;
    return {
      coords: new Map([[treeDatum.id, { x: leftX, y: topY }]]),
      minX: leftX,
      maxX: leftX + rootSize.width,
      minY: topY,
      maxY: topY + rootSize.height,
    };
  }

  // 自适应椭圆纵横比 α：扁平卡片取略宽椭圆缓解上下弧段拥挤，高卡自动趋近正圆
  const avgAspect = totalW / Math.max(1, totalH);
  const ellipseAspect = Math.max(
    RADIAL_ELLIPSE_MIN_ASPECT,
    Math.min(RADIAL_ELLIPSE_MAX_ASPECT, Math.sqrt(avgAspect)),
  );

  // 初始扇区顺序由 d3-hierarchy 给出，按真实卡片占位比例微调同层 separation
  const layout = tree<TreeDatum>()
    .size([TWO_PI, 1])
    .separation((a, b) => {
      const sa = sizeById.get(a.data.id) ?? { width: CARD_WIDTH, height: CARD_HEIGHT };
      const sb = sizeById.get(b.data.id) ?? { width: CARD_WIDTH, height: CARD_HEIGHT };
      const sizeWeight =
        ((sa.width + sb.width) / (2 * CARD_WIDTH)) * 0.65 +
        ((sa.height + sb.height) / (2 * CARD_HEIGHT)) * 0.35;
      const base = a.parent === b.parent ? 1.2 : 1.65;
      return (base * Math.max(0.85, sizeWeight)) / Math.max(1, a.depth);
    });
  const positioned = layout(h);

  // 计算每个节点子树在初始 d3 布局中的角扇区（用于保证松弛期间绝不侵入兄弟子树的角通道、零交叉边）
  const subtreeSpanById = new Map<string, { minX: number; maxX: number }>();
  positioned.eachAfter((d: HierarchyPointNode<TreeDatum>) => {
    if (!d.children || d.children.length === 0) {
      subtreeSpanById.set(d.data.id, { minX: d.x, maxX: d.x });
      return;
    }
    let minX = d.x;
    let maxX = d.x;
    for (const child of d.children) {
      const span = subtreeSpanById.get(child.data.id);
      if (span) {
        if (span.minX < minX) minX = span.minX;
        if (span.maxX > maxX) maxX = span.maxX;
      }
    }
    subtreeSpanById.set(d.data.id, { minX, maxX });
  });

  const placements: RadialPlacement[] = [];
  const placementById = new Map<string, RadialPlacement>();
  const rings = new Map<number, RadialPlacement[]>();
  let maxDepth = 0;

  positioned.each((d: HierarchyPointNode<TreeDatum>) => {
    const sz = sizeById.get(d.data.id) ?? { width: CARD_WIDTH, height: CARD_HEIGHT };
    const theta = normalizeAngle(d.x - Math.PI / 2);
    const item: RadialPlacement = {
      id: d.data.id,
      parentId: d.parent ? d.parent.data.id : null,
      depth: d.depth,
      isLeaf: !d.children || d.children.length === 0,
      width: sz.width,
      height: sz.height,
      rawX: d.x,
      theta,
      cx: 0,
      cy: 0,
    };
    placements.push(item);
    placementById.set(item.id, item);
    if (d.depth > maxDepth) maxDepth = d.depth;
    const bucket = rings.get(d.depth);
    if (bucket) bucket.push(item);
    else rings.set(d.depth, [item]);
  });

  // 第 2 层：保序且保扇区不交叉的切向弧度重分配
  // 2a) 第 1 环：当第 1 环全为叶节点（单层星图）时整圈按矩形切向需求重排；
  //     当第 1 环混有带外层子树的内部节点时，内部节点锚定在其子树角中心，叶节点仅在相邻子树扇区外的自由弧段内平滑展开。
  const minAngularGap = 0.035;
  const ring1 = rings.get(1);
  if (ring1 && ring1.length >= 3) {
    ring1.sort((a, b) => a.theta - b.theta);
    const m = ring1.length;
    const allLeaves = ring1.every((item) => item.isLeaf);

    // 预计算每个第 1 环节点的左右角边界（以相对原点 d.x 映射的角扇区为准，防止叶节点侵入兄弟子树外延通道）
    const wedgeHalfLeft = new Map<string, number>();
    const wedgeHalfRight = new Map<string, number>();
    for (const item of ring1) {
      const span = subtreeSpanById.get(item.id);
      if (!span || item.isLeaf) {
        wedgeHalfLeft.set(item.id, 0);
        wedgeHalfRight.set(item.id, 0);
      } else {
        const leftSpan = Math.max(0, item.rawX - span.minX);
        const rightSpan = Math.max(0, span.maxX - item.rawX);
        wedgeHalfLeft.set(item.id, leftSpan);
        wedgeHalfRight.set(item.id, rightSpan);
      }
    }

    for (let pass = 0; pass < RADIAL_RELAX_PASSES; pass += 1) {
      const deltas = new Array<number>(m).fill(0);
      for (let i = 0; i < m; i += 1) {
        const prev = ring1[(i - 1 + m) % m]!;
        const curr = ring1[i]!;
        const next = ring1[(i + 1) % m]!;
        if (!allLeaves && !curr.isLeaf) continue;

        const rawGapLeft = positiveAngleDiff(prev.theta, curr.theta);
        const rawGapRight = positiveAngleDiff(curr.theta, next.theta);
        const blockedLeft = wedgeHalfRight.get(prev.id) ?? 0;
        const blockedRight = wedgeHalfLeft.get(next.id) ?? 0;
        const freeLeft = Math.max(minAngularGap, rawGapLeft - blockedLeft);
        const freeRight = Math.max(minAngularGap, rawGapRight - blockedRight);

        const midLeft = normalizeAngle(curr.theta - freeLeft / 2);
        const midRight = normalizeAngle(curr.theta + freeRight / 2);
        const demandLeft = radialPairAngularDemand(prev, curr, midLeft, ellipseAspect);
        const demandRight = radialPairAngularDemand(curr, next, midRight, ellipseAspect);
        const demandSum = demandLeft + demandRight;
        if (demandSum <= 1e-6) continue;

        const targetLeft = (freeLeft + freeRight) * (demandLeft / demandSum);
        let step = (targetLeft - freeLeft) * 0.48;
        const maxNeg = -(Math.max(0, freeLeft - minAngularGap) * 0.45);
        const maxPos = Math.max(0, freeRight - minAngularGap) * 0.45;
        step = Math.max(maxNeg, Math.min(maxPos, step));
        deltas[i] = step;
      }

      for (let i = 0; i < m; i += 1) {
        ring1[i]!.theta = normalizeAngle(ring1[i]!.theta + deltas[i]!);
      }
      ring1.sort((a, b) => a.theta - b.theta);
    }
  } else if (ring1 && ring1.length === 2) {
    // 2 分支对称树经 d3.tree 映射后会落到 θ = 0 / π（水平直线）；
    // 在底部扇区净角充足时将两支对称下倾，保留父节点居中并形成二维放射扇面
    const a = ring1[0]!;
    const b = ring1[1]!;
    if (Math.abs(Math.sin(a.theta)) < 0.25 && Math.abs(Math.sin(b.theta)) < 0.25) {
      const rightNode = Math.cos(a.theta) >= 0 ? a : Math.cos(b.theta) >= 0 ? b : null;
      const leftNode = Math.cos(a.theta) < 0 ? a : Math.cos(b.theta) < 0 ? b : null;
      if (rightNode && leftNode && rightNode !== leftNode) {
        const rightSpan = subtreeSpanById.get(rightNode.id);
        const leftSpan = subtreeSpanById.get(leftNode.id);
        const rightBottomExtent = rightSpan ? Math.max(0, rightSpan.maxX - rightNode.rawX) : 0;
        const leftBottomExtent = leftSpan ? Math.max(0, leftNode.rawX - leftSpan.minX) : 0;
        const rawBottomGap =
          positiveAngleDiff(rightNode.theta, leftNode.theta) - rightBottomExtent - leftBottomExtent;
        const tilt = Math.min(
          RADIAL_TWO_BRANCH_TILT,
          Math.max(0, (rawBottomGap - RADIAL_TWO_BRANCH_MIN_BOTTOM_GAP) / 2),
        );
        if (tilt > 0.02) {
          const branchSignById = new Map<string, 1 | -1>([
            [rightNode.id, 1],
            [leftNode.id, -1],
          ]);
          const resolveBranchSign = (node: RadialPlacement): 1 | -1 | 0 => {
            let cursor: RadialPlacement | undefined = node;
            const guard = new Set<string>();
            while (cursor && cursor.depth >= 1 && !guard.has(cursor.id)) {
              guard.add(cursor.id);
              const hit = branchSignById.get(cursor.id);
              if (hit) return hit;
              cursor = cursor.parentId ? placementById.get(cursor.parentId) : undefined;
            }
            return 0;
          };
          for (const item of placements) {
            if (item.depth === 0) continue;
            const sign = resolveBranchSign(item);
            if (sign !== 0) {
              item.theta = normalizeAngle(item.theta + sign * tilt);
            }
          }
        }
      }
    }
  }

  // 2b) 第 2 层及更外层：仅在各自父节点原本的同级扇区跨度内做矩形切向重分配，绝不跨分支拉扯到远端空弧
  for (let depth = 2; depth <= maxDepth; depth += 1) {
    const ring = rings.get(depth);
    if (!ring || ring.length < 3) continue;
    const byParent = new Map<string, RadialPlacement[]>();
    for (const item of ring) {
      if (!item.parentId) continue;
      const group = byParent.get(item.parentId);
      if (group) group.push(item);
      else byParent.set(item.parentId, [item]);
    }
    for (const group of byParent.values()) {
      if (group.length < 3) continue;
      const parent = placementById.get(group[0]!.parentId!);
      if (!parent) continue;
      // 按相对父节点角度的有符号偏移排序，稳健处理跨 0/2π 缝合线
      const ordered = group
        .map((item) => ({ item, offset: signedAngleDiff(parent.theta, item.theta) }))
        .sort((a, b) => a.offset - b.offset);
      const minOff = ordered[0]!.offset;
      const maxOff = ordered[ordered.length - 1]!.offset;
      const span = maxOff - minOff;
      if (span <= minAngularGap * (ordered.length - 1)) continue;

      for (let pass = 0; pass < 3; pass += 1) {
        const demands: number[] = [];
        let totalDemand = 0;
        for (let i = 0; i < ordered.length - 1; i += 1) {
          const a = ordered[i]!;
          const b = ordered[i + 1]!;
          const midTheta = normalizeAngle(parent.theta + (a.offset + b.offset) / 2);
          const dem = radialPairAngularDemand(a.item, b.item, midTheta, ellipseAspect);
          demands.push(dem);
          totalDemand += dem;
        }
        if (totalDemand <= 1e-6) break;
        let acc = minOff;
        for (let i = 1; i < ordered.length - 1; i += 1) {
          acc += span * (demands[i - 1]! / totalDemand);
          // 柔和插值保持中间节点稳定性
          ordered[i]!.offset = ordered[i]!.offset * 0.4 + acc * 0.6;
        }
      }

      for (const entry of ordered) {
        entry.item.theta = normalizeAngle(parent.theta + entry.offset);
      }
    }
    ring.sort((a, b) => a.theta - b.theta);
  }

  // 第 1 层：逐层计算精确最小无碰撞椭圆半径 r_d
  const maxWidthByDepth = new Map<number, number>();
  const maxHeightByDepth = new Map<number, number>();
  for (let depth = 0; depth <= maxDepth; depth += 1) {
    const ring = rings.get(depth) ?? [];
    let maxW = CARD_WIDTH;
    let maxH = CARD_HEIGHT;
    for (const item of ring) {
      if (item.width > maxW) maxW = item.width;
      if (item.height > maxH) maxH = item.height;
    }
    maxWidthByDepth.set(depth, maxW);
    maxHeightByDepth.set(depth, maxH);
  }

  const radiusByDepth = new Map<number, number>([[0, 0]]);
  for (let depth = 1; depth <= maxDepth; depth += 1) {
    const prevR = radiusByDepth.get(depth - 1) ?? 0;
    const prevW = maxWidthByDepth.get(depth - 1) ?? CARD_WIDTH;
    const prevH = maxHeightByDepth.get(depth - 1) ?? CARD_HEIGHT;
    const curW = maxWidthByDepth.get(depth) ?? CARD_WIDTH;
    const curH = maxHeightByDepth.get(depth) ?? CARD_HEIGHT;

    const radialStepY = (prevH + curH) / 2 + RADIAL_RING_CLEARANCE;
    const radialStepX = ((prevW + curW) / 2 + RADIAL_RING_CLEARANCE) / ellipseAspect;
    let r = prevR + Math.max(RADIAL_RING_MIN_STEP, radialStepY, radialStepX);

    // 校验同环近邻卡片在椭圆投影上的精确最小清障半径（环已按 theta 升序排列，超大图仅检查前后窗口 k=18 达真 O(N)）
    const ring = rings.get(depth) ?? [];
    if (ring.length <= 36) {
      for (let i = 0; i < ring.length; i += 1) {
        const a = ring[i]!;
        for (let j = i + 1; j < ring.length; j += 1) {
          const b = ring[j]!;
          const gap = a.parentId === b.parentId ? RADIAL_SIBLING_GAP : RADIAL_SIBLING_GAP + 8;
          const needed = radialPairMinRadius(a, b, ellipseAspect, gap);
          if (needed > r) r = needed;
        }
      }
    } else {
      const WINDOW_K = 18;
      const nRing = ring.length;
      for (let i = 0; i < nRing; i += 1) {
        const a = ring[i]!;
        for (let step = 1; step <= WINDOW_K; step += 1) {
          const b = ring[(i + step) % nRing]!;
          const gap = a.parentId === b.parentId ? RADIAL_SIBLING_GAP : RADIAL_SIBLING_GAP + 8;
          const needed = radialPairMinRadius(a, b, ellipseAspect, gap);
          if (needed > r) r = needed;
        }
      }
    }
    radiusByDepth.set(depth, r);
  }

  // 极坐标（椭圆）→ 笛卡尔中心坐标
  for (const item of placements) {
    const r = radiusByDepth.get(item.depth) ?? 0;
    item.cx = item.depth === 0 ? 0 : ellipseAspect * r * Math.cos(item.theta);
    item.cy = item.depth === 0 ? 0 : r * Math.sin(item.theta);
  }

  // 第 3 层：确定性 AABB 碰撞消解兜底（大画布采用 X 轴 Sweep-and-Prune 剪枝，消除 O(N^2) 全对扫描）
  const resolveCollisionPair = (i: number, j: number): boolean => {
    const a = placements[i]!;
    const b = placements[j]!;
    const dx = b.cx - a.cx;
    const dy = b.cy - a.cy;
    const overlapX = (a.width + b.width) / 2 + RADIAL_COLLISION_GAP - Math.abs(dx);
    const overlapY = (a.height + b.height) / 2 + RADIAL_COLLISION_GAP - Math.abs(dy);
    if (overlapX <= 0.25 || overlapY <= 0.25) return false;

    if (a.depth !== b.depth) {
      const outer = b.depth > a.depth ? b : a;
      const inner = b.depth > a.depth ? a : b;
      const relX = outer.cx - inner.cx;
      const relY = outer.cy - inner.cy;
      const rayLen = Math.hypot(outer.cx, outer.cy);
      const ux = rayLen > 1e-4 ? outer.cx / rayLen : Math.cos(outer.theta);
      const uy = rayLen > 1e-4 ? outer.cy / rayLen : Math.sin(outer.theta);
      const tByX =
        Math.abs(ux) > 0.18 && (relX === 0 || relX * ux > 0)
          ? overlapX / Math.abs(ux)
          : Number.POSITIVE_INFINITY;
      const tByY =
        Math.abs(uy) > 0.18 && (relY === 0 || relY * uy > 0)
          ? overlapY / Math.abs(uy)
          : Number.POSITIVE_INFINITY;
      const radialPush = Math.min(tByX, tByY);
      const minAxisPush = Math.min(overlapX, overlapY);
      if (Number.isFinite(radialPush) && radialPush <= minAxisPush * 2.2) {
        outer.cx += ux * radialPush;
        outer.cy += uy * radialPush;
      } else if (overlapX < overlapY) {
        const signX = relX === 0 ? (ux >= 0 ? 1 : -1) : Math.sign(relX);
        outer.cx += signX * overlapX;
      } else {
        const signY = relY === 0 ? (uy >= 0 ? 1 : -1) : Math.sign(relY);
        outer.cy += signY * overlapY;
      }
      return true;
    }

    if (overlapX < overlapY) {
      const signX = dx === 0 ? (j > i ? 1 : -1) : Math.sign(dx);
      const half = overlapX / 2;
      a.cx -= signX * half;
      b.cx += signX * half;
    } else {
      const signY = dy === 0 ? (j > i ? 1 : -1) : Math.sign(dy);
      const half = overlapY / 2;
      a.cy -= signY * half;
      b.cy += signY * half;
    }
    return true;
  };

  const useSweepAndPrune = placements.length >= 120;
  let maxCardSpanX = CARD_WIDTH + RADIAL_COLLISION_GAP;
  const order: number[] = useSweepAndPrune
    ? Array.from({ length: placements.length }, (_, idx) => idx)
    : [];
  if (useSweepAndPrune) {
    let maxW = CARD_WIDTH;
    for (let idx = 0; idx < placements.length; idx += 1) {
      const w = placements[idx]!.width;
      if (w > maxW) maxW = w;
    }
    maxCardSpanX = maxW + RADIAL_COLLISION_GAP;
    order.sort((ia, ib) => placements[ia]!.cx - placements[ib]!.cx);
  }

  for (let iter = 0; iter < RADIAL_COLLISION_MAX_ITERS; iter += 1) {
    let anyOverlap = false;
    if (!useSweepAndPrune) {
      for (let i = 0; i < placements.length; i += 1) {
        for (let j = i + 1; j < placements.length; j += 1) {
          if (resolveCollisionPair(i, j)) anyOverlap = true;
        }
      }
    } else {
      if (iter > 0) {
        for (let k = 1; k < order.length; k += 1) {
          const curIdx = order[k]!;
          const curCx = placements[curIdx]!.cx;
          let p = k - 1;
          while (p >= 0 && placements[order[p]!]!.cx > curCx) {
            order[p + 1] = order[p]!;
            p -= 1;
          }
          order[p + 1] = curIdx;
        }
      }
      for (let oi = 0; oi < order.length; oi += 1) {
        const i = order[oi]!;
        const startCx = placements[i]!.cx;
        for (let oj = oi + 1; oj < order.length; oj += 1) {
          const j = order[oj]!;
          if (placements[j]!.cx - startCx >= maxCardSpanX) break;
          const lo = i < j ? i : j;
          const hi = i < j ? j : i;
          if (resolveCollisionPair(lo, hi)) anyOverlap = true;
        }
      }
    }
    if (!anyOverlap) break;
  }

  const coords = new Map<string, Point2D>();
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;

  for (const item of placements) {
    const leftX = item.cx - item.width / 2;
    const topY = item.cy - item.height / 2;
    coords.set(item.id, { x: leftX, y: topY });
    if (leftX < minX) minX = leftX;
    if (leftX + item.width > maxX) maxX = leftX + item.width;
    if (topY < minY) minY = topY;
    if (topY + item.height > maxY) maxY = topY + item.height;
  }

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

function packForestRows(
  projections: readonly LocalTreeProjection[],
  gapX: number,
  gapY: number,
  targetAspect: number,
): Map<string, Point2D> {
  let totalArea = 0;
  let maxTreeWidth = 0;
  let totalHeight = 0;
  const dims = projections.map((proj) => {
    const width = Math.max(CARD_WIDTH, proj.maxX - proj.minX);
    const height = Math.max(CARD_HEIGHT, proj.maxY - proj.minY);
    totalArea += (width + gapX) * (height + gapY);
    totalHeight += height;
    if (width > maxTreeWidth) maxTreeWidth = width;
    return { proj, width, height };
  });
  const singleColHeight = totalHeight + gapY * Math.max(0, dims.length - 1);
  const firstPairWidth =
    dims.length >= 2 ? dims[0]!.width + gapX + dims[1]!.width : maxTreeWidth;
  // 若多根子树单列竖排高远大于宽（如 3 张独立根卡片），确保至少允许两列并排以防退化为细长单列
  const avoidSingleColumnWidth =
    projections.length >= 3 && maxTreeWidth < singleColHeight * 0.6
      ? Math.min(firstPairWidth, singleColHeight * targetAspect)
      : 0;
  const targetRowWidth = Math.max(
    maxTreeWidth,
    Math.sqrt(totalArea * targetAspect),
    avoidSingleColumnWidth,
  );

  interface PackedRow {
    items: Array<{ proj: LocalTreeProjection; width: number; height: number; relX: number }>;
    width: number;
    height: number;
  }
  const rows: PackedRow[] = [];
  let currentRow: PackedRow = { items: [], width: 0, height: 0 };

  for (const dim of dims) {
    const nextWidth =
      currentRow.items.length === 0 ? dim.width : currentRow.width + gapX + dim.width;
    if (currentRow.items.length > 0 && nextWidth > targetRowWidth) {
      rows.push(currentRow);
      currentRow = {
        items: [{ ...dim, relX: 0 }],
        width: dim.width,
        height: dim.height,
      };
    } else {
      const relX = currentRow.items.length === 0 ? 0 : currentRow.width + gapX;
      currentRow.items.push({ ...dim, relX });
      currentRow.width = nextWidth;
      if (dim.height > currentRow.height) currentRow.height = dim.height;
    }
  }
  if (currentRow.items.length > 0) {
    rows.push(currentRow);
  }

  const merged = new Map<string, Point2D>();
  const firstProj = rows[0]?.items[0]?.proj;
  const row0MinX = firstProj?.minX ?? 0;
  const row0CenterX = row0MinX + (rows[0]?.width ?? 0) / 2;
  let cursorTopY = firstProj?.minY ?? 0;

  for (let r = 0; r < rows.length; r += 1) {
    const row = rows[r]!;
    // 第 0 行锚定首棵树原点不动；后续行相对第 0 行水平居中，避免多根森林退化为单行/单列直线
    const rowStartX = r === 0 ? row0MinX : row0CenterX - row.width / 2;
    for (const item of row.items) {
      const shiftX = rowStartX + item.relX - item.proj.minX;
      const shiftY = cursorTopY - item.proj.minY;
      for (const [id, pt] of item.proj.coords.entries()) {
        merged.set(id, {
          x: roundCoord(pt.x + shiftX),
          y: roundCoord(pt.y + shiftY),
        });
      }
    }
    cursorTopY += row.height + gapY;
  }

  return merged;
}

function packRadialForestProjections(
  projections: readonly LocalTreeProjection[],
  treeGap: number,
): Map<string, Point2D> {
  if (projections.length <= 2) {
    return packForestProjections(projections, treeGap);
  }
  return packForestRows(projections, treeGap, treeGap, RADIAL_FOREST_TARGET_ASPECT);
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
      ? projections.length >= 3
        ? packForestRows(
            projections,
            FOREST_TREE_GAP,
            FOREST_HORIZONTAL_V_GAP,
            FOREST_GRID_TARGET_ASPECT,
          )
        : packHorizontalForestProjections(projections, FOREST_HORIZONTAL_V_GAP)
      : mode === 'radial'
        ? packRadialForestProjections(projections, FOREST_RADIAL_GAP)
        : projections.length >= 4
          ? packForestRows(
              projections,
              FOREST_TREE_GAP,
              FOREST_HORIZONTAL_V_GAP,
              FOREST_GRID_TARGET_ASPECT,
            )
          : packForestProjections(projections, FOREST_TREE_GAP);
  return { autoCoords, parentById };
}

const PIN_AVOIDANCE_MAX_PASSES = 12;
const PIN_AVOIDANCE_MAX_SLIDE_HOPS = 12;
const PIN_OVERLAP_EPS = 0.5;
const PIN_PENALTY_WEIGHT = 1e9;
const SETTLED_PENALTY_WEIGHT = 1e6;
const PARENT_INVERSION_PENALTY = 5e5;
const UNPINNED_PENALTY_WEIGHT = 1e4;
const SIBLING_CLEARANCE_MAX_PASSES = 4;

/**
 * 保证同父节点的兄弟卡片在弹性入场与布局切换过渡帧（含首帧）内不互相遮挡正文：
 * - 仅对目标包围盒本身已无重叠的同父兄弟生效（折叠收拢进父节点、已重合目标均跳过）；
 * - 严格保持 fixedIds（pinnedIds / draggingId）内的固定卡片坐标不变；
 * - 无冲突时直接返回原 positions 对象引用（零额外分配）。
 */
export function resolveSiblingSpringClearance(
  nodes: readonly ThinkingNode[],
  positions: Record<string, Point2D>,
  targets: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  mode: LayoutMode,
  fixedIds?: ReadonlySet<string>,
): Record<string, Point2D> {
  if (mode === 'radial' || nodes.length < 2) return positions;
  const gap = mode === 'horizontal' ? HORIZONTAL_V_GAP : VERTICAL_H_GAP;

  const byParent = new Map<string, ThinkingNode[]>();
  for (const node of nodes) {
    if (!node.parent_id) continue;
    if (!positions[node.id] || !targets[node.id]) continue;
    const bucket = byParent.get(node.parent_id);
    if (bucket) bucket.push(node);
    else byParent.set(node.parent_id, [node]);
  }
  if (byParent.size === 0) return positions;

  let next: Record<string, Point2D> | null = null;
  const readPos = (id: string): Point2D => (next ? next[id]! : positions[id]!);
  const writePos = (id: string, pt: Point2D): void => {
    if (!next) next = { ...positions };
    next[id] = pt;
  };

  for (const group of byParent.values()) {
    if (group.length < 2) continue;
    const sorted = [...group].sort((a, b) => {
      const ta = targets[a.id]!;
      const tb = targets[b.id]!;
      return mode === 'horizontal'
        ? ta.y - tb.y || ta.x - tb.x || a.id.localeCompare(b.id)
        : ta.x - tb.x || ta.y - tb.y || a.id.localeCompare(b.id);
    });

    for (let pass = 0; pass < SIBLING_CLEARANCE_MAX_PASSES; pass += 1) {
      let moved = false;
      for (let i = 0; i < sorted.length - 1; i += 1) {
        const a = sorted[i]!;
        const b = sorted[i + 1]!;
        const aW = clampMeasuredWidth(measuredSizes?.[a.id]);
        const aH = clampMeasuredHeight(measuredSizes?.[a.id]);
        const bW = clampMeasuredWidth(measuredSizes?.[b.id]);
        const bH = clampMeasuredHeight(measuredSizes?.[b.id]);
        const ta = targets[a.id]!;
        const tb = targets[b.id]!;
        const aFixed = Boolean(fixedIds?.has(a.id));
        const bFixed = Boolean(fixedIds?.has(b.id));
        if (aFixed && bFixed) continue;

        if (mode === 'vertical') {
          if (tb.x - (ta.x + aW) < gap - PIN_OVERLAP_EPS) continue;
          const pa = readPos(a.id);
          const pb = readPos(b.id);
          const overlapY = Math.min(pa.y + aH, pb.y + bH) - Math.max(pa.y, pb.y);
          if (overlapY <= PIN_OVERLAP_EPS) continue;
          const needed = pa.x + aW + gap - pb.x;
          if (needed <= PIN_OVERLAP_EPS) continue;
          if (aFixed) {
            writePos(b.id, { x: roundCoord(pb.x + needed), y: pb.y });
          } else if (bFixed) {
            writePos(a.id, { x: roundCoord(pa.x - needed), y: pa.y });
          } else {
            const half = needed / 2;
            writePos(a.id, { x: roundCoord(pa.x - half), y: pa.y });
            writePos(b.id, { x: roundCoord(pb.x + half), y: pb.y });
          }
          moved = true;
        } else {
          if (tb.y - (ta.y + aH) < gap - PIN_OVERLAP_EPS) continue;
          const pa = readPos(a.id);
          const pb = readPos(b.id);
          const overlapX = Math.min(pa.x + aW, pb.x + bW) - Math.max(pa.x, pb.x);
          if (overlapX <= PIN_OVERLAP_EPS) continue;
          const needed = pa.y + aH + gap - pb.y;
          if (needed <= PIN_OVERLAP_EPS) continue;
          if (aFixed) {
            writePos(b.id, { x: pb.x, y: roundCoord(pb.y + needed) });
          } else if (bFixed) {
            writePos(a.id, { x: pa.x, y: roundCoord(pa.y - needed) });
          } else {
            const half = needed / 2;
            writePos(a.id, { x: pa.x, y: roundCoord(pa.y - half) });
            writePos(b.id, { x: pb.x, y: roundCoord(pb.y + half) });
          }
          moved = true;
        }
      }
      if (!moved) break;
    }
  }

  return next ?? positions;
}

type EscapeDirection = 'left' | 'right' | 'up' | 'down';

interface AvoidRect {
  id: string;
  parentId: string | null;
  x: number;
  y: number;
  origX: number;
  origY: number;
  w: number;
  h: number;
  pinned: boolean;
}

function getPinAvoidanceGap(mode: LayoutMode): number {
  if (mode === 'radial') return RADIAL_COLLISION_GAP;
  if (mode === 'horizontal') return HORIZONTAL_V_GAP;
  return VERTICAL_H_GAP;
}

function overlapAreaWithGap(
  ax: number,
  ay: number,
  aw: number,
  ah: number,
  b: AvoidRect,
  gap: number,
): number {
  const ox = Math.min(ax + aw, b.x + b.w) + gap - Math.max(ax, b.x);
  if (ox <= PIN_OVERLAP_EPS) return 0;
  const oy = Math.min(ay + ah, b.y + b.h) + gap - Math.max(ay, b.y);
  if (oy <= PIN_OVERLAP_EPS) return 0;
  return ox * oy;
}

function slidePastBlockers(
  startX: number,
  startY: number,
  target: AvoidRect,
  dir: EscapeDirection,
  blockers: readonly AvoidRect[],
  gap: number,
): Point2D {
  let x = startX;
  let y = startY;
  for (let hop = 0; hop < PIN_AVOIDANCE_MAX_SLIDE_HOPS; hop += 1) {
    let nextCoord: number | null = null;
    for (const blocker of blockers) {
      if (blocker.id === target.id) continue;
      if (overlapAreaWithGap(x, y, target.w, target.h, blocker, gap) <= 0) continue;
      if (dir === 'left') {
        const edge = blocker.x - gap - target.w;
        if (nextCoord === null || edge < nextCoord) nextCoord = edge;
      } else if (dir === 'right') {
        const edge = blocker.x + blocker.w + gap;
        if (nextCoord === null || edge > nextCoord) nextCoord = edge;
      } else if (dir === 'up') {
        const edge = blocker.y - gap - target.h;
        if (nextCoord === null || edge < nextCoord) nextCoord = edge;
      } else {
        const edge = blocker.y + blocker.h + gap;
        if (nextCoord === null || edge > nextCoord) nextCoord = edge;
      }
    }
    if (nextCoord === null) break;
    if (dir === 'left' || dir === 'right') x = nextCoord;
    else y = nextCoord;
  }
  return { x: roundCoord(x), y: roundCoord(y) };
}

function scoreEscapeCandidate(
  cand: Point2D,
  target: AvoidRect,
  rects: readonly AvoidRect[],
  rectById: ReadonlyMap<string, AvoidRect>,
  settledIds: ReadonlySet<string>,
  mode: LayoutMode,
  gap: number,
): number {
  let penalty = 0;
  for (const other of rects) {
    if (other.id === target.id) continue;
    const area = overlapAreaWithGap(cand.x, cand.y, target.w, target.h, other, gap);
    if (area <= 0) continue;
    if (other.pinned) {
      penalty += PIN_PENALTY_WEIGHT + area * 100;
    } else if (settledIds.has(other.id)) {
      penalty += SETTLED_PENALTY_WEIGHT + area * 10;
    } else {
      penalty += UNPINNED_PENALTY_WEIGHT + area;
    }
  }
  const dx = cand.x - target.origX;
  const dy = cand.y - target.origY;
  const parentRect = target.parentId ? rectById.get(target.parentId) : undefined;
  let dist = Math.hypot(dx, dy);
  if (mode === 'vertical') {
    dist = Math.abs(dx) + Math.abs(dy) * 1.8;
    if (parentRect && cand.y < parentRect.y + parentRect.h) {
      dist += PARENT_INVERSION_PENALTY;
    }
  } else if (mode === 'horizontal') {
    dist = Math.abs(dy) + Math.abs(dx) * 1.8;
    if (parentRect && cand.x < parentRect.x + parentRect.w) {
      dist += PARENT_INVERSION_PENALTY;
    }
  }
  return penalty + dist;
}

function pickBestEscapePosition(
  target: AvoidRect,
  obs: AvoidRect,
  rects: readonly AvoidRect[],
  blockers: readonly AvoidRect[],
  rectById: ReadonlyMap<string, AvoidRect>,
  settledIds: ReadonlySet<string>,
  mode: LayoutMode,
  gap: number,
): Point2D {
  const seeds: ReadonlyArray<{ dir: EscapeDirection; x: number; y: number }> = [
    { dir: 'left', x: obs.x - gap - target.w, y: target.y },
    { dir: 'right', x: obs.x + obs.w + gap, y: target.y },
    { dir: 'up', x: target.x, y: obs.y - gap - target.h },
    { dir: 'down', x: target.x, y: obs.y + obs.h + gap },
  ];
  let best = { x: target.x, y: target.y };
  let bestScore = Number.POSITIVE_INFINITY;
  for (const seed of seeds) {
    const slid = slidePastBlockers(seed.x, seed.y, target, seed.dir, blockers, gap);
    const score = scoreEscapeCandidate(slid, target, rects, rectById, settledIds, mode, gap);
    const isBetter =
      score < bestScore - 1e-6 ||
      (Math.abs(score - bestScore) <= 1e-6 &&
        (slid.x < best.x || (slid.x === best.x && slid.y < best.y)));
    if (isBetter) {
      bestScore = score;
      best = slid;
    }
  }
  return best;
}

/**
 * 保持已锁定节点绝对坐标严格不变（dx=0, dy=0），将与其包围盒重叠的未锁定节点
 * 沿当前布局的主 sibling 轴优先避让，并级联消解被推开的未锁定节点引发的次生重叠。
 */
function resolvePinnedCollisions(
  nodes: readonly ThinkingNode[],
  resolved: Record<string, Point2D>,
  parentById: ReadonlyMap<string, string | null>,
  pinnedPositions: PinnedPositionMap,
  shiftedByPinIds: ReadonlySet<string>,
  measuredSizes: Record<string, NodeSize> | undefined,
  mode: LayoutMode,
): Record<string, Point2D> {
  const gap = getPinAvoidanceGap(mode);
  const rects: AvoidRect[] = [];
  const pinnedRects: AvoidRect[] = [];
  const unpinnedRects: AvoidRect[] = [];
  const rectById = new Map<string, AvoidRect>();

  for (const node of nodes) {
    const pt = resolved[node.id] ?? { x: 0, y: 0 };
    const rect: AvoidRect = {
      id: node.id,
      parentId: parentById.get(node.id) ?? null,
      x: pt.x,
      y: pt.y,
      origX: pt.x,
      origY: pt.y,
      w: clampMeasuredWidth(measuredSizes?.[node.id]),
      h: clampMeasuredHeight(measuredSizes?.[node.id]),
      pinned: Boolean(pinnedPositions[node.id]),
    };
    rects.push(rect);
    rectById.set(rect.id, rect);
    if (rect.pinned) pinnedRects.push(rect);
    else unpinnedRects.push(rect);
  }

  if (pinnedRects.length === 0 || unpinnedRects.length === 0) return resolved;

  const hasInitialConflict = unpinnedRects.some((u) => {
    if (pinnedRects.some((p) => overlapAreaWithGap(u.x, u.y, u.w, u.h, p, gap) > 0)) return true;
    if (!shiftedByPinIds.has(u.id)) return false;
    return unpinnedRects.some(
      (other) =>
        other.id !== u.id &&
        !shiftedByPinIds.has(other.id) &&
        overlapAreaWithGap(u.x, u.y, u.w, u.h, other, gap) > 0,
    );
  });
  if (!hasInitialConflict) return resolved;

  unpinnedRects.sort((a, b) => {
    if (mode === 'horizontal') {
      return a.origY - b.origY || a.origX - b.origX || a.id.localeCompare(b.id);
    }
    return a.origX - b.origX || a.origY - b.origY || a.id.localeCompare(b.id);
  });

  const settledIds = new Set<string>();
  const rankOrder = new Map<string, number>();
  unpinnedRects.forEach((rect, idx) => rankOrder.set(rect.id, idx));

  const findObstacle = (target: AvoidRect, requireHigherRank: boolean): AvoidRect | null => {
    for (const p of pinnedRects) {
      if (overlapAreaWithGap(target.x, target.y, target.w, target.h, p, gap) > 0) return p;
    }
    if (settledIds.size > 0) {
      const targetSettled = settledIds.has(target.id);
      const targetRank = rankOrder.get(target.id) ?? 0;
      for (const other of unpinnedRects) {
        if (other.id === target.id || !settledIds.has(other.id)) continue;
        if (requireHigherRank && targetSettled && (rankOrder.get(other.id) ?? 0) >= targetRank) {
          continue;
        }
        if (overlapAreaWithGap(target.x, target.y, target.w, target.h, other, gap) > 0) {
          return other;
        }
      }
    }
    if (shiftedByPinIds.has(target.id)) {
      for (const other of unpinnedRects) {
        if (other.id === target.id || shiftedByPinIds.has(other.id) || settledIds.has(other.id)) {
          continue;
        }
        if (overlapAreaWithGap(target.x, target.y, target.w, target.h, other, gap) > 0) {
          return other;
        }
      }
    }
    return null;
  };

  for (let pass = 0; pass < PIN_AVOIDANCE_MAX_PASSES; pass += 1) {
    let anyMoved = false;
    for (const u of unpinnedRects) {
      const obs = findObstacle(u, pass > 0);
      if (!obs) continue;
      const blockers = rects.filter((r) => r.pinned || (r.id !== u.id && settledIds.has(r.id)));
      const next = pickBestEscapePosition(u, obs, rects, blockers, rectById, settledIds, mode, gap);
      if (Math.abs(next.x - u.x) > 0.05 || Math.abs(next.y - u.y) > 0.05) {
        u.x = next.x;
        u.y = next.y;
        anyMoved = true;
      }
      settledIds.add(u.id);
    }
    if (!anyMoved) break;
  }

  const nextResolved: Record<string, Point2D> = { ...resolved };
  for (const u of unpinnedRects) {
    if (Math.abs(u.x - u.origX) > 0.05 || Math.abs(u.y - u.origY) > 0.05) {
      nextResolved[u.id] = { x: u.x, y: u.y };
    }
  }
  return nextResolved;
}

/**
 * 将用户手动锚定的 pinnedPositions 与其未锁定子节点的跟随偏移以 O(N) 叠加到自动森林布局之上，
 * 并在存在锁定卡冲突时让未锁定节点避让锁定卡包围盒，确保锁定卡零回弹且新卡可读。
 */
export function applyPinnedPositions(
  nodes: readonly ThinkingNode[],
  forest: AutoForestLayout,
  pinnedPositions: PinnedPositionMap,
  measuredSizes?: Record<string, NodeSize>,
  mode: LayoutMode = 'vertical',
): Record<string, Point2D> {
  if (!nodes.length) return {};
  const { autoCoords, parentById } = forest;
  const resolved: Record<string, Point2D> = {};
  const shiftedByPinIds = new Set<string>();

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
    if (Math.abs(parentShift.x) > 0.05 || Math.abs(parentShift.y) > 0.05) {
      shiftedByPinIds.add(node.id);
    }
    resolved[node.id] = {
      x: Math.round((autoPos.x + parentShift.x) * 10) / 10,
      y: Math.round((autoPos.y + parentShift.y) * 10) / 10,
    };
  }

  return resolvePinnedCollisions(
    nodes,
    resolved,
    parentById,
    pinnedPositions,
    shiftedByPinIds,
    measuredSizes,
    mode,
  );
}

export const LAYOUT_MODE_STORAGE_KEY = 'pensieve-tg-layout-mode-v1';
const PIN_LAYOUT_SCOPE_STORAGE_PREFIX = 'pensieve-tg-pin-layout-v1:';
const PIN_POSITIONS_STORAGE_PREFIX = 'pensieve-tg-pinned-positions-v1:';
const ALL_LAYOUT_MODES: readonly LayoutMode[] = ['vertical', 'horizontal', 'radial'];

export type PinnedPositionsByLayout = Record<LayoutMode, PinnedPositionMap>;

/** 读取用户持久化的图谱生长方向偏好（无存储环境回退 vertical）。 */
export function readStoredLayoutMode(): LayoutMode {
  if (typeof window === 'undefined') return 'vertical';
  try {
    const raw = window.localStorage.getItem(LAYOUT_MODE_STORAGE_KEY);
    if (raw === 'vertical' || raw === 'horizontal' || raw === 'radial') {
      return raw;
    }
  } catch {
    // 无痕或沙盒存储不可用时回退默认纵向
  }
  return 'vertical';
}

/** 持久化图谱生长方向偏好。 */
export function writeStoredLayoutMode(mode: LayoutMode): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(LAYOUT_MODE_STORAGE_KEY, mode);
  } catch {
    // 忽略存储配额异常
  }
}

/** 读取指定作用域最近一次持久化后端 pinned 坐标所属的布局方向。 */
export function readStoredPinLayoutScope(scopeId: string | null | undefined): LayoutMode | null {
  if (typeof window === 'undefined' || !scopeId) return null;
  try {
    const raw = window.localStorage.getItem(`${PIN_LAYOUT_SCOPE_STORAGE_PREFIX}${scopeId}`);
    if (raw === 'vertical' || raw === 'horizontal' || raw === 'radial') {
      return raw;
    }
  } catch {
    // 忽略存储异常
  }
  return null;
}

/** 记录指定作用域当前持久化后端 pinned 坐标所属的布局方向。 */
export function writeStoredPinLayoutScope(
  scopeId: string | null | undefined,
  mode: LayoutMode,
): void {
  if (typeof window === 'undefined' || !scopeId) return;
  try {
    window.localStorage.setItem(`${PIN_LAYOUT_SCOPE_STORAGE_PREFIX}${scopeId}`, mode);
  } catch {
    // 忽略存储配额异常
  }
}

function sanitizeStoredPinBucket(rawBucket: unknown): PinnedPositionMap {
  if (!rawBucket || typeof rawBucket !== 'object' || Array.isArray(rawBucket)) {
    return {};
  }
  const clean: PinnedPositionMap = {};
  for (const [nodeId, rawPoint] of Object.entries(rawBucket as Record<string, unknown>)) {
    if (!nodeId || !rawPoint || typeof rawPoint !== 'object' || Array.isArray(rawPoint)) {
      continue;
    }
    const pointRecord = rawPoint as Record<string, unknown>;
    const x = pointRecord.x;
    const y = pointRecord.y;
    if (
      typeof x === 'number' &&
      Number.isFinite(x) &&
      typeof y === 'number' &&
      Number.isFinite(y)
    ) {
      clean[nodeId] = {
        x: Math.round(x * 10) / 10,
        y: Math.round(y * 10) / 10,
      };
    }
  }
  return clean;
}

/** 读取指定作用域在 localStorage 持久化的跨布局锚定坐标映射（缺失或损坏返回 null）。 */
export function readStoredPinnedPositionsByLayout(
  scopeId: string | null | undefined,
): PinnedPositionsByLayout | null {
  if (typeof window === 'undefined' || !scopeId) return null;
  try {
    const raw = window.localStorage.getItem(`${PIN_POSITIONS_STORAGE_PREFIX}${scopeId}`);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return null;
    }
    const record = parsed as Record<string, unknown>;
    return {
      vertical: sanitizeStoredPinBucket(record.vertical),
      horizontal: sanitizeStoredPinBucket(record.horizontal),
      radial: sanitizeStoredPinBucket(record.radial),
    };
  } catch {
    return null;
  }
}

/** 将指定作用域的跨布局锚定坐标映射持久化到 localStorage（含显式清空后的空对象）。 */
export function writeStoredPinnedPositionsByLayout(
  scopeId: string | null | undefined,
  byLayout: PinnedPositionsByLayout,
): void {
  if (typeof window === 'undefined' || !scopeId) return;
  try {
    window.localStorage.setItem(
      `${PIN_POSITIONS_STORAGE_PREFIX}${scopeId}`,
      JSON.stringify({
        vertical: byLayout.vertical,
        horizontal: byLayout.horizontal,
        radial: byLayout.radial,
      }),
    );
  } catch {
    // 忽略存储配额异常
  }
}

/** 清除指定作用域的本地锚定坐标覆盖（用于整图清空或检查点回退）。 */
export function clearStoredPinnedPositionsByLayout(scopeId: string | null | undefined): void {
  if (typeof window === 'undefined' || !scopeId) return;
  try {
    window.localStorage.removeItem(`${PIN_POSITIONS_STORAGE_PREFIX}${scopeId}`);
  } catch {
    // 忽略存储异常
  }
}

/** 结合本地持久化的跨布局坐标与服务端快照，恢复页面刷新后的锚定映射。 */
export function restorePinnedPositionsByLayout(
  loadedGraph: ThinkingGraphState,
  extractedPins: PinnedPositionMap,
  stored: PinnedPositionsByLayout | null,
  ownerLayout: LayoutMode,
): PinnedPositionsByLayout {
  const aliveIds = new Set(loadedGraph.nodes.map((node) => node.id));
  if (stored !== null) {
    return prunePinnedPositionsByLayout(stored, aliveIds);
  }
  if (Object.keys(extractedPins).length === 0) {
    return createEmptyPinnedPositionsByLayout();
  }
  return replacePinsInLayout(createEmptyPinnedPositionsByLayout(), ownerLayout, extractedPins);
}

/** 创建按布局方向隔离的空锚定坐标映射。 */
export function createEmptyPinnedPositionsByLayout(): PinnedPositionsByLayout {
  return { vertical: {}, horizontal: {}, radial: {} };
}

/** 读取指定布局方向下的锚定坐标映射（只读回退空对象）。 */
export function getPinnedPositionsForLayout(
  byLayout: PinnedPositionsByLayout,
  mode: LayoutMode,
): PinnedPositionMap {
  return byLayout[mode];
}

/** 在指定布局方向下不可变更新单个节点的锚定坐标。 */
export function setPinnedPositionInLayout(
  byLayout: PinnedPositionsByLayout,
  mode: LayoutMode,
  nodeId: string,
  pos: Point2D,
): PinnedPositionsByLayout {
  const nextPoint: Point2D = {
    x: Math.round(pos.x * 10) / 10,
    y: Math.round(pos.y * 10) / 10,
  };
  const current = byLayout[mode];
  const prevPoint = current[nodeId];
  if (prevPoint && prevPoint.x === nextPoint.x && prevPoint.y === nextPoint.y) {
    return byLayout;
  }
  return {
    ...byLayout,
    [mode]: {
      ...current,
      [nodeId]: nextPoint,
    },
  };
}

/** 仅在指定布局方向下解除单个节点的锚定坐标。 */
export function unlockPinInLayout(
  byLayout: PinnedPositionsByLayout,
  mode: LayoutMode,
  nodeId: string,
): PinnedPositionsByLayout {
  const current = byLayout[mode];
  if (!(nodeId in current)) return byLayout;
  const nextModePins: PinnedPositionMap = { ...current };
  delete nextModePins[nodeId];
  return {
    ...byLayout,
    [mode]: nextModePins,
  };
}

/** 清空指定布局方向下的全部锚定坐标，其它方向独立保留。 */
export function clearPinsInLayout(
  byLayout: PinnedPositionsByLayout,
  mode: LayoutMode,
): PinnedPositionsByLayout {
  if (Object.keys(byLayout[mode]).length === 0) return byLayout;
  return {
    ...byLayout,
    [mode]: {},
  };
}

/** 替换指定布局方向下的锚定坐标映射。 */
export function replacePinsInLayout(
  byLayout: PinnedPositionsByLayout,
  mode: LayoutMode,
  pins: PinnedPositionMap,
): PinnedPositionsByLayout {
  return {
    ...byLayout,
    [mode]: { ...pins },
  };
}

/** 当节点被删除或剪枝时，同步清理所有布局方向下已失效节点的锚定坐标。 */
export function prunePinnedPositionsByLayout(
  byLayout: PinnedPositionsByLayout,
  aliveIds: ReadonlySet<string>,
): PinnedPositionsByLayout {
  let anyChanged = false;
  const next: PinnedPositionsByLayout = { ...byLayout };
  for (const mode of ALL_LAYOUT_MODES) {
    const bucket = byLayout[mode];
    let bucketChanged = false;
    const kept: PinnedPositionMap = {};
    for (const [id, pos] of Object.entries(bucket)) {
      if (aliveIds.has(id)) {
        kept[id] = pos;
      } else {
        bucketChanged = true;
      }
    }
    if (bucketChanged) {
      next[mode] = kept;
      anyChanged = true;
    }
  }
  return anyChanged ? next : byLayout;
}

/** 提取将被删除节点的跨布局锚定坐标补丁，供撤销删除时按原布局完整恢复。 */
export function extractRemovedPinsByLayout(
  byLayout: PinnedPositionsByLayout,
  aliveIds: ReadonlySet<string>,
): Partial<PinnedPositionsByLayout> {
  const removed: Partial<PinnedPositionsByLayout> = {};
  for (const mode of ALL_LAYOUT_MODES) {
    const bucket = byLayout[mode];
    const modeRemoved: PinnedPositionMap = {};
    let hasRemoved = false;
    for (const [id, pos] of Object.entries(bucket)) {
      if (!aliveIds.has(id)) {
        modeRemoved[id] = pos;
        hasRemoved = true;
      }
    }
    if (hasRemoved) {
      removed[mode] = modeRemoved;
    }
  }
  return removed;
}

/** 将撤销删除保存的跨布局锚定坐标补丁合并回各布局映射。 */
export function mergePinnedPositionsByLayout(
  byLayout: PinnedPositionsByLayout,
  patch: Partial<PinnedPositionsByLayout>,
): PinnedPositionsByLayout {
  let anyChanged = false;
  const next: PinnedPositionsByLayout = { ...byLayout };
  for (const mode of ALL_LAYOUT_MODES) {
    const modePatch = patch[mode];
    if (!modePatch || Object.keys(modePatch).length === 0) continue;
    next[mode] = { ...byLayout[mode], ...modePatch };
    anyChanged = true;
  }
  return anyChanged ? next : byLayout;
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
  return applyPinnedPositions(graph.nodes, forest, pinnedPositions, measuredSizes, mode);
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
 * 计算右下角「全景雷达」小地图在容器坐标系下的避让矩形（含呼吸留白）。
 * 节点少于 12 个、已收起或处于窄屏断点时返回 null。
 */
export function computeRadarExclusionRect(
  containerSize: NodeSize,
  nodeCount: number,
  radarCollapsed: boolean,
): ExclusionRect | null {
  if (
    nodeCount < RADAR_MIN_NODES ||
    radarCollapsed ||
    containerSize.width <= RADAR_MOBILE_BREAKPOINT
  ) {
    return null;
  }
  const left = Math.max(
    0,
    containerSize.width - (RADAR_OFFSET_RIGHT + RADAR_W + 2 + RADAR_CLEARANCE_GAP),
  );
  const top = Math.max(
    0,
    containerSize.height - (RADAR_OFFSET_BOTTOM + RADAR_H + RADAR_HEADER_EST_H + RADAR_CLEARANCE_GAP),
  );
  const right = containerSize.width;
  const bottom = Math.max(
    top,
    containerSize.height - Math.max(0, RADAR_OFFSET_BOTTOM - RADAR_CLEARANCE_GAP),
  );
  return { left, top, right, bottom };
}

function measureExclusionOverlapArea(
  nodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  viewport: ViewportTransform,
  exclusionRects: readonly ExclusionRect[] | undefined,
  tolerance = 0,
): number {
  if (!exclusionRects || exclusionRects.length === 0) return 0;
  let totalArea = 0;
  for (const id of nodeIds) {
    const pos = targetPositions[id];
    if (!pos) continue;
    const size = measuredSizes?.[id];
    const w = size && Number.isFinite(size.width) && size.width > 0 ? size.width : CARD_WIDTH;
    const h = clampMeasuredHeight(size);
    const sx1 = pos.x * viewport.zoom + viewport.x;
    const sy1 = pos.y * viewport.zoom + viewport.y;
    const sx2 = (pos.x + w) * viewport.zoom + viewport.x;
    const sy2 = (pos.y + h) * viewport.zoom + viewport.y;
    for (const rect of exclusionRects) {
      const ox = Math.min(sx2, rect.right) - Math.max(sx1, rect.left) - tolerance;
      const oy = Math.min(sy2, rect.bottom) - Math.max(sy1, rect.top) - tolerance;
      if (ox > 0 && oy > 0) {
        totalArea += ox * oy;
      }
    }
  }
  return totalArea;
}

/**
 * 判断一组节点在当前视口变换下是否已完整落在未被遮挡的安全视野内且缩放可读。
 */
export const AUTO_SETTLE_FIT_MAX_NODES = 24;

export function areNodesReadableInSafeViewport(
  nodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  currentViewport: ViewportTransform,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
  readableMinZoom = 0.68,
  tolerance = 14,
  exclusionRects?: readonly ExclusionRect[],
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
  const insideSafeBox =
    screenLeft >= safe.left - tolerance &&
    screenTop >= safe.top - tolerance &&
    screenRight <= safe.right + tolerance &&
    screenBottom <= safe.bottom + tolerance;
  if (!insideSafeBox) return false;
  if (exclusionRects && exclusionRects.length > 0) {
    return (
      measureExclusionOverlapArea(
        nodeIds,
        targetPositions,
        measuredSizes,
        currentViewport,
        exclusionRects,
        tolerance,
      ) <= 0
    );
  }
  return true;
}

/** 计算整张图谱在未遮挡安全视口内的完整适配视口（基于目标终态坐标，避免弹簧半途漂移）。 */
export function computeSafeFitAllViewport(
  nodeIds: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
  options?: { minZoom?: number; maxZoom?: number; exclusionRects?: readonly ExclusionRect[] },
): ViewportTransform | null {
  const minZoom = options?.minZoom ?? 0.12;
  const maxZoom = options?.maxZoom ?? 1.06;
  return computeFocusViewport(nodeIds, targetPositions, measuredSizes, containerSize, safeInsets, {
    minZoom,
    maxZoom,
    readableMinZoom: minZoom,
    exclusionRects: options?.exclusionRects,
  });
}

function collectRootTreeNodeIds(
  graph: ThinkingGraphState,
  allowedIds: ReadonlySet<string>,
  seedNodeId: string,
): string[] {
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const childrenByParent = new Map<string, string[]>();
  for (const node of graph.nodes) {
    if (node.parent_id && byId.has(node.parent_id)) {
      const bucket = childrenByParent.get(node.parent_id);
      if (bucket) bucket.push(node.id);
      else childrenByParent.set(node.parent_id, [node.id]);
    }
  }
  let rootId = seedNodeId;
  const upGuard = new Set<string>([rootId]);
  while (true) {
    const parentId = byId.get(rootId)?.parent_id ?? null;
    if (!parentId || !byId.has(parentId) || upGuard.has(parentId)) break;
    upGuard.add(parentId);
    rootId = parentId;
  }
  const treeIds: string[] = [];
  const queue: string[] = [rootId];
  const seen = new Set<string>([rootId]);
  while (queue.length > 0) {
    const cur = queue.shift()!;
    if (allowedIds.has(cur)) {
      treeIds.push(cur);
    }
    const kids = childrenByParent.get(cur);
    if (kids) {
      for (const kid of kids) {
        if (!seen.has(kid)) {
          seen.add(kid);
          queue.push(kid);
        }
      }
    }
  }
  return treeIds;
}

/**
 * 动态增删节点、安全区变化或雷达小地图出现后的自动均衡视口适配：
 * - 若整张图谱可在可读缩放范围（>= 60%）内完整落入安全区并避开雷达小地图，则完整适配全图；
 * - 若多棵宽树并行导致全图缩放跌破 60%（如 41%），则自动聚焦当前活跃主题树或焦点节点并保持可读缩放，
 *   避免把文字缩到难以阅读。
 */
export function computeBalancedAutoViewport(
  input: BalancedAutoViewportInput,
): ViewportTransform | null {
  const {
    graph,
    allNodeIds,
    targetPositions,
    measuredSizes,
    containerSize,
    safeInsets,
    focusAnchorIds = [],
    exclusionRects,
  } = input;
  if (allNodeIds.length === 0) return null;

  const minReadableZoom = input.minReadableZoom ?? AUTO_READABLE_MIN_ZOOM;
  const maxZoom = input.maxZoom ?? 1.06;

  const allFit = computeSafeFitAllViewport(
    allNodeIds,
    targetPositions,
    measuredSizes,
    containerSize,
    safeInsets,
    { minZoom: 0.12, maxZoom, exclusionRects },
  );
  if (!allFit || allFit.zoom >= minReadableZoom) {
    return allFit;
  }

  const allowedSet = new Set(allNodeIds.filter((id) => Boolean(targetPositions[id])));
  const validAnchors = focusAnchorIds.filter((id) => allowedSet.has(id));
  const seedId = validAnchors[0] ?? allNodeIds.find((id) => allowedSet.has(id)) ?? null;
  if (!seedId) return allFit;

  // 仅在多根森林中（活跃树为严格子集）且该树完整落入安全区后仍可读（>= minReadableZoom）时切入单树聚焦；
  // 单根宽扇树（如 8-10 张卡）直接返回完整安全适配 allFit，避免被迫放大至 86%-104% 导致左舱遮挡与右界裁切。
  const treeIds = collectRootTreeNodeIds(graph, allowedSet, seedId);
  if (treeIds.length > 0 && treeIds.length < allowedSet.size) {
    const treeFit = computeSafeFitAllViewport(
      treeIds,
      targetPositions,
      measuredSizes,
      containerSize,
      safeInsets,
      {
        minZoom: 0.12,
        maxZoom: Math.min(maxZoom, 1.04),
        exclusionRects,
      },
    );
    if (treeFit && treeFit.zoom >= minReadableZoom) {
      return treeFit;
    }
  }

  return allFit;
}

export interface AutoSettleFitInput {
  wasGenerating: boolean;
  isGenerating: boolean;
  autoFocusGeneration: boolean;
  nodeCount: number;
  pinnedCount: number;
  userPannedCurrentBatch: boolean;
  explicitNodeAction: boolean;
  tourActive: boolean;
}

/** 判定流式推演结束后是否应平滑收拢镜头，让中小型完整图谱无遮挡落在安全视口内。 */
export function shouldAutoSettleFitAfterGeneration(input: AutoSettleFitInput): boolean {
  if (!input.wasGenerating || input.isGenerating) return false;
  if (!input.autoFocusGeneration || input.tourActive) return false;
  if (input.userPannedCurrentBatch || input.explicitNodeAction) return false;
  if (input.pinnedCount > 0) return false;
  return input.nodeCount > 0 && input.nodeCount <= AUTO_SETTLE_FIT_MAX_NODES;
}

function computeSinglePassFocusViewport(
  uniqueFocus: readonly string[],
  targetPositions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  containerSize: NodeSize,
  safeInsets: SafeViewportPadding | undefined,
  options: FocusViewportOptions,
): { viewport: ViewportTransform; chosenIds: readonly string[] } | null {
  const minZoom = options.minZoom ?? 0.28;
  const maxZoom = options.maxZoom ?? 1.04;
  const readableMinZoom = Math.max(minZoom, Math.min(maxZoom, options.readableMinZoom ?? 0.68));
  const safe = resolveSafeBox(containerSize, safeInsets);

  let chosenIds: readonly string[] = uniqueFocus;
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
        chosenIds = pairIds;
        chosenBounds = pairBounds;
        fitZoom = pairZoom;
      } else {
        const singleBounds = measureTargetBounds([latestId], targetPositions, measuredSizes);
        if (singleBounds) {
          chosenIds = [latestId];
          chosenBounds = singleBounds;
          fitZoom = Math.min(safe.width / singleBounds.width, safe.height / singleBounds.height);
        }
      }
    }
  }

  const zoom = Math.floor(Math.max(minZoom, Math.min(maxZoom, fitZoom)) * 1000) / 1000;
  const boundsCenterX = (chosenBounds.minX + chosenBounds.maxX) / 2;
  const boundsCenterY = (chosenBounds.minY + chosenBounds.maxY) / 2;

  return {
    chosenIds,
    viewport: {
      x: roundCoord(safe.centerX - boundsCenterX * zoom),
      y: roundCoord(safe.centerY - boundsCenterY * zoom),
      zoom,
    },
  };
}

/**
 * 计算生成态局部聚焦视口：
 * - 始终围绕当前正在生成的节点组（父锚点 + 本批流式长出的子节点）在未遮挡安全视口内居中对焦，
 *   不再对整张大图做全局 fitView，避免深层子节点发散时画面被无关远端分支拉伸缩小；
 * - 若本批同层子节点过多导致包围盒缩放低于可读下限（默认 0.68），自动收紧到「父锚点 + 最新生成节点」或单节点，
 *   保证正在生成的卡片文字始终清晰可读；
 * - 若传入 exclusionRects（如右下角 12 节点全景雷达）且节点与其重叠，自动比较抬高 bottom 与左移 right 两种避让，
 *   优先选择无遮挡且缩放最大的视口。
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

  const uniqueFocus = Array.from(new Set(focusNodeIds.filter((id) => Boolean(targetPositions[id]))));
  if (uniqueFocus.length === 0) return null;

  const base = computeSinglePassFocusViewport(
    uniqueFocus,
    targetPositions,
    measuredSizes,
    containerSize,
    safeInsets,
    options,
  );
  if (!base) return null;

  const exclusionRects = options.exclusionRects;
  if (!exclusionRects || exclusionRects.length === 0) {
    return base.viewport;
  }

  const baseOverlap = measureExclusionOverlapArea(
    base.chosenIds,
    targetPositions,
    measuredSizes,
    base.viewport,
    exclusionRects,
  );
  if (baseOverlap <= 0) {
    return base.viewport;
  }

  const baseInsets: SafeViewportPadding = safeInsets ?? {
    top: 14,
    right: 14,
    bottom: 14,
    left: 14,
  };
  const innerPad = 18;
  const candidateInsets: SafeViewportPadding[] = [];
  for (const rect of exclusionRects) {
    const aboveBottom = Math.max(baseInsets.bottom, Math.round(containerSize.height - rect.top - innerPad));
    const leftOfRight = Math.max(baseInsets.right, Math.round(containerSize.width - rect.left - innerPad));
    candidateInsets.push({ ...baseInsets, bottom: aboveBottom });
    candidateInsets.push({ ...baseInsets, right: leftOfRight });
    candidateInsets.push({ ...baseInsets, bottom: aboveBottom, right: leftOfRight });
  }

  let bestViewport = base.viewport;
  let bestOverlap = baseOverlap;
  let bestZoom = base.viewport.zoom;

  for (const cand of candidateInsets) {
    const next = computeSinglePassFocusViewport(
      uniqueFocus,
      targetPositions,
      measuredSizes,
      containerSize,
      cand,
      options,
    );
    if (!next) continue;
    const overlap = measureExclusionOverlapArea(
      next.chosenIds,
      targetPositions,
      measuredSizes,
      next.viewport,
      exclusionRects,
    );
    const better =
      (overlap <= 0 && bestOverlap > 0) ||
      (overlap <= 0 && bestOverlap <= 0 && next.viewport.zoom > bestZoom + 0.005) ||
      (overlap > 0 && bestOverlap > 0 && overlap < bestOverlap - 1);
    if (better) {
      bestViewport = next.viewport;
      bestOverlap = overlap;
      bestZoom = next.viewport.zoom;
    }
  }

  return bestViewport;
}
