import {
  computeThinkingBezierCurve,
  type CardBorderSide,
  type DistributedEdgeAnchors,
} from './edgeAnchors.ts';
import { CARD_HEIGHT, CARD_WIDTH, type SafeViewportPadding } from './layout.ts';
import type {
  LayoutMode,
  NodeSize,
  Point2D,
  ThinkingEdge,
  ThinkingGraphState,
  ThinkingNode,
  ViewportTransform,
} from './types.ts';

export type PortalEdgeSide = CardBorderSide;

export interface PortalSafeRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
  centerX: number;
  centerY: number;
  hasCustomInsets: boolean;
}

export interface ScreenCubicBezier {
  p0: Point2D;
  p1: Point2D;
  p2: Point2D;
  p3: Point2D;
}

export interface PortalBoundaryHit {
  x: number;
  y: number;
  t: number;
  side: PortalEdgeSide;
  dirX: number;
  dirY: number;
}

export interface OffscreenEdgePortal {
  id: string;
  edgeId: string;
  sourceNode: ThinkingNode;
  targetNode: ThinkingNode;
  relation: string;
  isReferenceLink: boolean;
  /** 是否为由当前卡片发往出屏下游节点的跨分支引用边 */
  isOutgoingRef?: boolean;
  /** 从根到 sourceNode 的完整祖先链（含 sourceNode 自身） */
  ancestors: ThinkingNode[];
  /** 父系深度（1 = 直接父卡即为根节点；>= 2 = 上方还有更深祖先） */
  ancestorDepth: number;
  /** 传送门吸附的安全视口边 */
  side: PortalEdgeSide;
  /** 经防裁切夹紧与多门防重叠后的屏幕锚点（相对画布容器） */
  anchorX: number;
  anchorY: number;
  /** 原始入边曲线穿出安全视口边界的精确交点 */
  edgeCrossX: number;
  edgeCrossY: number;
  /** 指向出屏源卡片方向的箭头旋转角（度，0° = 向右，-90° = 向上） */
  arrowAngleDeg: number;
  /** 出屏源卡片在当前视口内的可见面积占比（0..1） */
  sourceVisibleRatio: number;
}

export interface PortalPopoverPlacement {
  left: number;
  top: number;
  width: number;
}

export const PORTAL_VISIBLE_THRESHOLD = 0.35;
export const ACTIVE_CARD_MIN_VISIBLE_RATIO = 0.04;
export const MAX_OFFSCREEN_PORTALS = 3;
export const PORTAL_PILL_HALF_SPAN_X = 112;
export const PORTAL_PILL_HALF_SPAN_Y = 20;
export const PORTAL_MIN_GAP_X = 216;
export const PORTAL_MIN_GAP_Y = 44;
export const PORTAL_EMBEDDED_ZOOM_CLEARANCE_X = 168;

const BEZIER_STEPS = 32;
const BISECT_ITERS = 8;

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

function evalBezier(curve: ScreenCubicBezier, tRaw: number): Point2D {
  const t = clamp(tRaw, 0, 1);
  const u = 1 - t;
  const uu = u * u;
  const tt = t * t;
  const w0 = uu * u;
  const w1 = 3 * uu * t;
  const w2 = 3 * u * tt;
  const w3 = tt * t;
  return {
    x: w0 * curve.p0.x + w1 * curve.p1.x + w2 * curve.p2.x + w3 * curve.p3.x,
    y: w0 * curve.p0.y + w1 * curve.p1.y + w2 * curve.p2.y + w3 * curve.p3.y,
  };
}

function evalBezierTangent(curve: ScreenCubicBezier, tRaw: number): Point2D {
  const t = clamp(tRaw, 0, 1);
  const u = 1 - t;
  const c0 = 3 * u * u;
  const c1 = 6 * u * t;
  const c2 = 3 * t * t;
  return {
    x:
      c0 * (curve.p1.x - curve.p0.x) +
      c1 * (curve.p2.x - curve.p1.x) +
      c2 * (curve.p3.x - curve.p2.x),
    y:
      c0 * (curve.p1.y - curve.p0.y) +
      c1 * (curve.p2.y - curve.p1.y) +
      c2 * (curve.p3.y - curve.p2.y),
  };
}

function isInsideRect(pt: Point2D, rect: PortalSafeRect, eps = 0.5): boolean {
  return (
    pt.x >= rect.left - eps &&
    pt.x <= rect.right + eps &&
    pt.y >= rect.top - eps &&
    pt.y <= rect.bottom + eps
  );
}

