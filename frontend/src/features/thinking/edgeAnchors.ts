import { CARD_HEIGHT, CARD_WIDTH } from './layout.ts';
import type {
  LayoutMode,
  NodeSize,
  Point2D,
  ThinkingEdge,
  ThinkingNode,
} from './types.ts';

export type CardBorderSide = 'top' | 'bottom' | 'left' | 'right';

export interface CardRectBox {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  centerX: number;
  centerY: number;
}

export interface EdgeEndpointAnchor {
  side: CardBorderSide;
  /** 卡片边框上的绝对世界坐标 */
  point: Point2D;
  /** 相对于 ReactFlow 默认 Handle 位置的局部偏移量（供 ThinkingEdge 在弹簧动画/拖拽期间零重算跟随） */
  offsetX: number;
  offsetY: number;
}

export interface DistributedEdgeAnchors {
  edgeId: string;
  from: string;
  to: string;
  source: EdgeEndpointAnchor;
  target: EdgeEndpointAnchor;
  /** 同侧绕行弧线（如跨多列同层卡片 bottom->bottom 或同列 right->right）的外拱顶点坐标，确保零穿卡 */
  bowApex?: number;
}

export interface ThinkingBezierCurve {
  p0: Point2D;
  p1: Point2D;
  p2: Point2D;
  p3: Point2D;
  svgPath: string;
  labelX: number;
  labelY: number;
}

/** 顶/底边框圆角安全退让边距，保证端口圆点与连线起点不落入 11px 圆角弧段。 */
export const BORDER_CORNER_MARGIN_X = 20;
/** 左/右边框圆角安全退让边距。 */
export const BORDER_CORNER_MARGIN_Y = 16;
/** 顶/底边框相邻连线端口的硬性最小像素间隔。 */
export const MIN_PORT_SPACING_X = 36;
/** 左/右边框相邻连线端口的硬性最小像素间隔。 */
export const MIN_PORT_SPACING_Y = 28;
/** 少量连线（如 2 条）在顶/底边上的宽裕拉开上限（兼顾大间隔与柔和曲率）。 */
const MAX_WIDE_SPACING_X = 92;
/** 少量连线在左/右边上的宽裕拉开上限。 */
const MAX_WIDE_SPACING_Y = 44;

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function roundCoord(val: number): number {
  return Math.round(val * 10) / 10;
}

function calculateBezierControlOffset(distance: number, curvature: number): number {
  if (distance >= 0) return 0.5 * distance;
  return curvature * 25 * Math.sqrt(-distance);
}

function computeSideControlPoint(
  side: CardBorderSide,
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  curvature: number,
): Point2D {
  switch (side) {
    case 'left':
      return { x: x1 - calculateBezierControlOffset(x1 - x2, curvature), y: y1 };
    case 'right':
      return { x: x1 + calculateBezierControlOffset(x2 - x1, curvature), y: y1 };
    case 'top':
      return { x: x1, y: y1 - calculateBezierControlOffset(y1 - y2, curvature) };
    case 'bottom':
      return { x: x1, y: y1 + calculateBezierControlOffset(y2 - y1, curvature) };
  }
}

/**
 * 统一计算思考图谱三次贝塞尔曲线与中点坐标（ThinkingEdge 与 dotRoam 共享）：
 * - 常规父子边严格复刻 @xyflow/system getBezierPath 控制点公式；
 * - 同侧外拱绕行引用边（bowApex 存在且 sourceSide === targetSide）令 t=0.5 精确穿过 bowApex，彻底避开中间同层卡片。
 */
