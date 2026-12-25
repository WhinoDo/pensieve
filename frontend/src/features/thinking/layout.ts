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
const RADIAL_RELAX_PASSES = 6;
const RADIAL_COLLISION_MAX_ITERS = 28;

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