function classifyBoundarySide(pt: Point2D, rect: PortalSafeRect): PortalEdgeSide {
  const dTop = Math.abs(pt.y - rect.top);
  const dBottom = Math.abs(pt.y - rect.bottom);
  const dLeft = Math.abs(pt.x - rect.left);
  const dRight = Math.abs(pt.x - rect.right);
  const minDist = Math.min(dTop, dBottom, dLeft, dRight);
  if (minDist === dTop) return 'top';
  if (minDist === dBottom) return 'bottom';
  if (minDist === dLeft) return 'left';
  return 'right';
}

function getCardSize(measuredSizes: Record<string, NodeSize> | undefined, nodeId: string): NodeSize {
  const measured = measuredSizes?.[nodeId];
  return {
    width:
      measured && Number.isFinite(measured.width) && measured.width > 0
        ? measured.width
        : CARD_WIDTH,
    height:
      measured && Number.isFinite(measured.height) && measured.height > 0
        ? measured.height
        : CARD_HEIGHT,
  };
}

function worldToScreen(pt: Point2D, vp: ViewportTransform): Point2D {
  return {
    x: pt.x * vp.zoom + vp.x,
    y: pt.y * vp.zoom + vp.y,
  };
}

/**
 * 解析当前画布未被顶栏、悬浮写作舱和底部控件遮挡的安全矩形区域。
 */
export function resolvePortalSafeRect(
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
): PortalSafeRect | null {
  const W = containerSize.width;
  const H = containerSize.height;
  if (!Number.isFinite(W) || !Number.isFinite(H) || W < 180 || H < 140) {
    return null;
  }

  const hasCustomInsets = Boolean(safeInsets);
  const padLeft = safeInsets
    ? Math.min(Math.round(W * 0.62), Math.max(14, Math.round(safeInsets.left) + 10))
    : 14;
  const padRight = safeInsets
    ? Math.min(Math.round(W * 0.45), Math.max(14, Math.round(safeInsets.right) + 10))
    : 14;
  const padTop = safeInsets
    ? Math.min(Math.round(H * 0.42), Math.max(14, Math.round(safeInsets.top) + 10))
    : 14;
  const padBottom = safeInsets
    ? Math.min(Math.round(H * 0.52), Math.max(14, Math.round(safeInsets.bottom) + 10))
    : 14;

  const left = padLeft;
  const top = padTop;
  const right = W - padRight;
  const bottom = H - padBottom;
  const width = right - left;
  const height = bottom - top;
  if (width < 120 || height < 80) {
    return null;
  }

  return {
    left,
    top,
    right,
    bottom,
    width,
    height,
    centerX: left + width / 2,
    centerY: top + height / 2,
    hasCustomInsets,
  };
}

/**
 * 计算单张世界坐标卡片在安全视口内的可见面积占比（0..1）。
 */
export function computeCardVisibleRatio(
  pos: Point2D,
  size: NodeSize,
  viewport: ViewportTransform,
  safeRect: PortalSafeRect,
): number {
  const sLeft = pos.x * viewport.zoom + viewport.x;
  const sTop = pos.y * viewport.zoom + viewport.y;
  const sRight = (pos.x + size.width) * viewport.zoom + viewport.x;
  const sBottom = (pos.y + size.height) * viewport.zoom + viewport.y;
  const cardW = Math.max(1e-3, sRight - sLeft);
  const cardH = Math.max(1e-3, sBottom - sTop);
  const visW = Math.max(0, Math.min(sRight, safeRect.right) - Math.max(sLeft, safeRect.left));
  const visH = Math.max(0, Math.min(sBottom, safeRect.bottom) - Math.max(sTop, safeRect.top));
  return clamp((visW * visH) / (cardW * cardH), 0, 1);
}

/**
 * 沿 parent_id 回溯收集完整祖先链（返回顺序：[根节点, ..., startNode]），内置环路防护。
 */
export function collectNodeAncestorChain(
  nodes: readonly ThinkingNode[],
  startNodeId: string,
  maxDepth = 12,
): ThinkingNode[] {
  const byId = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const chain: ThinkingNode[] = [];
  const visited = new Set<string>();
  let cursor = byId.get(startNodeId);
  while (cursor && !visited.has(cursor.id) && chain.length < maxDepth) {
    visited.add(cursor.id);
    chain.push(cursor);
    cursor = cursor.parent_id ? byId.get(cursor.parent_id) : undefined;
  }
  chain.reverse();
  return chain;
}

/**
 * 解析线段 origin -> target 首次穿出 safeRect 边界的精确交点（origin 在框内或被夹紧在框内）。
 */