export function computeThinkingBezierCurve(params: {
  sourceX: number;
  sourceY: number;
  sourceSide: CardBorderSide;
  targetX: number;
  targetY: number;
  targetSide: CardBorderSide;
  curvature: number;
  bowApex?: number;
}): ThinkingBezierCurve {
  const {
    sourceX,
    sourceY,
    sourceSide,
    targetX,
    targetY,
    targetSide,
    curvature,
    bowApex,
  } = params;
  const p0: Point2D = { x: sourceX, y: sourceY };
  const p3: Point2D = { x: targetX, y: targetY };
  let p1: Point2D;
  let p2: Point2D;

  if (
    typeof bowApex === 'number' &&
    Number.isFinite(bowApex) &&
    sourceSide === targetSide
  ) {
    if (sourceSide === 'bottom' || sourceSide === 'top') {
      const avgY = 0.5 * (sourceY + targetY);
      const ctrlY = (4 * bowApex - avgY) / 3;
      p1 = { x: sourceX, y: ctrlY };
      p2 = { x: targetX, y: ctrlY };
    } else {
      const avgX = 0.5 * (sourceX + targetX);
      const ctrlX = (4 * bowApex - avgX) / 3;
      p1 = { x: ctrlX, y: sourceY };
      p2 = { x: ctrlX, y: targetY };
    }
  } else {
    p1 = computeSideControlPoint(sourceSide, sourceX, sourceY, targetX, targetY, curvature);
    p2 = computeSideControlPoint(targetSide, targetX, targetY, sourceX, sourceY, curvature);
  }

  const labelX = roundCoord(0.125 * p0.x + 0.375 * p1.x + 0.375 * p2.x + 0.125 * p3.x);
  const labelY = roundCoord(0.125 * p0.y + 0.375 * p1.y + 0.375 * p2.y + 0.125 * p3.y);
  const svgPath = `M${roundCoord(p0.x)},${roundCoord(p0.y)} C${roundCoord(p1.x)},${roundCoord(p1.y)} ${roundCoord(p2.x)},${roundCoord(p2.y)} ${roundCoord(p3.x)},${roundCoord(p3.y)}`;
  return { p0, p1, p2, p3, svgPath, labelX, labelY };
}

interface SortedCorridorIndex {
  byX: readonly CardRectBox[];
  maxWidth: number;
  byY: readonly CardRectBox[];
  maxHeight: number;
}