export function intersectRayWithRect(
  originRaw: Point2D,
  target: Point2D,
  rect: PortalSafeRect,
): PortalBoundaryHit {
  const origin: Point2D = {
    x: clamp(originRaw.x, rect.left + 1, rect.right - 1),
    y: clamp(originRaw.y, rect.top + 1, rect.bottom - 1),
  };
  const dx = target.x - origin.x;
  const dy = target.y - origin.y;

  let bestS = Number.POSITIVE_INFINITY;
  let bestSide: PortalEdgeSide = 'top';
  let hitX = origin.x;
  let hitY = rect.top;

  const tryVertical = (wallX: number, side: PortalEdgeSide) => {
    if (Math.abs(dx) < 1e-6) return;
    const s = (wallX - origin.x) / dx;
    if (s <= 0) return;
    const y = origin.y + s * dy;
    if (y >= rect.top - 0.5 && y <= rect.bottom + 0.5 && s < bestS) {
      bestS = s;
      bestSide = side;
      hitX = wallX;
      hitY = clamp(y, rect.top, rect.bottom);
    }
  };

  const tryHorizontal = (wallY: number, side: PortalEdgeSide) => {
    if (Math.abs(dy) < 1e-6) return;
    const s = (wallY - origin.y) / dy;
    if (s <= 0) return;
    const x = origin.x + s * dx;
    if (x >= rect.left - 0.5 && x <= rect.right + 0.5 && s < bestS) {
      bestS = s;
      bestSide = side;
      hitX = clamp(x, rect.left, rect.right);
      hitY = wallY;
    }
  };

  tryHorizontal(rect.top, 'top');
  tryHorizontal(rect.bottom, 'bottom');
  tryVertical(rect.left, 'left');
  tryVertical(rect.right, 'right');

  const len = Math.hypot(dx, dy);
  const dirX = len > 1e-4 ? dx / len : 0;
  const dirY = len > 1e-4 ? dy / len : -1;

  return {
    x: round1(hitX),
    y: round1(hitY),
    t: 0.5,
    side: bestSide,
    dirX,
    dirY,
  };
}

/**
 * 求屏幕空间三次贝塞尔入边（t = 0 为出屏父卡端，t = 1 为当前子卡端）
 * 自子卡向父卡回溯时首次穿出 safeRect 边界的精确交点（32 步采样 + 8 步二分）。
 */
export function intersectCubicBezierWithRect(
  curve: ScreenCubicBezier,
  rect: PortalSafeRect,
): PortalBoundaryHit | null {
  let prevT = 1;
  let prevPt = evalBezier(curve, prevT);
  let prevInside = isInsideRect(prevPt, rect);

  let foundInT = -1;
  let foundOutT = -1;

  for (let i = 1; i <= BEZIER_STEPS; i += 1) {
    const t = 1 - i / BEZIER_STEPS;
    const pt = evalBezier(curve, t);
    const inside = isInsideRect(pt, rect);
    if (prevInside && !inside) {
      foundInT = prevT;
      foundOutT = t;
      break;
    }
    prevT = t;
    prevPt = pt;
    prevInside = inside;
  }

  if (foundInT < 0) {
    return null;
  }

  let lo = foundOutT; // outside
  let hi = foundInT; // inside
  for (let iter = 0; iter < BISECT_ITERS; iter += 1) {
    const mid = 0.5 * (lo + hi);
    const midPt = evalBezier(curve, mid);
    if (isInsideRect(midPt, rect, 0)) {
      hi = mid;
    } else {
      lo = mid;
    }
  }

  const crossT = 0.5 * (lo + hi);
  const crossPt = evalBezier(curve, crossT);
  const clampedPt: Point2D = {
    x: clamp(crossPt.x, rect.left, rect.right),
    y: clamp(crossPt.y, rect.top, rect.bottom),
  };
  const side = classifyBoundarySide(clampedPt, rect);
  const snappedX = side === 'left' ? rect.left : side === 'right' ? rect.right : clampedPt.x;
  const snappedY = side === 'top' ? rect.top : side === 'bottom' ? rect.bottom : clampedPt.y;

  // 指向出屏源卡方向的切向量为 -B'(t)
  const tan = evalBezierTangent(curve, crossT);
  let dirX = -tan.x;
  let dirY = -tan.y;
  let len = Math.hypot(dirX, dirY);
  if (len < 1e-3) {
    dirX = curve.p0.x - snappedX;
    dirY = curve.p0.y - snappedY;
    len = Math.hypot(dirX, dirY);
  }
  if (len < 1e-4) {
    dirX = side === 'left' ? -1 : side === 'right' ? 1 : 0;
    dirY = side === 'top' ? -1 : side === 'bottom' ? 1 : 0;
    len = 1;
  }

  return {
    x: round1(snappedX),
    y: round1(snappedY),
    t: crossT,
    side,
    dirX: dirX / len,
    dirY: dirY / len,
  };
}

function separate1D(
  values: readonly number[],
  minBound: number,
  maxBound: number,
  minGap: number,
): number[] {
  const count = values.length;
  if (count === 0) return [];
  if (minBound >= maxBound) {
    const mid = round1((minBound + maxBound) / 2);
    return Array.from({ length: count }, () => mid);
  }
  const effectiveGap = count > 1 ? Math.min(minGap, (maxBound - minBound) / (count - 1)) : 0;
  const indexed = values.map((v, idx) => ({ idx, v: clamp(v, minBound, maxBound) }));
  indexed.sort((a, b) => a.v - b.v);

  const placed = indexed.map((item) => item.v);
  for (let i = 1; i < count; i += 1) {
    if (placed[i]! < placed[i - 1]! + effectiveGap) {
      placed[i] = placed[i - 1]! + effectiveGap;
    }
  }
  const overflow = placed[count - 1]! - maxBound;
  if (overflow > 0) {
    for (let i = 0; i < count; i += 1) {
      placed[i] = placed[i]! - overflow;
    }
  }
  for (let i = count - 2; i >= 0; i -= 1) {
    if (placed[i]! > placed[i + 1]! - effectiveGap) {
      placed[i] = placed[i + 1]! - effectiveGap;
    }
  }
  const underflow = minBound - placed[0]!;
  if (underflow > 0) {
    for (let i = 0; i < count; i += 1) {
      placed[i] = clamp(placed[i]! + underflow, minBound, maxBound);
    }
  }

  const out = new Array<number>(count);
  for (let i = 0; i < count; i += 1) {
    out[indexed[i]!.idx] = round1(clamp(placed[i]!, minBound, maxBound));
  }
  return out;
}

/**
 * 对同一侧安全视口边上的多枚传送门胶囊做保序防重叠与防裁切夹紧。
 */
export function deoverlapPortalPositions(
  portals: readonly OffscreenEdgePortal[],
  rect: PortalSafeRect,
): OffscreenEdgePortal[] {
  if (portals.length === 0) return [];
  const next = portals.map((p) => ({ ...p }));

  const sides: PortalEdgeSide[] = ['top', 'bottom', 'left', 'right'];
  for (const side of sides) {
    const indices: number[] = [];
    for (let i = 0; i < next.length; i += 1) {
      if (next[i]!.side === side) indices.push(i);
    }
    if (indices.length === 0) continue;

    if (side === 'top' || side === 'bottom') {
      const marginLeft = Math.min(PORTAL_PILL_HALF_SPAN_X, rect.width * 0.42);
      const rightExtra =
        side === 'bottom' && !rect.hasCustomInsets
          ? PORTAL_EMBEDDED_ZOOM_CLEARANCE_X
          : PORTAL_PILL_HALF_SPAN_X;
      const marginRight = Math.min(rightExtra, rect.width * 0.46);
      const minX = rect.left + marginLeft;
      const maxX = Math.max(minX, rect.right - marginRight);
      const rawXs = indices.map((idx) => next[idx]!.edgeCrossX);
      const separated = separate1D(rawXs, minX, maxX, PORTAL_MIN_GAP_X);
      for (let k = 0; k < indices.length; k += 1) {
        const portal = next[indices[k]!]!;
        portal.anchorX = separated[k]!;
        portal.anchorY = round1(side === 'top' ? rect.top : rect.bottom);
      }
    } else {
      const marginY = Math.min(PORTAL_PILL_HALF_SPAN_Y, rect.height * 0.42);
      const minY = rect.top + marginY;
      const maxY = Math.max(minY, rect.bottom - marginY);
      const rawYs = indices.map((idx) => next[idx]!.edgeCrossY);
      const separated = separate1D(rawYs, minY, maxY, PORTAL_MIN_GAP_Y);
      for (let k = 0; k < indices.length; k += 1) {
        const portal = next[indices[k]!]!;
        portal.anchorX = round1(side === 'left' ? rect.left : rect.right);
        portal.anchorY = separated[k]!;
      }
    }
  }

  return next;
}