function lowerBoundX(arr: readonly CardRectBox[], targetX: number): number {
  let lo = 0;
  let hi = arr.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (arr[mid]!.x < targetX) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function lowerBoundY(arr: readonly CardRectBox[], targetY: number): number {
  let lo = 0;
  let hi = arr.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (arr[mid]!.y < targetY) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function resolveReferenceLinkRouting(
  srcCard: CardRectBox,
  dstCard: CardRectBox,
  cardsById: ReadonlyMap<string, CardRectBox>,
  layoutMode: 'vertical' | 'horizontal',
  getCorridorIndex?: () => SortedCorridorIndex | undefined,
): {
  srcSide: CardBorderSide;
  dstSide: CardBorderSide;
  bowApex?: number;
} {
  const dx = dstCard.centerX - srcCard.centerX;
  const dy = dstCard.centerY - srcCard.centerY;

  if (layoutMode === 'vertical') {
    if (dstCard.y >= srcCard.y + srcCard.height + 12) {
      return { srcSide: 'bottom', dstSide: 'top' };
    }
    if (srcCard.y >= dstCard.y + dstCard.height + 12) {
      return { srcSide: 'top', dstSide: 'bottom' };
    }

    const corridorLeft = dx >= 0 ? srcCard.x + srcCard.width : dstCard.x + dstCard.width;
    const corridorRight = dx >= 0 ? dstCard.x : srcCard.x;
    const bandTop = Math.min(srcCard.y, dstCard.y);
    const bandBottom = Math.max(srcCard.y + srcCard.height, dstCard.y + dstCard.height);

    let maxObstacleBottom = bandBottom;
    let hasBlockingCard = false;
    const corridorIndex = getCorridorIndex?.();
    if (corridorIndex && corridorIndex.byX.length > 0) {
      const startIdx = lowerBoundX(corridorIndex.byX, corridorLeft + 2 - corridorIndex.maxWidth);
      for (let i = startIdx; i < corridorIndex.byX.length; i += 1) {
        const other = corridorIndex.byX[i]!;
        if (other.x >= corridorRight - 2) break;
        if (other.id === srcCard.id || other.id === dstCard.id) continue;
        if (other.x + other.width > corridorLeft + 2 && other.y + other.height > bandTop + 4 && other.y < bandBottom - 4) {
          hasBlockingCard = true;
          if (other.y + other.height > maxObstacleBottom) {
            maxObstacleBottom = other.y + other.height;
          }
        }
      }
    } else {
      for (const other of cardsById.values()) {
        if (other.id === srcCard.id || other.id === dstCard.id) continue;
        const overlapsX = other.x + other.width > corridorLeft + 2 && other.x < corridorRight - 2;
        const overlapsY = other.y + other.height > bandTop + 4 && other.y < bandBottom - 4;
        if (overlapsX && overlapsY) {
          hasBlockingCard = true;
          if (other.y + other.height > maxObstacleBottom) {
            maxObstacleBottom = other.y + other.height;
          }
        }
      }
    }

    if (!hasBlockingCard) {
      return dx >= 0
        ? { srcSide: 'right', dstSide: 'left' }
        : { srcSide: 'left', dstSide: 'right' };
    }

    const clearance = Math.min(48, Math.max(24, Math.round(18 + Math.abs(dx) * 0.025)));
    return {
      srcSide: 'bottom',
      dstSide: 'bottom',
      bowApex: roundCoord(maxObstacleBottom + clearance),
    };
  }

  // horizontal 模式对称处理
  if (dstCard.x >= srcCard.x + srcCard.width + 12) {
    return { srcSide: 'right', dstSide: 'left' };
  }
  if (srcCard.x >= dstCard.x + dstCard.width + 12) {
    return { srcSide: 'left', dstSide: 'right' };
  }

  const corridorTop = dy >= 0 ? srcCard.y + srcCard.height : dstCard.y + dstCard.height;
  const corridorBottom = dy >= 0 ? dstCard.y : srcCard.y;
  const bandLeft = Math.min(srcCard.x, dstCard.x);
  const bandRight = Math.max(srcCard.x + srcCard.width, dstCard.x + dstCard.width);

  let maxObstacleRight = bandRight;
  let hasBlockingCard = false;
  const corridorIndex = getCorridorIndex?.();
  if (corridorIndex && corridorIndex.byY.length > 0) {
    const startIdx = lowerBoundY(corridorIndex.byY, corridorTop + 2 - corridorIndex.maxHeight);
    for (let i = startIdx; i < corridorIndex.byY.length; i += 1) {
      const other = corridorIndex.byY[i]!;
      if (other.y >= corridorBottom - 2) break;
      if (other.id === srcCard.id || other.id === dstCard.id) continue;
      if (other.y + other.height > corridorTop + 2 && other.x + other.width > bandLeft + 4 && other.x < bandRight - 4) {
        hasBlockingCard = true;
        if (other.x + other.width > maxObstacleRight) {
          maxObstacleRight = other.x + other.width;
        }
      }
    }
  } else {
    for (const other of cardsById.values()) {
      if (other.id === srcCard.id || other.id === dstCard.id) continue;
      const overlapsY = other.y + other.height > corridorTop + 2 && other.y < corridorBottom - 2;
      const overlapsX = other.x + other.width > bandLeft + 4 && other.x < bandRight - 4;
      if (overlapsX && overlapsY) {
        hasBlockingCard = true;
        if (other.x + other.width > maxObstacleRight) {
          maxObstacleRight = other.x + other.width;
        }
      }
    }
  }

  if (!hasBlockingCard) {
    return dy >= 0
      ? { srcSide: 'bottom', dstSide: 'top' }
      : { srcSide: 'top', dstSide: 'bottom' };
  }

  const clearance = Math.min(48, Math.max(24, Math.round(18 + Math.abs(dy) * 0.025)));
  return {
    srcSide: 'right',
    dstSide: 'right',
    bowApex: roundCoord(maxObstacleRight + clearance),
  };
}

/**
 * 计算同一条边框上 k 个连线端口的期望间距：
 * - 先在可用边长内尽量拉大间距（2 条线在标准 248px 卡片上拉开至 92px，3 条线约 78px）；
 * - 严格遵守硬性最小像素间隔（顶/底 36px，左/右 28px），仅当物理边长不足以容纳全部端口时按 L/(k-1) 均匀保底。
 */
export function computeTargetPortSpacing(
  usableSpan: number,
  count: number,
  minSpacing: number,
  maxWideSpacing: number,
): number {
  if (count <= 1 || usableSpan <= 0) return 0;
  const physicalMaxGap = usableSpan / (count - 1);
  const wideGap = Math.min(maxWideSpacing, usableSpan / (count - 0.35));
  const desiredGap = Math.max(minSpacing, wideGap);
  return Math.min(physicalMaxGap, desiredGap);
}

/**
 * 基于 Pool-Adjacent-Violators (PAVA) 的精确一维最小间隔保序投影：
 * 在严格满足 a <= u_0, u_{i+1} - u_i >= gap, u_{k-1} <= b 的凸可行域内，
 * 求取与期望位置 targets 平方误差最小的唯一解（O(k) 确定性收敛，零交叉、零越界）。
 */
export function enforceMinSpacing1D(
  targets: readonly number[],
  minVal: number,
  maxVal: number,
  minGap: number,
): number[] {
  const k = targets.length;
  if (k === 0) return [];
  if (k === 1) return [roundCoord(clamp(targets[0]!, minVal, maxVal))];

  const span = Math.max(0, maxVal - minVal);
  const gap = Math.max(0, Math.min(minGap, span / (k - 1)));
  const maxBase = maxVal - (k - 1) * gap;

  const blocks: Array<{ sum: number; count: number }> = [];
  for (let i = 0; i < k; i += 1) {
    const shifted = targets[i]! - i * gap;
    blocks.push({ sum: shifted, count: 1 });
    while (blocks.length >= 2) {
      const curr = blocks[blocks.length - 1]!;
      const prev = blocks[blocks.length - 2]!;
      if (prev.sum / prev.count > curr.sum / curr.count) {
        prev.sum += curr.sum;
        prev.count += curr.count;
        blocks.pop();
      } else {
        break;
      }
    }
  }

  const out: number[] = [];
  let idx = 0;
  for (const blk of blocks) {
    const mean = clamp(blk.sum / blk.count, minVal, maxBase);
    for (let j = 0; j < blk.count; j += 1) {
      out.push(roundCoord(mean + idx * gap));
      idx += 1;
    }
  }
  return out;
}

interface PendingAttachment {
  edgeId: string;
  role: 'source' | 'target';
  cardId: string;
  otherCenter: Point2D;
  side: CardBorderSide;
  naturalCoord: number;
  sortKey: number;
}

/**
 * 放射布局下从卡片中心向相邻卡片中心发射射线，求精确穿出的边框方位及自然交点坐标。
 */
function resolveRadialSideAndCoord(
  card: CardRectBox,
  otherCenter: Point2D,
): { side: CardBorderSide; naturalCoord: number } {
  const dx = otherCenter.x - card.centerX;
  const dy = otherCenter.y - card.centerY;
  const halfW = card.width * 0.5;
  const halfH = card.height * 0.5;

  const tx = Math.abs(dx) > 1e-4 ? halfW / Math.abs(dx) : Number.POSITIVE_INFINITY;
  const ty = Math.abs(dy) > 1e-4 ? halfH / Math.abs(dy) : Number.POSITIVE_INFINITY;

  if (tx < ty) {
    const side: CardBorderSide = dx >= 0 ? 'right' : 'left';
    return {
      side,
      naturalCoord: card.centerY + dy * tx,
    };
  }
  const side: CardBorderSide = dy >= 0 ? 'bottom' : 'top';
  return {
    side,
    naturalCoord: card.centerX + dx * ty,
  };
}

function usableBoundsForSide(
  card: CardRectBox,
  side: CardBorderSide,
): { minVal: number; maxVal: number; minGap: number; maxWideGap: number } {
  if (side === 'top' || side === 'bottom') {
    const margin = Math.min(BORDER_CORNER_MARGIN_X, Math.max(4, card.width * 0.16));
    return {
      minVal: card.x + margin,
      maxVal: card.x + card.width - margin,
      minGap: MIN_PORT_SPACING_X,
      maxWideGap: MAX_WIDE_SPACING_X,
    };
  }
  const margin = Math.min(BORDER_CORNER_MARGIN_Y, Math.max(4, card.height * 0.2));
  return {
    minVal: card.y + margin,
    maxVal: card.y + card.height - margin,
    minGap: MIN_PORT_SPACING_Y,
    maxWideGap: MAX_WIDE_SPACING_Y,
  };
}

function sideCapacityAtMinGap(card: CardRectBox, side: CardBorderSide): number {
  const { minVal, maxVal, minGap } = usableBoundsForSide(card, side);
  const span = Math.max(0, maxVal - minVal);
  if (minGap <= 0) return 1;
  return Math.max(1, Math.floor(span / minGap) + 1);
}

/**
 * 放射布局下若短侧边（left/right）端口数量超过最小间隔容量，则沿卡片周长保序把最顶/最底端连线分流到
 * 尚有宽裕空间的 top/bottom 边框近角端，彻底杜绝短边拥挤且保证零交叉。
 */
function rebalanceRadialSides(
  card: CardRectBox,
  bySide: Record<CardBorderSide, PendingAttachment[]>,
): void {
  const topCap = sideCapacityAtMinGap(card, 'top');
  const bottomCap = sideCapacityAtMinGap(card, 'bottom');

  for (const shortSide of ['left', 'right'] as const) {
    const list = bySide[shortSide];
    const cap = sideCapacityAtMinGap(card, shortSide);
    if (list.length <= cap) continue;

    list.sort((a, b) => a.otherCenter.y - b.otherCenter.y || a.edgeId.localeCompare(b.edgeId));
    const edgeCornerX =
      shortSide === 'left'
        ? card.x + BORDER_CORNER_MARGIN_X
        : card.x + card.width - BORDER_CORNER_MARGIN_X;

    while (list.length > cap) {
      const canTop = bySide.top.length < topCap;
      const canBottom = bySide.bottom.length < bottomCap;
      if (!canTop && !canBottom) break;

      const first = list[0]!;
      const last = list[list.length - 1]!;
      const topBias = card.centerY - first.otherCenter.y;
      const bottomBias = last.otherCenter.y - card.centerY;

      if (canTop && (!canBottom || topBias >= bottomBias)) {
        const moved = list.shift()!;
        moved.side = 'top';
        moved.naturalCoord = edgeCornerX;
        moved.sortKey = moved.otherCenter.x;
        bySide.top.push(moved);
      } else if (canBottom) {
        const moved = list.pop()!;
        moved.side = 'bottom';
        moved.naturalCoord = edgeCornerX;
        moved.sortKey = moved.otherCenter.x;
        bySide.bottom.push(moved);
      } else {
        break;
      }
    }
  }
}

function buildEndpointAnchor(
  card: CardRectBox,
  side: CardBorderSide,
  coord: number,
  role: 'source' | 'target',
  layoutMode: LayoutMode,
): EdgeEndpointAnchor {
  let px: number;
  let py: number;
  if (side === 'top') {
    px = coord;
    py = card.y;
  } else if (side === 'bottom') {
    px = coord;
    py = card.y + card.height;
  } else if (side === 'left') {
    px = card.x;
    py = coord;
  } else {
    px = card.x + card.width;
    py = coord;
  }

  // 计算相对 ReactFlow 默认 Handle 的偏移量（vertical/horizontal 仅沿对应边框滑动，radial 相对卡片中心偏移到边框）
  let offsetX = 0;
  let offsetY = 0;
  if (layoutMode === 'radial') {
    offsetX = roundCoord(px - card.centerX);
    offsetY = roundCoord(py - card.centerY);
  } else if (layoutMode === 'horizontal') {
    const defaultX = role === 'source' ? card.x + card.width : card.x;
    offsetX = roundCoord(px - defaultX);
    offsetY = roundCoord(py - card.centerY);
  } else {
    const defaultY = role === 'source' ? card.y + card.height : card.y;
    offsetX = roundCoord(px - card.centerX);
    offsetY = roundCoord(py - defaultY);
  }

  return {
    side,
    point: { x: roundCoord(px), y: roundCoord(py) },
    offsetX,
    offsetY,
  };
}

/**
 * 思考图谱连线边框端口统一分布器（ThinkingEdge 渲染层与 dotRoam 光点引擎共享同一事实源）：
 * - 纵向布局：同卡多条出边在底边按子节点横坐标保序拉开（2 条 92px、3 条 78px，硬底线 36px）；
 * - 横向布局：同卡多条出边在右边按子节点纵坐标保序拉开（硬底线 28px）；
 * - 放射布局：按射线-矩形精确求取每条连线归属边并按周长保序分配，短边超载自动向顶/底边分流，
 *   所有同边相邻连线端点均满足最小像素间隔并尽量宽裕拉开。
 */
export function computeDistributedEdgeAnchors(
  nodes: readonly ThinkingNode[],
  edges: readonly ThinkingEdge[],
  positions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  layoutMode: LayoutMode,
): Map<string, DistributedEdgeAnchors> {
  const cardsById = new Map<string, CardRectBox>();
  for (const node of nodes) {
    const pos = positions[node.id] ?? { x: 0, y: 0 };
    const size = measuredSizes?.[node.id];
    const width = size && Number.isFinite(size.width) && size.width > 0 ? size.width : CARD_WIDTH;
    const height =
      size && Number.isFinite(size.height) && size.height > 0 ? size.height : CARD_HEIGHT;
    cardsById.set(node.id, {
      id: node.id,
      x: pos.x,
      y: pos.y,
      width,
      height,
      centerX: pos.x + width * 0.5,
      centerY: pos.y + height * 0.5,
    });
  }

  const nodeById = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const activeEdges: ThinkingEdge[] = [];
  for (const edge of edges) {
    const targetNode = nodeById.get(edge.to);
    if (!cardsById.has(edge.from) || !cardsById.has(edge.to) || !targetNode) continue;
    if (edge.edge_kind !== 'reference_link' && edge.from !== targetNode.parent_id) {
      continue;
    }
    activeEdges.push(edge);
  }

  // 按「卡片 -> 四条边框」分组收集全部附着端点
  const attachmentsByCard = new Map<string, Record<CardBorderSide, PendingAttachment[]>>();
  const ensureBuckets = (cardId: string): Record<CardBorderSide, PendingAttachment[]> => {
    let buckets = attachmentsByCard.get(cardId);
    if (!buckets) {
      buckets = { top: [], bottom: [], left: [], right: [] };
      attachmentsByCard.set(cardId, buckets);
    }
    return buckets;
  };

  const bowApexByEdge = new Map<string, number>();
  let corridorIndexCache: SortedCorridorIndex | null = null;
  const getCorridorIndex = (): SortedCorridorIndex | undefined => {
    if (cardsById.size <= 16) return undefined;
    if (corridorIndexCache) return corridorIndexCache;
    const allCards = Array.from(cardsById.values());
    let maxW = CARD_WIDTH;
    let maxH = CARD_HEIGHT;
    for (const c of allCards) {
      if (c.width > maxW) maxW = c.width;
      if (c.height > maxH) maxH = c.height;
    }
    corridorIndexCache = {
      byX: layoutMode === 'vertical' ? [...allCards].sort((a, b) => a.x - b.x) : [],
      maxWidth: maxW,
      byY: layoutMode === 'horizontal' ? [...allCards].sort((a, b) => a.y - b.y) : [],
      maxHeight: maxH,
    };
    return corridorIndexCache;
  };

  for (const edge of activeEdges) {
    const srcCard = cardsById.get(edge.from)!;
    const dstCard = cardsById.get(edge.to)!;
    const srcOther: Point2D = { x: dstCard.centerX, y: dstCard.centerY };
    const dstOther: Point2D = { x: srcCard.centerX, y: srcCard.centerY };

    if (layoutMode === 'radial') {
      const srcHit = resolveRadialSideAndCoord(srcCard, srcOther);
      const dstHit = resolveRadialSideAndCoord(dstCard, dstOther);
      ensureBuckets(edge.from)[srcHit.side].push({
        edgeId: edge.id,
        role: 'source',
        cardId: edge.from,
        otherCenter: srcOther,
        side: srcHit.side,
        naturalCoord: srcHit.naturalCoord,
        sortKey:
          srcHit.side === 'top' || srcHit.side === 'bottom' ? srcOther.x : srcOther.y,
      });
      ensureBuckets(edge.to)[dstHit.side].push({
        edgeId: edge.id,
        role: 'target',
        cardId: edge.to,
        otherCenter: dstOther,
        side: dstHit.side,
        naturalCoord: dstHit.naturalCoord,
        sortKey:
          dstHit.side === 'top' || dstHit.side === 'bottom' ? dstOther.x : dstOther.y,
      });
    } else if (edge.edge_kind === 'reference_link') {
      const refRoute = resolveReferenceLinkRouting(srcCard, dstCard, cardsById, layoutMode, getCorridorIndex);
      if (typeof refRoute.bowApex === 'number') {
        bowApexByEdge.set(edge.id, refRoute.bowApex);
      }
      const srcIsHorizontalSide = refRoute.srcSide === 'top' || refRoute.srcSide === 'bottom';
      const dstIsHorizontalSide = refRoute.dstSide === 'top' || refRoute.dstSide === 'bottom';
      ensureBuckets(edge.from)[refRoute.srcSide].push({
        edgeId: edge.id,
        role: 'source',
        cardId: edge.from,
        otherCenter: srcOther,
        side: refRoute.srcSide,
        naturalCoord: srcIsHorizontalSide ? srcCard.centerX : srcCard.centerY,
        sortKey: srcIsHorizontalSide ? srcOther.x : srcOther.y,
      });
      ensureBuckets(edge.to)[refRoute.dstSide].push({
        edgeId: edge.id,
        role: 'target',
        cardId: edge.to,
        otherCenter: dstOther,
        side: refRoute.dstSide,
        naturalCoord: dstIsHorizontalSide ? dstCard.centerX : dstCard.centerY,
        sortKey: dstIsHorizontalSide ? dstOther.x : dstOther.y,
      });
    } else if (layoutMode === 'horizontal') {
      ensureBuckets(edge.from).right.push({
        edgeId: edge.id,
        role: 'source',
        cardId: edge.from,
        otherCenter: srcOther,
        side: 'right',
        naturalCoord: srcCard.centerY,
        sortKey: srcOther.y,
      });
      ensureBuckets(edge.to).left.push({
        edgeId: edge.id,
        role: 'target',
        cardId: edge.to,
        otherCenter: dstOther,
        side: 'left',
        naturalCoord: dstCard.centerY,
        sortKey: dstOther.y,
      });
    } else {
      ensureBuckets(edge.from).bottom.push({
        edgeId: edge.id,
        role: 'source',
        cardId: edge.from,
        otherCenter: srcOther,
        side: 'bottom',
        naturalCoord: srcCard.centerX,
        sortKey: srcOther.x,
      });
      ensureBuckets(edge.to).top.push({
        edgeId: edge.id,
        role: 'target',
        cardId: edge.to,
        otherCenter: dstOther,
        side: 'top',
        naturalCoord: dstCard.centerX,
        sortKey: dstOther.x,
      });
    }
  }

  const resolvedSource = new Map<string, EdgeEndpointAnchor>();
  const resolvedTarget = new Map<string, EdgeEndpointAnchor>();

  for (const [cardId, bySide] of attachmentsByCard.entries()) {
    const card = cardsById.get(cardId);
    if (!card) continue;

    if (layoutMode === 'radial') {
      rebalanceRadialSides(card, bySide);
    }

    for (const side of ['top', 'bottom', 'left', 'right'] as const) {
      const list = bySide[side];
      if (list.length === 0) continue;

      const { minVal, maxVal, minGap, maxWideGap } = usableBoundsForSide(card, side);
      const span = Math.max(0, maxVal - minVal);
      const midVal = (minVal + maxVal) * 0.5;

      // 严格按对端卡片空间坐标排序，消除边在卡片出口处的交叉
      list.sort((a, b) => {
        const diff = a.sortKey - b.sortKey;
        if (Math.abs(diff) > 0.5) return diff;
        return a.edgeId.localeCompare(b.edgeId);
      });

      let coords: number[];
      if (list.length === 1) {
        const item = list[0]!;
        const singleVal =
          layoutMode === 'radial'
            ? clamp(item.naturalCoord, minVal, maxVal)
            : midVal;
        coords = [roundCoord(singleVal)];
      } else {
        const targetGap = computeTargetPortSpacing(span, list.length, minGap, maxWideGap);
        const totalSpread = targetGap * (list.length - 1);
        const spreadStart = midVal - totalSpread * 0.5;
        const desiredTargets: number[] = [];
        for (let i = 0; i < list.length; i += 1) {
          const spreadSlot = spreadStart + i * targetGap;
          if (layoutMode === 'radial') {
            // 放射模式下兼顾自然指向与宽裕对称展开，再通过 PAVA 严格保证最小间隔
            const natClamped = clamp(list[i]!.naturalCoord, minVal, maxVal);
            desiredTargets.push(0.4 * natClamped + 0.6 * spreadSlot);
          } else {
            desiredTargets.push(spreadSlot);
          }
        }
        coords = enforceMinSpacing1D(desiredTargets, minVal, maxVal, targetGap);
      }

      for (let i = 0; i < list.length; i += 1) {
        const item = list[i]!;
        const anchor = buildEndpointAnchor(card, side, coords[i]!, item.role, layoutMode);
        if (item.role === 'source') resolvedSource.set(item.edgeId, anchor);
        else resolvedTarget.set(item.edgeId, anchor);
      }
    }
  }

  const result = new Map<string, DistributedEdgeAnchors>();
  for (const edge of activeEdges) {
    const source = resolvedSource.get(edge.id);
    const target = resolvedTarget.get(edge.id);
    if (!source || !target) continue;
    const bowApex = bowApexByEdge.get(edge.id);
    result.set(edge.id, {
      edgeId: edge.id,
      from: edge.from,
      to: edge.to,
      source,
      target,
      ...(typeof bowApex === 'number' ? { bowApex } : {}),
    });
  }
  return result;
}