/**
 * 计算悬停预览弹层的屏幕内向位置（严格限制在安全视口内，绝不挡住传送门按钮本身）。
 */
export function computePortalPopoverPosition(
  portal: Pick<OffscreenEdgePortal, 'side' | 'anchorX' | 'anchorY'>,
  rect: PortalSafeRect,
  popoverSize: { width: number; height: number } = { width: 300, height: 190 },
): PortalPopoverPlacement {
  const width = Math.min(popoverSize.width, Math.max(200, Math.floor(rect.width - 16)));
  const height = Math.min(popoverSize.height, Math.max(120, Math.floor(rect.height - 16)));
  const pillH = 34;
  const pillW = Math.min(236, rect.width * 0.55);
  const gap = 8;

  let left: number;
  let top: number;

  if (portal.side === 'top') {
    left = portal.anchorX - width / 2;
    top = portal.anchorY + pillH + gap;
  } else if (portal.side === 'bottom') {
    left = portal.anchorX - width / 2;
    top = portal.anchorY - pillH - gap - height;
  } else if (portal.side === 'left') {
    const canFitRight = portal.anchorX + pillW + gap + width <= rect.right - 6;
    if (canFitRight) {
      left = portal.anchorX + pillW + gap;
      top = portal.anchorY - height * 0.35;
    } else {
      left = portal.anchorX;
      top = portal.anchorY + pillH * 0.5 + gap;
    }
  } else {
    const canFitLeft = portal.anchorX - pillW - gap - width >= rect.left + 6;
    if (canFitLeft) {
      left = portal.anchorX - pillW - gap - width;
      top = portal.anchorY - height * 0.35;
    } else {
      left = portal.anchorX - width;
      top = portal.anchorY + pillH * 0.5 + gap;
    }
  }

  left = clamp(left, rect.left + 6, Math.max(rect.left + 6, rect.right - width - 6));
  top = clamp(top, rect.top + 6, Math.max(rect.top + 6, rect.bottom - height - 6));

  return {
    left: round1(left),
    top: round1(top),
    width: Math.round(width),
  };
}

/**
 * 计算点击传送门跳转或按住偷看时的目标视口：在安全视口内居中目标卡片并维持舒适可读缩放。
 */
export function computePortalFocusViewport(
  targetNodeId: string,
  positions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  currentViewport: ViewportTransform,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
): ViewportTransform | null {
  const safe = resolvePortalSafeRect(containerSize, safeInsets);
  if (!safe) return null;
  const pos = positions[targetNodeId];
  if (!pos) return null;
  const size = getCardSize(measuredSizes, targetNodeId);

  const maxFitZoom = Math.min(
    (safe.width * 0.86) / size.width,
    (safe.height * 0.84) / size.height,
    1.08,
  );
  const preferredZoom = clamp(currentViewport.zoom, 0.76, 1.06);
  const zoom =
    Math.round(clamp(Math.min(preferredZoom, Math.max(0.42, maxFitZoom)), 0.35, 1.12) * 1000) /
    1000;

  const centerX = pos.x + size.width / 2;
  const centerY = pos.y + size.height / 2;
  return {
    x: round1(safe.centerX - centerX * zoom),
    y: round1(safe.centerY - centerY * zoom),
    zoom,
  };
}

export interface ComputeOffscreenPortalsParams {
  graph: ThinkingGraphState;
  activeNodeId: string | null;
  positions: Record<string, Point2D>;
  targetPositions?: Record<string, Point2D>;
  measuredSizes?: Record<string, NodeSize>;
  edgeAnchorMap?: ReadonlyMap<string, DistributedEdgeAnchors>;
  layoutMode: LayoutMode;
  viewport: ViewportTransform;
  containerSize: NodeSize;
  safeInsets?: SafeViewportPadding;
  visibleThreshold?: number;
  maxPortals?: number;
  /** 处于按住偷看状态的传送门 ID，防止相机滑向父卡期间按钮从鼠标下消失 */
  pinnedPortalId?: string | null;
}

function buildScreenBezierForEdge(
  edge: ThinkingEdge,
  sourcePos: Point2D,
  sourceSize: NodeSize,
  targetPos: Point2D,
  targetSize: NodeSize,
  targetPositions: Record<string, Point2D> | undefined,
  edgeAnchorMap: ReadonlyMap<string, DistributedEdgeAnchors> | undefined,
  layoutMode: LayoutMode,
  viewport: ViewportTransform,
): ScreenCubicBezier {
  const distributed = edgeAnchorMap?.get(edge.id);
  const curvature = layoutMode === 'radial' ? 0.28 : layoutMode === 'horizontal' ? 0.34 : 0.36;

  if (distributed) {
    const baseSrc = targetPositions?.[edge.from] ?? sourcePos;
    const baseDst = targetPositions?.[edge.to] ?? targetPos;
    const shiftSrcX = sourcePos.x - baseSrc.x;
    const shiftSrcY = sourcePos.y - baseSrc.y;
    const shiftDstX = targetPos.x - baseDst.x;
    const shiftDstY = targetPos.y - baseDst.y;

    const sx = distributed.source.point.x + shiftSrcX;
    const sy = distributed.source.point.y + shiftSrcY;
    const tx = distributed.target.point.x + shiftDstX;
    const ty = distributed.target.point.y + shiftDstY;
    const bowApex =
      typeof distributed.bowApex === 'number'
        ? distributed.source.side === 'top' || distributed.source.side === 'bottom'
          ? distributed.bowApex + 0.5 * (shiftSrcY + shiftDstY)
          : distributed.bowApex + 0.5 * (shiftSrcX + shiftDstX)
        : undefined;

    const curve = computeThinkingBezierCurve({
      sourceX: sx,
      sourceY: sy,
      sourceSide: distributed.source.side,
      targetX: tx,
      targetY: ty,
      targetSide: distributed.target.side,
      curvature,
      bowApex,
    });
    return {
      p0: worldToScreen(curve.p0, viewport),
      p1: worldToScreen(curve.p1, viewport),
      p2: worldToScreen(curve.p2, viewport),
      p3: worldToScreen(curve.p3, viewport),
    };
  }

  // 无预计算分布锚点时的兜底曲线（按布局默认出/入边中点构建）
  const srcCenter = { x: sourcePos.x + sourceSize.width / 2, y: sourcePos.y + sourceSize.height / 2 };
  const dstCenter = { x: targetPos.x + targetSize.width / 2, y: targetPos.y + targetSize.height / 2 };
  let sourceSide: CardBorderSide = 'bottom';
  let targetSide: CardBorderSide = 'top';
  let sx = srcCenter.x;
  let sy = sourcePos.y + sourceSize.height;
  let tx = dstCenter.x;
  let ty = targetPos.y;

  if (layoutMode === 'horizontal') {
    sourceSide = 'right';
    targetSide = 'left';
    sx = sourcePos.x + sourceSize.width;
    sy = srcCenter.y;
    tx = targetPos.x;
    ty = dstCenter.y;
  } else if (layoutMode === 'radial') {
    const dx = dstCenter.x - srcCenter.x;
    const dy = dstCenter.y - srcCenter.y;
    if (Math.abs(dx) >= Math.abs(dy)) {
      sourceSide = dx >= 0 ? 'right' : 'left';
      targetSide = dx >= 0 ? 'left' : 'right';
      sx = dx >= 0 ? sourcePos.x + sourceSize.width : sourcePos.x;
      sy = srcCenter.y;
      tx = dx >= 0 ? targetPos.x : targetPos.x + targetSize.width;
      ty = dstCenter.y;
    } else {
      sourceSide = dy >= 0 ? 'bottom' : 'top';
      targetSide = dy >= 0 ? 'top' : 'bottom';
      sx = srcCenter.x;
      sy = dy >= 0 ? sourcePos.y + sourceSize.height : sourcePos.y;
      tx = dstCenter.x;
      ty = dy >= 0 ? targetPos.y : targetPos.y + targetSize.height;
    }
  }

  const curve = computeThinkingBezierCurve({
    sourceX: sx,
    sourceY: sy,
    sourceSide,
    targetX: tx,
    targetY: ty,
    targetSide,
    curvature,
  });
  return {
    p0: worldToScreen(curve.p0, viewport),
    p1: worldToScreen(curve.p1, viewport),
    p2: worldToScreen(curve.p2, viewport),
    p3: worldToScreen(curve.p3, viewport),
  };
}

/**
 * 计算当前聚焦/选中语义卡片全部「位于安全视野之外」的父卡片与跨分支引用源传送门列表。
 */
export function computeOffscreenEdgePortals(
  params: ComputeOffscreenPortalsParams,
): OffscreenEdgePortal[] {
  const {
    graph,
    activeNodeId,
    positions,
    targetPositions,
    measuredSizes,
    edgeAnchorMap,
    layoutMode,
    viewport,
    containerSize,
    safeInsets,
    visibleThreshold = PORTAL_VISIBLE_THRESHOLD,
    maxPortals = MAX_OFFSCREEN_PORTALS,
    pinnedPortalId = null,
  } = params;

  if (!activeNodeId || graph.nodes.length <= 1) return [];
  const safeRect = resolvePortalSafeRect(containerSize, safeInsets);
  if (!safeRect) return [];

  const nodeById = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const activeNode = nodeById.get(activeNodeId);
  if (!activeNode) return [];

  const activePos = positions[activeNode.id];
  if (!activePos) return [];
  const activeSize = getCardSize(measuredSizes, activeNode.id);
  const activeVis = computeCardVisibleRatio(activePos, activeSize, viewport, safeRect);

  // 当前焦点卡自身也完全离开视野且未处于偷看态时，不误弹与当前画面无关的传送门
  if (activeVis < ACTIVE_CARD_MIN_VISIBLE_RATIO && !pinnedPortalId) {
    return [];
  }

  interface IncomingCandidate {
    id: string;
    edge: ThinkingEdge;
    sourceNode: ThinkingNode;
    isReferenceLink: boolean;
    isOutgoingRef?: boolean;
    distanceSq: number;
  }

  const candidates: IncomingCandidate[] = [];
  const seenSourceIds = new Set<string>();
  const activeCenter = {
    x: activePos.x + activeSize.width / 2,
    y: activePos.y + activeSize.height / 2,
  };

  // 1) 最高优先级：直接父卡片树边
  if (activeNode.parent_id && nodeById.has(activeNode.parent_id)) {
    const parentNode = nodeById.get(activeNode.parent_id)!;
    const parentPos = positions[parentNode.id];
    if (parentPos) {
      const treeEdge =
        graph.edges.find(
          (e) =>
            e.from === parentNode.id &&
            e.to === activeNode.id &&
            e.edge_kind !== 'reference_link',
        ) ?? {
          id: `e_${parentNode.id}_${activeNode.id}`,
          from: parentNode.id,
          to: activeNode.id,
          relation: '',
          edge_kind: 'tree' as const,
        };
      const parentSize = getCardSize(measuredSizes, parentNode.id);
      const dx = parentPos.x + parentSize.width / 2 - activeCenter.x;
      const dy = parentPos.y + parentSize.height / 2 - activeCenter.y;
      candidates.push({
        id: `portal_${treeEdge.id}`,
        edge: treeEdge,
        sourceNode: parentNode,
        isReferenceLink: false,
        distanceSq: dx * dx + dy * dy,
      });
      seenSourceIds.add(parentNode.id);
    }
  }

  // 2) 次优先级：指向当前卡片的跨分支引用边（reference_link）
  const refCandidates: IncomingCandidate[] = [];
  for (const edge of graph.edges) {
    if (edge.to !== activeNode.id || edge.edge_kind !== 'reference_link') continue;
    if (seenSourceIds.has(edge.from)) continue;
    const srcNode = nodeById.get(edge.from);
    const srcPos = srcNode ? positions[srcNode.id] : undefined;
    if (!srcNode || !srcPos) continue;
    seenSourceIds.add(srcNode.id);
    const srcSize = getCardSize(measuredSizes, srcNode.id);
    const dx = srcPos.x + srcSize.width / 2 - activeCenter.x;
    const dy = srcPos.y + srcSize.height / 2 - activeCenter.y;
    refCandidates.push({
      id: `portal_${edge.id}`,
      edge,
      sourceNode: srcNode,
      isReferenceLink: true,
      distanceSq: dx * dx + dy * dy,
    });
  }
  refCandidates.sort((a, b) => a.distanceSq - b.distanceSq);
  candidates.push(...refCandidates);

  // 3) 第三优先级：由当前卡片发出的跨分支引用边（例如聚焦文献源/事实卡时跳转远端引用它的结论卡）
  const outgoingRefCandidates: IncomingCandidate[] = [];
  for (const edge of graph.edges) {
    if (edge.from !== activeNode.id || edge.edge_kind !== 'reference_link') continue;
    if (seenSourceIds.has(edge.to)) continue;
    const dstNode = nodeById.get(edge.to);
    const dstPos = dstNode ? positions[dstNode.id] : undefined;
    if (!dstNode || !dstPos) continue;
    seenSourceIds.add(dstNode.id);
    const dstSize = getCardSize(measuredSizes, dstNode.id);
    const dx = dstPos.x + dstSize.width / 2 - activeCenter.x;
    const dy = dstPos.y + dstSize.height / 2 - activeCenter.y;
    outgoingRefCandidates.push({
      id: `portal_out_${edge.id}`,
      edge,
      sourceNode: dstNode,
      isReferenceLink: true,
      isOutgoingRef: true,
      distanceSq: dx * dx + dy * dy,
    });
  }
  outgoingRefCandidates.sort((a, b) => a.distanceSq - b.distanceSq);
  candidates.push(...outgoingRefCandidates);

  const activeScreenCenter = worldToScreen(activeCenter, viewport);
  const rawPortals: OffscreenEdgePortal[] = [];

  for (const cand of candidates) {
    if (rawPortals.length >= maxPortals) break;
    const srcPos = positions[cand.sourceNode.id];
    if (!srcPos) continue;
    const srcSize = getCardSize(measuredSizes, cand.sourceNode.id);
    const sourceVis = computeCardVisibleRatio(srcPos, srcSize, viewport, safeRect);

    // 源卡片在安全视口内已足够清晰可见时，不显示传送门（偷看中被按住的那枚除外）
    if (sourceVis >= visibleThreshold && cand.id !== pinnedPortalId) {
      continue;
    }

    const forwardScreenCurve = cand.isOutgoingRef
      ? buildScreenBezierForEdge(
          cand.edge,
          activePos,
          activeSize,
          srcPos,
          srcSize,
          targetPositions,
          edgeAnchorMap,
          layoutMode,
          viewport,
        )
      : buildScreenBezierForEdge(
          cand.edge,
          srcPos,
          srcSize,
          activePos,
          activeSize,
          targetPositions,
          edgeAnchorMap,
          layoutMode,
          viewport,
        );
    const screenCurve: ScreenCubicBezier = cand.isOutgoingRef
      ? {
          p0: forwardScreenCurve.p3,
          p1: forwardScreenCurve.p2,
          p2: forwardScreenCurve.p1,
          p3: forwardScreenCurve.p0,
        }
      : forwardScreenCurve;
    const srcScreenCenter = worldToScreen(
      { x: srcPos.x + srcSize.width / 2, y: srcPos.y + srcSize.height / 2 },
      viewport,
    );

    const hit =
      intersectCubicBezierWithRect(screenCurve, safeRect) ??
      (() => {
        const aLeft = activePos.x * viewport.zoom + viewport.x;
        const aTop = activePos.y * viewport.zoom + viewport.y;
        const aRight = (activePos.x + activeSize.width) * viewport.zoom + viewport.x;
        const aBottom = (activePos.y + activeSize.height) * viewport.zoom + viewport.y;
        const visLeft = Math.max(aLeft, safeRect.left);
        const visRight = Math.min(aRight, safeRect.right);
        const visTop = Math.max(aTop, safeRect.top);
        const visBottom = Math.min(aBottom, safeRect.bottom);
        const origin: Point2D =
          visRight > visLeft && visBottom > visTop
            ? { x: 0.5 * (visLeft + visRight), y: 0.5 * (visTop + visBottom) }
            : activeScreenCenter;

        const sLeft = srcPos.x * viewport.zoom + viewport.x;
        const sTop = srcPos.y * viewport.zoom + viewport.y;
        const sRight = (srcPos.x + srcSize.width) * viewport.zoom + viewport.x;
        const sBottom = (srcPos.y + srcSize.height) * viewport.zoom + viewport.y;
        const aimX = clamp(origin.x, sLeft, sRight);
        const aimY = clamp(origin.y, sTop, sBottom);
        const aimTarget =
          Math.hypot(aimX - origin.x, aimY - origin.y) > 1
            ? { x: aimX, y: aimY }
            : srcScreenCenter;
        return intersectRayWithRect(origin, aimTarget, safeRect);
      })();

    const ancestors = collectNodeAncestorChain(graph.nodes, cand.sourceNode.id);
    const arrowAngleDeg = Math.round((Math.atan2(hit.dirY, hit.dirX) * 180) / Math.PI);

    rawPortals.push({
      id: cand.id,
      edgeId: cand.edge.id,
      sourceNode: cand.sourceNode,
      targetNode: activeNode,
      relation: cand.edge.relation?.trim() ?? '',
      isReferenceLink: cand.isReferenceLink,
      ...(cand.isOutgoingRef ? { isOutgoingRef: true } : {}),
      ancestors,
      ancestorDepth: ancestors.length,
      side: hit.side,
      anchorX: hit.x,
      anchorY: hit.y,
      edgeCrossX: hit.x,
      edgeCrossY: hit.y,
      arrowAngleDeg,
      sourceVisibleRatio: sourceVis,
    });
  }

  return deoverlapPortalPositions(rawPortals, safeRect);
}
