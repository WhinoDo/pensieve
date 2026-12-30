import {
  computeDistributedEdgeAnchors,
  computeThinkingBezierCurve,
  type CardBorderSide,
} from './edgeAnchors.ts';
import { CARD_HEIGHT, CARD_WIDTH, type SafeViewportPadding } from './layout.ts';
import type {
  CardKind,
  LayoutMode,
  NodeSize,
  Point2D,
  ThinkingEdge,
  ThinkingNode,
  ViewportTransform,
} from './types.ts';

export type PortDirection = CardBorderSide;
export type RailTravelDirection = 'forward' | 'backward';
export type DotRoamPresence = 'awake' | 'submerging' | 'submerged' | 'emerging';

export interface DotRoamCardBox {
  id: string;
  kind: CardKind;
  x: number;
  y: number;
  width: number;
  height: number;
  centerX: number;
  centerY: number;
}

export interface DotRoamCardPort {
  edgeId: string;
  cardId: string;
  otherNodeId: string;
  direction: RailTravelDirection;
  /** 连线与该卡片边框的精确交点（纵向/横向为端口锚点，放射为曲线穿出边框的二分精确交点） */
  point: Point2D;
  /** 进入连线滑索时的起始参数 t ∈ [0, 1] */
  startT: number;
  /** 端口所在的卡片外法向单位向量（指向卡外） */
  outwardNormal: Point2D;
  /** 端口所在边框的单位切向量 */
  borderTangent: Point2D;
  /** 该连线驶离端口后的前瞻单位方向向量（用于共享端口多分支扇出优选） */
  lookaheadDir: Point2D;
}

export interface DotRoamBezierEdge {
  id: string;
  from: string;
  to: string;
  targetKind: CardKind;
  p0: Point2D;
  p1: Point2D;
  p2: Point2D;
  p3: Point2D;
  svgPath: string;
  samples: Point2D[];
  /** 每段采样折线是否位于不透明卡片内部遮挡区之外 */
  visibleSegments: boolean[];
  arcLength: number;
}

export interface DotRoamScene {
  cardsById: Map<string, DotRoamCardBox>;
  edges: DotRoamBezierEdge[];
  edgesById: Map<string, DotRoamBezierEdge>;
  portsByCardId: Map<string, DotRoamCardPort[]>;
}

export interface DotRoamRailState {
  edgeId: string;
  direction: RailTravelDirection;
  startT: number;
  currentT: number;
  targetNodeId: string;
  elapsedMs: number;
  durationMs: number;
}

export interface MagneticTetherHint {
  edgeId: string;
  point: Point2D;
  distance: number;
}

export interface DotRoamWaterRippleState {
  mode: 'submerge' | 'emerge';
  /** 水波涟漪在画布世界坐标系中的圆心（随驻留卡片弹簧平移同步锚定在卡面同一位置） */
  origin: Point2D;
  elapsedMs: number;
  durationMs: number;
}

export interface DotOrbSurfaceVisual {
  orbOpacity: number;
  bodyScale: number;
  haloScale: number;
  haloOpacity: number;
  ambientOpacity: number;
}

export interface WaterRippleRingVisual {
  cx: number;
  cy: number;
  radius: number;
  opacity: number;
  strokeWidth: number;
}

export interface DotRoamPhysicsState {
  phase: 'free' | 'rail';
  /** 光点在卡面的沉浸显隐生命周期：常亮漫游 -> 水波沉入 -> 隐去静读 -> 水波浮出 */
  presence: DotRoamPresence;
  /** 在当前卡片无方向键输入且静止驻留的累计毫秒数 */
  idleMs: number;
  /** 当前沉入或浮出水波过渡已推进的毫秒数 */
  presenceElapsedMs: number;
  /** 归一化卡面显隐度 [0, 1]（1 为完全浮现，0 为完全沉入隐去） */
  visibility: number;
  /** 从沉入态刚被方向键唤醒时的短暂端口防误吸保护截止时间戳 */
  emergeGraceUntilMs: number;
  /** 正在扩散的同心水波涟漪状态（无涟漪时为 null） */
  waterRipple: DotRoamWaterRippleState | null;
  pos: Point2D;
  vel: Point2D;
  rail: DotRoamRailState | null;
  /** 光点当前所驻留并严格受限于其边界内的语义卡片 ID */
  activeCardId: string | null;
  /** 上一帧驻留卡片中心坐标，用于在卡片弹簧移动或切换布局时让光点随卡平滑平移 */
  activeCardAnchor: Point2D | null;
  lastVisitedNodeId: string | null;
  disarmedEdgeId: string | null;
  cooldownUntilMs: number;
  settleUntilMs: number;
  tether: MagneticTetherHint | null;
}

export type DotRoamStepEvent =
  | {
      type: 'rail_enter';
      edgeId: string;
      targetNodeId: string;
      svgPath: string;
      targetKind: CardKind;
      durationMs: number;
    }
  | {
      type: 'rail_arrive';
      edgeId: string;
      targetNodeId: string;
      landingPos: Point2D;
    }
  | {
      type: 'dot_submerge';
      cardId: string;
      origin: Point2D;
    }
  | {
      type: 'dot_emerge';
      cardId: string;
      origin: Point2D;
    };

export interface DotRoamStepResult {
  state: DotRoamPhysicsState;
  events: DotRoamStepEvent[];
}

const BEZIER_SAMPLE_SEGMENTS = 24;
/** 光点外环视觉半径（7.5px + 半线宽 1.1px），用于卡片内壁严格退让使整颗光点永不越出卡片边框。 */
export const DOT_CONFINEMENT_INSET = 8.5;
/** 语义卡片 CSS 圆角半径（.tg-card --tg-card-radius: 8px），用于水波裁剪与四角圆弧裁切。 */
export const CARD_CORNER_RADIUS = 8;
/** 卡片内移动最大世界速度（不随缩放置大，确保单次轻按方向键步长约 4~9px、松手即停）。 */
export const BASE_CARD_SPEED_PX_S = 108;
const BOOST_MULTIPLIER = 1.75;
const ACCEL_RATE = 22;
const BRAKE_RATE = 52;
/** 光点触碰卡片边框连线端口的法向触发深度（内壁距边框 8.5px，需真正贴近卡片边缘才入线）。 */
export const PORT_NORMAL_DEPTH = 12.5;
/** 光点触碰卡片边框连线端口的沿边半宽（±13px 门洞 < 最小端口间隔 28px/36px，端口触发区彼此严格互不重叠）。 */
export const PORT_TANGENT_HALF_WIDTH = 13;
const PORT_TETHER_RADIUS = 38;
const RAIL_COOLDOWN_MS = 240;
const ARRIVAL_SETTLE_MS = 130;
/** 光点在卡片上静止驻留超过该时长后自动如水波般沉入卡片隐去，让用户沉浸阅读不受打扰。 */
export const DOT_IDLE_SUBMERGE_DELAY_MS = 2200;
/** 光点沉入卡面的水波消散时长（舒缓渐隐，避免眼角余光突兀闪烁）。 */
export const DOT_SUBMERGE_DURATION_MS = 620;
/** 按下方向键时光点破水浮出的涟漪时长（初段迅速显形，同心水波自然外扩）。 */
export const DOT_EMERGE_DURATION_MS = 460;
/** 从隐去态被方向键唤醒后的短暂端口防误吸窗口，确保先在当前卡面浮现水波而不会一帧盲飞出卡。 */
export const DOT_EMERGE_PORT_GRACE_MS = 180;
/** 同心水波涟漪环数量（固定对象池大小，零运行时 DOM 分配）。 */
export const WATER_RIPPLE_RING_COUNT = 3;

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function roundCoord(val: number): number {
  return Math.round(val * 10) / 10;
}

export function evalCubicBezier(
  curve: Pick<DotRoamBezierEdge, 'p0' | 'p1' | 'p2' | 'p3'>,
  tRaw: number,
): Point2D {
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

export function evalCubicBezierTangent(
  curve: Pick<DotRoamBezierEdge, 'p0' | 'p1' | 'p2' | 'p3'>,
  tRaw: number,
): Point2D {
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

/**
 * 将光点严格约束在当前语义卡片的圆角矩形安全内壁中，保证含外环（r = 8.5px）绝不越出卡片四边与四角圆弧。
 */
export function clampPointInsideCard(
  pt: Point2D,
  card: DotRoamCardBox,
  inset = DOT_CONFINEMENT_INSET,
): { point: Point2D; clampedX: boolean; clampedY: boolean } {
  const safeInsetX = Math.min(inset, Math.max(0, card.width * 0.5 - 0.5));
  const safeInsetY = Math.min(inset, Math.max(0, card.height * 0.5 - 0.5));
  const minX = card.x + safeInsetX;
  const maxX = card.x + card.width - safeInsetX;
  const minY = card.y + safeInsetY;
  const maxY = card.y + card.height - safeInsetY;

  let x = clamp(pt.x, minX, maxX);
  let y = clamp(pt.y, minY, maxY);
  let clampedX = x !== pt.x;
  let clampedY = y !== pt.y;

  // 四角圆弧裁切：卡片圆角 R = CARD_CORNER_RADIUS（8px），内壁有效圆弧半径 R_in = max(0, R - inset)
  const innerRadius = Math.max(0, CARD_CORNER_RADIUS - Math.min(safeInsetX, safeInsetY));
  if (innerRadius > 0.1) {
    const coreMinX = minX + innerRadius;
    const coreMaxX = maxX - innerRadius;
    const coreMinY = minY + innerRadius;
    const coreMaxY = maxY - innerRadius;
    if (coreMinX < coreMaxX && coreMinY < coreMaxY) {
      let cornerCx: number | null = null;
      let cornerCy: number | null = null;
      if (x < coreMinX && y < coreMinY) {
        cornerCx = coreMinX;
        cornerCy = coreMinY;
      } else if (x > coreMaxX && y < coreMinY) {
        cornerCx = coreMaxX;
        cornerCy = coreMinY;
      } else if (x < coreMinX && y > coreMaxY) {
        cornerCx = coreMinX;
        cornerCy = coreMaxY;
      } else if (x > coreMaxX && y > coreMaxY) {
        cornerCx = coreMaxX;
        cornerCy = coreMaxY;
      }
      if (cornerCx !== null && cornerCy !== null) {
        const dx = x - cornerCx;
        const dy = y - cornerCy;
        const dist = Math.hypot(dx, dy);
        if (dist > innerRadius && dist > 1e-6) {
          const scale = innerRadius / dist;
          x = cornerCx + dx * scale;
          y = cornerCy + dy * scale;
          clampedX = true;
          clampedY = true;
        }
      }
    }
  }

  return { point: { x, y }, clampedX, clampedY };
}

function borderVectorsForSide(side: PortDirection): {
  outwardNormal: Point2D;
  borderTangent: Point2D;
} {
  switch (side) {
    case 'top':
      return { outwardNormal: { x: 0, y: -1 }, borderTangent: { x: 1, y: 0 } };
    case 'bottom':
      return { outwardNormal: { x: 0, y: 1 }, borderTangent: { x: 1, y: 0 } };
    case 'left':
      return { outwardNormal: { x: -1, y: 0 }, borderTangent: { x: 0, y: 1 } };
    case 'right':
      return { outwardNormal: { x: 1, y: 0 }, borderTangent: { x: 0, y: 1 } };
  }
}

function computeLookaheadDirection(
  edge: Pick<DotRoamBezierEdge, 'p0' | 'p1' | 'p2' | 'p3'>,
  startT: number,
  direction: RailTravelDirection,
  fallbackNormal: Point2D,
): Point2D {
  const lookT =
    direction === 'forward'
      ? Math.min(1, startT + 0.36)
      : Math.max(0, startT - 0.36);
  const startPt = evalCubicBezier(edge, startT);
  const lookPt = evalCubicBezier(edge, lookT);
  let dx = lookPt.x - startPt.x;
  let dy = lookPt.y - startPt.y;
  let len = Math.hypot(dx, dy);
  if (len < 1) {
    dx = direction === 'forward' ? edge.p3.x - edge.p0.x : edge.p0.x - edge.p3.x;
    dy = direction === 'forward' ? edge.p3.y - edge.p0.y : edge.p0.y - edge.p3.y;
    len = Math.hypot(dx, dy);
  }
  if (len < 1e-4) return fallbackNormal;
  return { x: dx / len, y: dy / len };
}

/**
 * 构建当前可见思考图谱的光点场景（复用 edgeAnchors 统一最小间隔端口分布，确保渲染连线、端口圆点与滑索轨迹逐像素一致）。
 */
export function buildDotRoamScene(
  nodes: readonly ThinkingNode[],
  edges: readonly ThinkingEdge[],
  positions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  layoutMode: LayoutMode,
): DotRoamScene {
  const cardsById = new Map<string, DotRoamCardBox>();
  const portsByCardId = new Map<string, DotRoamCardPort[]>();

  for (const node of nodes) {
    const pos = positions[node.id] ?? { x: 0, y: 0 };
    const size = measuredSizes?.[node.id];
    const width = size && Number.isFinite(size.width) && size.width > 0 ? size.width : CARD_WIDTH;
    const height =
      size && Number.isFinite(size.height) && size.height > 0 ? size.height : CARD_HEIGHT;
    cardsById.set(node.id, {
      id: node.id,
      kind: node.kind,
      x: pos.x,
      y: pos.y,
      width,
      height,
      centerX: pos.x + width / 2,
      centerY: pos.y + height / 2,
    });
    portsByCardId.set(node.id, []);
  }

  const nodeById = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const anchorMap = computeDistributedEdgeAnchors(
    nodes,
    edges,
    positions,
    measuredSizes,
    layoutMode,
  );
  const bezierEdges: DotRoamBezierEdge[] = [];
  const edgesById = new Map<string, DotRoamBezierEdge>();
  const curvature = layoutMode === 'radial' ? 0.28 : layoutMode === 'horizontal' ? 0.34 : 0.36;

  for (const edge of edges) {
    const distributed = anchorMap.get(edge.id);
    const targetNode = nodeById.get(edge.to);
    if (!distributed || !targetNode) continue;

    const p0 = distributed.source.point;
    const p3 = distributed.target.point;
    const sourcePos = distributed.source.side;
    const targetPos = distributed.target.side;
    const computedCurve = computeThinkingBezierCurve({
      sourceX: p0.x,
      sourceY: p0.y,
      sourceSide: sourcePos,
      targetX: p3.x,
      targetY: p3.y,
      targetSide: targetPos,
      curvature,
      bowApex: distributed.bowApex,
    });
    const p1 = computedCurve.p1;
    const p2 = computedCurve.p2;
    const curveBase = { p0, p1, p2, p3 };

    const samples: Point2D[] = [];
    for (let i = 0; i <= BEZIER_SAMPLE_SEGMENTS; i += 1) {
      samples.push(evalCubicBezier(curveBase, i / BEZIER_SAMPLE_SEGMENTS));
    }

    const visibleSegments: boolean[] = [];
    let arcLength = 0;
    for (let i = 0; i < BEZIER_SAMPLE_SEGMENTS; i += 1) {
      const a = samples[i]!;
      const b = samples[i + 1]!;
      arcLength += Math.hypot(b.x - a.x, b.y - a.y);
      visibleSegments.push(true);
    }

    const svgPath = `M${roundCoord(p0.x)},${roundCoord(p0.y)} C${roundCoord(p1.x)},${roundCoord(p1.y)} ${roundCoord(p2.x)},${roundCoord(p2.y)} ${roundCoord(p3.x)},${roundCoord(p3.y)}`;
    const built: DotRoamBezierEdge = {
      id: edge.id,
      from: edge.from,
      to: edge.to,
      targetKind: targetNode.kind,
      p0,
      p1,
      p2,
      p3,
      svgPath,
      samples,
      visibleSegments,
      arcLength: Math.max(1, arcLength),
    };
    bezierEdges.push(built);
    edgesById.set(built.id, built);

    const srcVecs = borderVectorsForSide(sourcePos);
    portsByCardId.get(edge.from)?.push({
      edgeId: edge.id,
      cardId: edge.from,
      otherNodeId: edge.to,
      direction: 'forward',
      point: p0,
      startT: 0,
      outwardNormal: srcVecs.outwardNormal,
      borderTangent: srcVecs.borderTangent,
      lookaheadDir: computeLookaheadDirection(curveBase, 0, 'forward', srcVecs.outwardNormal),
    });

    const dstVecs = borderVectorsForSide(targetPos);
    portsByCardId.get(edge.to)?.push({
      edgeId: edge.id,
      cardId: edge.to,
      otherNodeId: edge.from,
      direction: 'backward',
      point: p3,
      startT: 1,
      outwardNormal: dstVecs.outwardNormal,
      borderTangent: dstVecs.borderTangent,
      lookaheadDir: computeLookaheadDirection(curveBase, 1, 'backward', dstVecs.outwardNormal),
    });
  }

  return {
    cardsById,
    edges: bezierEdges,
    edgesById,
    portsByCardId,
  };
}

/**
 * 计算点到二维线段 a0->a1 的最短距离，防止单帧移动越过卡片边缘的连线端口。
 */
export function pointToSegmentDistance(
  pt: Point2D,
  a0: Point2D,
  a1: Point2D,
): { distance: number; sOnA: number; closestOnA: Point2D } {
  const dx = a1.x - a0.x;
  const dy = a1.y - a0.y;
  const lenSq = dx * dx + dy * dy;
  if (lenSq < 1e-8) {
    return {
      distance: Math.hypot(pt.x - a0.x, pt.y - a0.y),
      sOnA: 0,
      closestOnA: a0,
    };
  }
  const s = clamp(((pt.x - a0.x) * dx + (pt.y - a0.y) * dy) / lenSq, 0, 1);
  const cx = a0.x + s * dx;
  const cy = a0.y + s * dy;
  return {
    distance: Math.hypot(pt.x - cx, pt.y - cy),
    sOnA: s,
    closestOnA: { x: cx, y: cy },
  };
}

/**
 * 二维线段 a0->a1 与 b0->b1 的精确最短距离。
 */
export function segmentToSegmentDistance(
  a0: Point2D,
  a1: Point2D,
  b0: Point2D,
  b1: Point2D,
): { distance: number; sOnA: number; sOnB: number; pointOnB: Point2D } {
  const ux = a1.x - a0.x;
  const uy = a1.y - a0.y;
  const vx = b1.x - b0.x;
  const vy = b1.y - b0.y;
  const wx = a0.x - b0.x;
  const wy = a0.y - b0.y;

  const a = ux * ux + uy * uy;
  const b = ux * vx + uy * vy;
  const c = vx * vx + vy * vy;
  const d = ux * wx + uy * wy;
  const e = vx * wx + vy * wy;
  const denom = a * c - b * b;

  let sN: number;
  let sD = denom;
  let tN: number;
  let tD = denom;

  if (denom < 1e-8) {
    sN = 0;
    sD = 1;
    tN = e;
    tD = c;
  } else {
    sN = b * e - c * d;
    tN = a * e - b * d;
    if (sN < 0) {
      sN = 0;
      tN = e;
      tD = c;
    } else if (sN > sD) {
      sN = sD;
      tN = e + b;
      tD = c;
    }
  }

  if (tN < 0) {
    tN = 0;
    if (-d < 0) {
      sN = 0;
    } else if (-d > a) {
      sN = sD;
    } else {
      sN = -d;
      sD = a;
    }
  } else if (tN > tD) {
    tN = tD;
    if (-d + b < 0) {
      sN = 0;
    } else if (-d + b > a) {
      sN = sD;
    } else {
      sN = -d + b;
      sD = a;
    }
  }

  const sc = Math.abs(sN) < 1e-8 || sD < 1e-8 ? 0 : sN / sD;
  const tc = Math.abs(tN) < 1e-8 || tD < 1e-8 ? 0 : tN / tD;

  const pxA = a0.x + sc * ux;
  const pyA = a0.y + sc * uy;
  const pxB = b0.x + tc * vx;
  const pyB = b0.y + tc * vy;

  return {
    distance: Math.hypot(pxA - pxB, pyA - pyB),
    sOnA: sc,
    sOnB: tc,
    pointOnB: { x: pxB, y: pyB },
  };
}

/**
 * 判定光点沿某条连线的穿梭方向（forward: t -> 1 子节点，backward: t -> 0 父节点）。
 */
export function resolveRailTravelDirection(
  edge: DotRoamBezierEdge,
  t0: number,
  velocity: Point2D,
  lastVisitedNodeId: string | null,
): RailTravelDirection {
  if (t0 <= 0.18 && lastVisitedNodeId === edge.from) {
    return 'forward';
  }
  if (t0 >= 0.82 && lastVisitedNodeId === edge.to) {
    return 'backward';
  }

  const speed = Math.hypot(velocity.x, velocity.y);
  if (speed > 1e-3) {
    const vx = velocity.x / speed;
    const vy = velocity.y / speed;
    const tan = evalCubicBezierTangent(edge, t0);
    const tanLen = Math.hypot(tan.x, tan.y);
    const tx = tanLen > 1e-4 ? tan.x / tanLen : 0;
    const ty = tanLen > 1e-4 ? tan.y / tanLen : 0;

    const chordDx = edge.p3.x - edge.p0.x;
    const chordDy = edge.p3.y - edge.p0.y;
    const chordLen = Math.hypot(chordDx, chordDy);
    const cx = chordLen > 1e-4 ? chordDx / chordLen : tx;
    const cy = chordLen > 1e-4 ? chordDy / chordLen : ty;

    const blendX = 0.7 * tx + 0.3 * cx;
    const blendY = 0.7 * ty + 0.3 * cy;
    const blendLen = Math.hypot(blendX, blendY);
    if (blendLen > 1e-4) {
      const align = (vx * blendX + vy * blendY) / blendLen;
      if (Math.abs(align) >= 0.14) {
        return align >= 0 ? 'forward' : 'backward';
      }
    }
  }

  if (lastVisitedNodeId === edge.from) return 'forward';
  if (lastVisitedNodeId === edge.to) return 'backward';
  return 'forward';
}

/** 计算光点沿三次贝塞尔连线滑行的时长（较初版减慢一半：340~640ms，减少动效模式下为 0ms）。 */
export function computeRailTravelDurationMs(remLen: number, reducedMotion = false): number {
  if (reducedMotion) return 0;
  return clamp(Math.round(300 + 0.64 * Math.max(0, remLen)), 340, 640);
}

/** 卡片内移动速率（固定世界尺度，确保无论画布缩放多少，单次轻按方向键均为约 6~11px 的细腻微步）。 */
export function computeFreeMoveSpeed(_zoom = 1, boost = false): number {
  return BASE_CARD_SPEED_PX_S * (boost ? BOOST_MULTIPLIER : 1);
}

export function createInitialDotRoamState(
  initialPos: Point2D,
  initialNodeId: string | null,
  initialCardAnchor?: Point2D | null,
): DotRoamPhysicsState {
  const anchor =
    initialCardAnchor !== undefined
      ? initialCardAnchor
      : initialNodeId
        ? { x: initialPos.x, y: initialPos.y }
        : null;
  return {
    phase: 'free',
    presence: 'awake',
    idleMs: 0,
    presenceElapsedMs: 0,
    visibility: 1,
    emergeGraceUntilMs: 0,
    waterRipple: null,
    pos: { x: initialPos.x, y: initialPos.y },
    vel: { x: 0, y: 0 },
    rail: null,
    activeCardId: initialNodeId,
    activeCardAnchor: anchor ? { x: anchor.x, y: anchor.y } : null,
    lastVisitedNodeId: initialNodeId,
    disarmedEdgeId: null,
    cooldownUntilMs: 0,
    settleUntilMs: 0,
    tether: null,
  };
}

interface WaterWaveSpec {
  startP: number;
  endP: number;
  rStart: number;
  rEnd: number;
  peakOpacity: number;
  swStart: number;
  swEnd: number;
}

const SUBMERGE_WAVE_SPECS: readonly WaterWaveSpec[] = [
  { startP: 0.0, endP: 0.86, rStart: 7.4, rEnd: 31.0, peakOpacity: 0.66, swStart: 2.0, swEnd: 0.5 },
  { startP: 0.16, endP: 0.94, rStart: 5.4, rEnd: 22.0, peakOpacity: 0.48, swStart: 1.6, swEnd: 0.42 },
  { startP: 0.32, endP: 1.0, rStart: 3.2, rEnd: 13.5, peakOpacity: 0.36, swStart: 1.25, swEnd: 0.35 },
];

const EMERGE_WAVE_SPECS: readonly WaterWaveSpec[] = [
  { startP: 0.0, endP: 0.84, rStart: 3.8, rEnd: 30.0, peakOpacity: 0.72, swStart: 2.15, swEnd: 0.55 },
  { startP: 0.15, endP: 0.93, rStart: 5.0, rEnd: 21.5, peakOpacity: 0.52, swStart: 1.65, swEnd: 0.45 },
  { startP: 0.3, endP: 1.0, rStart: 6.2, rEnd: 14.5, peakOpacity: 0.36, swStart: 1.25, swEnd: 0.35 },
];

function submergeVisibilityCurve(pRaw: number): number {
  const p = clamp(pRaw, 0, 1);
  return Math.pow(1 - p, 1.65);
}

function emergeVisibilityCurve(pRaw: number): number {
  const p = clamp(pRaw, 0, 1);
  return 1 - Math.pow(1 - p, 2.4);
}

function invertEmergeVisibility(visibilityRaw: number): number {
  const v = clamp(visibilityRaw, 0, 1);
  return 1 - Math.pow(1 - v, 1 / 2.4);
}

/**
 * 计算光点在卡面水波沉入/浮出生命周期中的视觉形变与透明度包络（四态边界 C0 连续）。
 */
export function computeOrbSurfaceVisual(
  state: Pick<DotRoamPhysicsState, 'presence' | 'presenceElapsedMs' | 'visibility'>,
  reducedMotion = false,
): DotOrbSurfaceVisual {
  switch (state.presence) {
    case 'awake':
      return {
        orbOpacity: 1,
        bodyScale: 1,
        haloScale: 1,
        haloOpacity: 1,
        ambientOpacity: 1,
      };
    case 'submerged':
      return {
        orbOpacity: 0,
        bodyScale: reducedMotion ? 1 : 0.28,
        haloScale: reducedMotion ? 1 : 1.38,
        haloOpacity: 0,
        ambientOpacity: 0,
      };
    case 'submerging': {
      const p = clamp(state.presenceElapsedMs / DOT_SUBMERGE_DURATION_MS, 0, 1);
      return {
        orbOpacity: clamp(state.visibility, 0, 1),
        bodyScale: reducedMotion ? 1 : 1 - 0.72 * p * p,
        haloScale: reducedMotion ? 1 : 1 + 0.38 * (1 - (1 - p) * (1 - p)),
        haloOpacity: Math.pow(1 - p, 1.35),
        ambientOpacity: Math.pow(1 - p, 1.5),
      };
    }
    case 'emerging': {
      const p = clamp(state.presenceElapsedMs / DOT_EMERGE_DURATION_MS, 0, 1);
      return {
        orbOpacity: clamp(state.visibility, 0, 1),
        bodyScale: reducedMotion ? 1 : 1 - 0.72 * Math.pow(1 - p, 1.8) * Math.cos(3.4 * p),
        haloScale: reducedMotion ? 1 : 1 + 0.38 * Math.pow(1 - p, 2),
        haloOpacity: 1 - Math.pow(1 - p, 2),
        ambientOpacity: 1 - Math.pow(1 - p, 1.8),
      };
    }
  }
}

/**
 * 计算沉入或浮出阶段的 3 道错峰同心水波涟漪几何参数（半径外扩减速、线宽随周长自然摊薄）。
 */
export function computeWaterRippleRings(
  ripple: DotRoamWaterRippleState | null,
  reducedMotion = false,
): WaterRippleRingVisual[] {
  if (!ripple || reducedMotion || ripple.durationMs <= 0) return [];
  const globalP = clamp(ripple.elapsedMs / ripple.durationMs, 0, 1);
  if (globalP >= 1) return [];

  const specs = ripple.mode === 'submerge' ? SUBMERGE_WAVE_SPECS : EMERGE_WAVE_SPECS;
  const cx = roundCoord(ripple.origin.x);
  const cy = roundCoord(ripple.origin.y);
  const rings: WaterRippleRingVisual[] = [];

  for (const spec of specs) {
    if (globalP <= spec.startP || globalP >= spec.endP) continue;
    const u = (globalP - spec.startP) / (spec.endP - spec.startP);
    const easedR = 1 - Math.pow(1 - u, 2.7);
    const fadeIn = Math.min(1, u / 0.16);
    const fadeOut = Math.pow(1 - u, 1.65);
    const opacity = spec.peakOpacity * fadeIn * fadeOut;
    if (opacity <= 0.005) continue;
    rings.push({
      cx,
      cy,
      radius: spec.rStart + (spec.rEnd - spec.rStart) * easedR,
      opacity,
      strokeWidth: spec.swStart + (spec.swEnd - spec.swStart) * easedR,
    });
  }

  return rings;
}

function findFallbackCard(scene: DotRoamScene, pos: Point2D): DotRoamCardBox | null {
  let best: DotRoamCardBox | null = null;
  let bestDist = Number.POSITIVE_INFINITY;
  for (const card of scene.cardsById.values()) {
    const d = Math.hypot(card.centerX - pos.x, card.centerY - pos.y);
    if (d < bestDist) {
      bestDist = d;
      best = card;
    }
  }
  return best;
}

function railProgressEase(uRaw: number): number {
  const u = clamp(uRaw, 0, 1);
  return 0.28 * u + 0.72 * (1 - Math.pow(1 - u, 3));
}

const RAIL_HANDOFF_SPLIT = 0.84;
const RAIL_EASE_AT_SPLIT = railProgressEase(RAIL_HANDOFF_SPLIT);

/**
 * 单步推进光点物理状态机：
 * - `free` 态：光点严格限制在当前驻留语义卡片的圆角矩形安全内壁中，永不飞出卡片；
 *   单次点按方向键以细腻小步长移动；贴近卡片边缘的连线端口且朝向端口施力时立即进入连线滑索态。
 * - `rail` 态：沿三次贝塞尔连线高速穿梭至对端目标语义卡片，并在末端平滑泊入目标卡片中心。
 */
export function stepDotRoamPhysics(
  state: DotRoamPhysicsState,
  inputVector: Point2D,
  scene: DotRoamScene,
  dtSecRaw: number,
  nowMs: number,
  zoom = 1,
  options: {
    boost?: boolean;
    reducedMotion?: boolean;
    paused?: boolean;
    idleSubmergeDelayMs?: number;
  } = {},
): DotRoamStepResult {
  const dt = clamp(Number.isFinite(dtSecRaw) && dtSecRaw > 0 ? dtSecRaw : 1 / 60, 0.001, 0.05);
  const dtMs = dt * 1000;
  const reducedMotion = Boolean(options.reducedMotion);
  const paused = Boolean(options.paused);
  const idleSubmergeDelayMs =
    options.idleSubmergeDelayMs !== undefined && options.idleSubmergeDelayMs >= 0
      ? options.idleSubmergeDelayMs
      : DOT_IDLE_SUBMERGE_DELAY_MS;
  const events: DotRoamStepEvent[] = [];

  // 1) 连线滑索穿梭态：沿三次贝塞尔曲线高速推进并在末端顺滑泊入目标卡片中心
  if (state.phase === 'rail' && state.rail) {
    const rail = state.rail;
    const edge = scene.edgesById.get(rail.edgeId);
    const targetCard = scene.cardsById.get(rail.targetNodeId);
    if (!edge || !targetCard) {
      const fallback = findFallbackCard(scene, state.pos);
      const fallbackPos = fallback
        ? clampPointInsideCard(state.pos, fallback).point
        : state.pos;
      return {
        state: {
          ...state,
          phase: 'free',
          presence: 'awake',
          idleMs: 0,
          presenceElapsedMs: 0,
          visibility: 1,
          emergeGraceUntilMs: 0,
          waterRipple: null,
          pos: fallbackPos,
          vel: { x: 0, y: 0 },
          rail: null,
          activeCardId: fallback?.id ?? null,
          activeCardAnchor: fallback ? { x: fallback.centerX, y: fallback.centerY } : null,
          tether: null,
        },
        events,
      };
    }

    const nextElapsed = rail.elapsedMs + dtMs;
    const u = rail.durationMs <= 0 ? 1 : clamp(nextElapsed / rail.durationMs, 0, 1);
    const endT = rail.direction === 'forward' ? 1 : 0;
    const landingPos: Point2D = { x: targetCard.centerX, y: targetCard.centerY };

    if (u >= 1 || reducedMotion) {
      events.push({
        type: 'rail_arrive',
        edgeId: edge.id,
        targetNodeId: rail.targetNodeId,
        landingPos,
      });
      return {
        state: {
          phase: 'free',
          presence: 'awake',
          idleMs: 0,
          presenceElapsedMs: 0,
          visibility: 1,
          emergeGraceUntilMs: 0,
          waterRipple: null,
          pos: landingPos,
          vel: { x: 0, y: 0 },
          rail: null,
          activeCardId: rail.targetNodeId,
          activeCardAnchor: landingPos,
          lastVisitedNodeId: rail.targetNodeId,
          disarmedEdgeId: edge.id,
          cooldownUntilMs: nowMs + RAIL_COOLDOWN_MS,
          settleUntilMs: nowMs + ARRIVAL_SETTLE_MS,
          tether: null,
        },
        events,
      };
    }

    const eased = railProgressEase(u);
    let nextPos: Point2D;
    let currentT: number;
    if (u < RAIL_HANDOFF_SPLIT) {
      const curveRatio = clamp(eased / RAIL_EASE_AT_SPLIT, 0, 1);
      currentT = rail.startT + (endT - rail.startT) * curveRatio;
      nextPos = evalCubicBezier(edge, currentT);
    } else {
      currentT = endT;
      const portEnd = evalCubicBezier(edge, endT);
      const dockRatio = clamp((u - RAIL_HANDOFF_SPLIT) / (1 - RAIL_HANDOFF_SPLIT), 0, 1);
      const smoothDock = dockRatio * dockRatio * (3 - 2 * dockRatio);
      nextPos = {
        x: portEnd.x + (landingPos.x - portEnd.x) * smoothDock,
        y: portEnd.y + (landingPos.y - portEnd.y) * smoothDock,
      };
    }

    return {
      state: {
        ...state,
        presence: 'awake',
        idleMs: 0,
        presenceElapsedMs: 0,
        visibility: 1,
        emergeGraceUntilMs: 0,
        waterRipple: null,
        pos: nextPos,
        vel: { x: 0, y: 0 },
        rail: {
          ...rail,
          currentT,
          elapsedMs: nextElapsed,
        },
        tether: null,
      },
      events,
    };
  }

  // 2) 卡内自由漫游态：先锚定当前卡片（跟随卡片弹簧移动/切布局），再严格裁切在卡片圆角内壁中
  const activeCard =
    (state.activeCardId ? scene.cardsById.get(state.activeCardId) : undefined) ??
    (state.lastVisitedNodeId ? scene.cardsById.get(state.lastVisitedNodeId) : undefined) ??
    findFallbackCard(scene, state.pos);

  if (!activeCard) {
    return {
      state: {
        ...state,
        vel: { x: 0, y: 0 },
        tether: null,
      },
      events,
    };
  }

  const cardShiftX =
    state.activeCardId === activeCard.id && state.activeCardAnchor
      ? activeCard.centerX - state.activeCardAnchor.x
      : 0;
  const cardShiftY =
    state.activeCardId === activeCard.id && state.activeCardAnchor
      ? activeCard.centerY - state.activeCardAnchor.y
      : 0;

  const shiftedPrevPos: Point2D =
    state.activeCardId === activeCard.id && state.activeCardAnchor
      ? {
          x: state.pos.x + cardShiftX,
          y: state.pos.y + cardShiftY,
        }
      : { x: activeCard.centerX, y: activeCard.centerY };
  const prevPos = clampPointInsideCard(shiftedPrevPos, activeCard).point;
  const nextAnchor: Point2D = { x: activeCard.centerX, y: activeCard.centerY };

  let nextWaterRipple: DotRoamWaterRippleState | null = state.waterRipple
    ? {
        ...state.waterRipple,
        origin:
          state.activeCardId === activeCard.id && state.activeCardAnchor
            ? clampPointInsideCard(
                {
                  x: state.waterRipple.origin.x + cardShiftX,
                  y: state.waterRipple.origin.y + cardShiftY,
                },
                activeCard,
              ).point
            : prevPos,
        elapsedMs: state.waterRipple.elapsedMs + dtMs,
      }
    : null;
  if (nextWaterRipple && (reducedMotion || nextWaterRipple.elapsedMs >= nextWaterRipple.durationMs)) {
    nextWaterRipple = null;
  }

  const rawLen = Math.hypot(inputVector.x, inputVector.y);
  const rawInputActive = !paused && rawLen > 1e-3;

  // 若光点已完全沉入隐去且当前未按下方向键，保持静默随卡锚定，零端口干扰
  if (state.presence === 'submerged' && !rawInputActive) {
    return {
      state: {
        ...state,
        phase: 'free',
        presence: 'submerged',
        presenceElapsedMs: 0,
        visibility: 0,
        waterRipple: null,
        pos: prevPos,
        vel: { x: 0, y: 0 },
        rail: null,
        activeCardId: activeCard.id,
        activeCardAnchor: nextAnchor,
        tether: null,
      },
      events,
    };
  }

  let nextPresence: DotRoamPresence = state.presence;
  let nextIdleMs = state.idleMs;
  let nextPresenceElapsedMs = state.presenceElapsedMs;
  let nextVisibility = state.visibility;
  let nextEmergeGraceUntilMs = state.emergeGraceUntilMs;

  // 处理方向键唤醒（从已沉入或正在沉入态破水浮出）
  if (rawInputActive && (state.presence === 'submerged' || state.presence === 'submerging')) {
    nextIdleMs = 0;
    const wasDeeplySunk = state.presence === 'submerged' || state.visibility < 0.65;
    if (state.presence === 'submerged' || state.visibility < 0.35) {
      nextEmergeGraceUntilMs = reducedMotion ? 0 : nowMs + DOT_EMERGE_PORT_GRACE_MS;
    }
    if (wasDeeplySunk) {
      events.push({
        type: 'dot_emerge',
        cardId: activeCard.id,
        origin: prevPos,
      });
    }
    if (reducedMotion) {
      nextPresence = 'awake';
      nextPresenceElapsedMs = 0;
      nextVisibility = 1;
      nextWaterRipple = null;
    } else {
      const startRatio = state.presence === 'submerged' ? 0 : invertEmergeVisibility(state.visibility);
      nextPresence = 'emerging';
      nextPresenceElapsedMs = startRatio * DOT_EMERGE_DURATION_MS;
      nextVisibility = emergeVisibilityCurve(startRatio);
      if (wasDeeplySunk || !nextWaterRipple || nextWaterRipple.mode !== 'emerge') {
        nextWaterRipple = {
          mode: 'emerge',
          origin: prevPos,
          elapsedMs: 0,
          durationMs: DOT_EMERGE_DURATION_MS,
        };
      }
    }
  } else if (nextPresence === 'emerging') {
    if (rawInputActive) {
      nextIdleMs = 0;
    }
    const elapsed = state.presenceElapsedMs + dtMs;
    if (reducedMotion || elapsed >= DOT_EMERGE_DURATION_MS) {
      nextPresence = 'awake';
      nextPresenceElapsedMs = 0;
      nextVisibility = 1;
    } else {
      nextPresenceElapsedMs = elapsed;
      nextVisibility = emergeVisibilityCurve(elapsed / DOT_EMERGE_DURATION_MS);
    }
  }

  const inSettle = nowMs < state.settleUntilMs;
  const hasInput = !inSettle && rawInputActive;
  const normDir: Point2D = hasInput
    ? { x: inputVector.x / rawLen, y: inputVector.y / rawLen }
    : { x: 0, y: 0 };

  const maxSpeed = computeFreeMoveSpeed(zoom, options.boost);
  const targetVel: Point2D = {
    x: normDir.x * maxSpeed,
    y: normDir.y * maxSpeed,
  };
  const decay = Math.exp(-(hasInput ? ACCEL_RATE : BRAKE_RATE) * dt);
  const nextVel: Point2D = {
    x: targetVel.x + (state.vel.x - targetVel.x) * decay,
    y: targetVel.y + (state.vel.y - targetVel.y) * decay,
  };
  if (!hasInput && Math.hypot(nextVel.x, nextVel.y) < 1.5) {
    nextVel.x = 0;
    nextVel.y = 0;
  }

  const rawNextPos: Point2D = {
    x: prevPos.x + nextVel.x * dt,
    y: prevPos.y + nextVel.y * dt,
  };
  const clamped = clampPointInsideCard(rawNextPos, activeCard);
  let nextPos = clamped.point;
  // 贴壁时立即清空垂直于壁面的残留速度，避免拐角/松手反弹或反向离壁延迟
  if (clamped.clampedX) nextVel.x = 0;
  if (clamped.clampedY) nextVel.y = 0;

  const cardPorts = scene.portsByCardId.get(activeCard.id) ?? [];

  // 检查防回吸冷却：冷却期满且离开原端口门洞后重新武装，允许主动反向滑回上一张卡片
  let disarmedEdgeId = state.disarmedEdgeId;
  if (disarmedEdgeId) {
    const disarmedPort = cardPorts.find((p) => p.edgeId === disarmedEdgeId);
    if (!disarmedPort) {
      disarmedEdgeId = null;
    } else {
      const normalDist = Math.abs(
        (disarmedPort.point.x - nextPos.x) * disarmedPort.outwardNormal.x +
          (disarmedPort.point.y - nextPos.y) * disarmedPort.outwardNormal.y,
      );
      const tangentDist = Math.abs(
        (nextPos.x - disarmedPort.point.x) * disarmedPort.borderTangent.x +
          (nextPos.y - disarmedPort.point.y) * disarmedPort.borderTangent.y,
      );
      const prevNormalDist = Math.abs(
        (disarmedPort.point.x - prevPos.x) * disarmedPort.outwardNormal.x +
          (disarmedPort.point.y - prevPos.y) * disarmedPort.outwardNormal.y,
      );
      const prevTangentDist = Math.abs(
        (prevPos.x - disarmedPort.point.x) * disarmedPort.borderTangent.x +
          (prevPos.y - disarmedPort.point.y) * disarmedPort.borderTangent.y,
      );
      const outsidePortGate =
        normalDist > PORT_NORMAL_DEPTH + 2 ||
        tangentDist > PORT_TANGENT_HALF_WIDTH + 4 ||
        prevNormalDist > PORT_NORMAL_DEPTH + 2 ||
        prevTangentDist > PORT_TANGENT_HALF_WIDTH + 4;
      if (outsidePortGate && nowMs >= state.cooldownUntilMs) {
        disarmedEdgeId = null;
      }
    }
  }

  // 墙壁漏斗滑移：正对有连线端口的边框垂直施力（如偶分支父卡中心直下、或偏移子卡直上）时，沿内壁磁吸滑向最近已武装端口
  const inEmergeGrace = nowMs < nextEmergeGraceUntilMs;
  if (
    hasInput &&
    !inEmergeGrace &&
    nextPresence !== 'submerging' &&
    nextPresence !== 'submerged' &&
    (clamped.clampedX || clamped.clampedY)
  ) {
    let wallNormal: Point2D | null = null;
    if (clamped.clampedY && Math.abs(normDir.y) >= 0.72 && Math.abs(normDir.x) <= 0.7) {
      wallNormal = { x: 0, y: normDir.y > 0 ? 1 : -1 };
    } else if (clamped.clampedX && Math.abs(normDir.x) >= 0.72 && Math.abs(normDir.y) <= 0.7) {
      wallNormal = { x: normDir.x > 0 ? 1 : -1, y: 0 };
    }
    if (wallNormal) {
      let nearestPort: DotRoamCardPort | null = null;
      let nearestDist = Number.POSITIVE_INFINITY;
      let nearestCoord = Number.POSITIVE_INFINITY;
      for (const port of cardPorts) {
        if (port.edgeId === disarmedEdgeId) continue;
        if (
          port.outwardNormal.x * wallNormal.x + port.outwardNormal.y * wallNormal.y <
          0.99
        ) {
          continue;
        }
        const tDist = Math.abs(
          (port.point.x - nextPos.x) * port.borderTangent.x +
            (port.point.y - nextPos.y) * port.borderTangent.y,
        );
        const coord = port.point.x * port.borderTangent.x + port.point.y * port.borderTangent.y;
        if (
          tDist < nearestDist - 0.5 ||
          (Math.abs(tDist - nearestDist) <= 0.5 &&
            (coord < nearestCoord - 0.5 ||
              (Math.abs(coord - nearestCoord) <= 0.5 &&
                (!nearestPort || port.edgeId < nearestPort.edgeId))))
        ) {
          nearestDist = tDist;
          nearestCoord = coord;
          nearestPort = port;
        }
      }
      if (nearestPort && nearestDist > 0.5) {
        const deltaT =
          (nearestPort.point.x - nextPos.x) * nearestPort.borderTangent.x +
          (nearestPort.point.y - nextPos.y) * nearestPort.borderTangent.y;
        const maxGlideStep = Math.max(maxSpeed * 2.6, 280) * dt;
        const stepT = Math.sign(deltaT) * Math.min(Math.abs(deltaT), maxGlideStep);
        const funneledRaw: Point2D = {
          x: nextPos.x + nearestPort.borderTangent.x * stepT,
          y: nextPos.y + nearestPort.borderTangent.y * stepT,
        };
        nextPos = clampPointInsideCard(funneledRaw, activeCard).point;
      }
    }
  }

  // 静止驻留计时与自动水波沉入推进
  const isRestingStill = !rawInputActive && !paused && Math.hypot(nextVel.x, nextVel.y) < 1.5;
  if (nextPresence === 'awake') {
    if (rawInputActive) {
      nextIdleMs = 0;
    } else if (isRestingStill) {
      nextIdleMs = state.idleMs + dtMs;
      if (nextIdleMs >= idleSubmergeDelayMs) {
        events.push({
          type: 'dot_submerge',
          cardId: activeCard.id,
          origin: nextPos,
        });
        if (reducedMotion) {
          nextPresence = 'submerged';
          nextPresenceElapsedMs = 0;
          nextVisibility = 0;
          nextWaterRipple = null;
        } else {
          nextPresence = 'submerging';
          nextPresenceElapsedMs = 0;
          nextVisibility = 1;
          nextWaterRipple = {
            mode: 'submerge',
            origin: nextPos,
            elapsedMs: 0,
            durationMs: DOT_SUBMERGE_DURATION_MS,
          };
        }
      }
    }
  } else if (nextPresence === 'submerging') {
    const elapsed = state.presenceElapsedMs + dtMs;
    if (reducedMotion || elapsed >= DOT_SUBMERGE_DURATION_MS) {
      nextPresence = 'submerged';
      nextPresenceElapsedMs = 0;
      nextVisibility = 0;
      nextWaterRipple = null;
    } else {
      nextPresenceElapsedMs = elapsed;
      nextVisibility = submergeVisibilityCurve(elapsed / DOT_SUBMERGE_DURATION_MS);
    }
  }

  // 端口触碰检测：采用「法向贴壁深度 × 沿边门洞半宽」精确门控，既防止卡片中央误触，又允许流畅选枝
  const intentVec: Point2D = hasInput ? normDir : nextVel;
  const intentLen = Math.hypot(intentVec.x, intentVec.y);
  const hasPushIntent =
    !inEmergeGrace &&
    nextPresence !== 'submerging' &&
    nextPresence !== 'submerged' &&
    (hasInput || intentLen > 8);
  const intentUnit: Point2D =
    intentLen > 1e-4 ? { x: intentVec.x / intentLen, y: intentVec.y / intentLen } : { x: 0, y: 0 };

  let bestPortCapture: {
    port: DotRoamCardPort;
    edge: DotRoamBezierEdge;
    score: number;
  } | null = null;
  let bestTether: MagneticTetherHint | null = null;

  for (const port of cardPorts) {
    if (port.edgeId === disarmedEdgeId) continue;
    const edge = scene.edgesById.get(port.edgeId);
    if (!edge) continue;

    const hit = pointToSegmentDistance(port.point, prevPos, nextPos);
    if (hit.distance <= PORT_TETHER_RADIUS) {
      if (!bestTether || hit.distance < bestTether.distance) {
        bestTether = {
          edgeId: port.edgeId,
          point: port.point,
          distance: hit.distance,
        };
      }
    }

    if (!hasPushIntent) continue;

    const closest = hit.closestOnA;
    const normalDist = Math.abs(
      (port.point.x - closest.x) * port.outwardNormal.x +
        (port.point.y - closest.y) * port.outwardNormal.y,
    );
    const tangentOffset =
      (closest.x - port.point.x) * port.borderTangent.x +
      (closest.y - port.point.y) * port.borderTangent.y;
    if (normalDist > PORT_NORMAL_DEPTH || Math.abs(tangentOffset) > PORT_TANGENT_HALF_WIDTH) {
      continue;
    }

    // 校验施力方向是否具备朝向端口所在边框的外法向分量（避免纯切向平行移动误触发正交边框端口）
    const toPortX = port.point.x - nextPos.x;
    const toPortY = port.point.y - nextPos.y;
    const toPortLen = Math.hypot(toPortX, toPortY);
    const alignToPort =
      toPortLen > 1e-4
        ? (intentUnit.x * toPortX + intentUnit.y * toPortY) / toPortLen
        : 1;
    const alignOutward =
      intentUnit.x * port.outwardNormal.x + intentUnit.y * port.outwardNormal.y;
    if (alignOutward < 0.2 || (alignToPort < 0.2 && alignOutward < 0.25)) continue;

    // 共享端口多分支扇出：结合按键朝向与光点相对端口中心的沿边偏置，单键偏左/偏右或斜键均可精准选枝
    const lateralRaw = tangentOffset / PORT_TANGENT_HALF_WIDTH;
    const lateralBias = Math.abs(lateralRaw) > 0.22 ? clamp(lateralRaw, -1, 1) * 2.4 : 0;
    const steerX = intentUnit.x + lateralBias * port.borderTangent.x;
    const steerY = intentUnit.y + lateralBias * port.borderTangent.y;
    const steerLen = Math.hypot(steerX, steerY);
    const cosBranch =
      steerLen > 1e-4
        ? (steerX * port.lookaheadDir.x + steerY * port.lookaheadDir.y) / steerLen
        : 0;
    const score = hit.distance - 14 * cosBranch;

    if (!bestPortCapture || score < bestPortCapture.score) {
      bestPortCapture = { port, edge, score };
    }
  }

  if (bestPortCapture) {
    const { port, edge } = bestPortCapture;
    const targetNodeId = port.otherNodeId;
    const targetCard = scene.cardsById.get(targetNodeId);
    const remainingRatio = port.direction === 'forward' ? 1 - port.startT : port.startT;
    const remLen = edge.arcLength * Math.max(0.15, remainingRatio);
    const durationMs = computeRailTravelDurationMs(remLen, reducedMotion);

    events.push({
      type: 'rail_enter',
      edgeId: edge.id,
      targetNodeId,
      svgPath: edge.svgPath,
      targetKind: edge.targetKind,
      durationMs,
    });

    if (reducedMotion && targetCard) {
      const landingPos: Point2D = { x: targetCard.centerX, y: targetCard.centerY };
      events.push({
        type: 'rail_arrive',
        edgeId: edge.id,
        targetNodeId,
        landingPos,
      });
      return {
        state: {
          phase: 'free',
          presence: 'awake',
          idleMs: 0,
          presenceElapsedMs: 0,
          visibility: 1,
          emergeGraceUntilMs: 0,
          waterRipple: null,
          pos: landingPos,
          vel: { x: 0, y: 0 },
          rail: null,
          activeCardId: targetNodeId,
          activeCardAnchor: landingPos,
          lastVisitedNodeId: targetNodeId,
          disarmedEdgeId: edge.id,
          cooldownUntilMs: nowMs + RAIL_COOLDOWN_MS,
          settleUntilMs: nowMs + ARRIVAL_SETTLE_MS,
          tether: null,
        },
        events,
      };
    }

    return {
      state: {
        phase: 'rail',
        presence: 'awake',
        idleMs: 0,
        presenceElapsedMs: 0,
        visibility: 1,
        emergeGraceUntilMs: 0,
        waterRipple: null,
        pos: port.point,
        vel: { x: 0, y: 0 },
        rail: {
          edgeId: edge.id,
          direction: port.direction,
          startT: port.startT,
          currentT: port.startT,
          targetNodeId,
          elapsedMs: 0,
          durationMs,
        },
        activeCardId: activeCard.id,
        activeCardAnchor: nextAnchor,
        lastVisitedNodeId: state.lastVisitedNodeId,
        disarmedEdgeId,
        cooldownUntilMs: state.cooldownUntilMs,
        settleUntilMs: 0,
        tether: null,
      },
      events,
    };
  }

  return {
    state: {
      ...state,
      phase: 'free',
      presence: nextPresence,
      idleMs: nextIdleMs,
      presenceElapsedMs: nextPresenceElapsedMs,
      visibility: nextVisibility,
      emergeGraceUntilMs: nextEmergeGraceUntilMs,
      waterRipple: nextWaterRipple,
      pos: nextPos,
      vel: nextVel,
      rail: null,
      activeCardId: activeCard.id,
      activeCardAnchor: nextAnchor,
      disarmedEdgeId,
      tether: nextPresence === 'submerged' ? null : bestTether,
    },
    events,
  };
}

function resolveRoamSafeBox(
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

/**
 * 计算触碰连线穿梭时的快速镜头牵引目标视口：在避开悬浮写作舱的安全视口内居中目标语义卡片，并保持舒适可读缩放。
 */
export function computeRoamArrivalViewport(
  targetNodeId: string,
  positions: Record<string, Point2D>,
  measuredSizes: Record<string, NodeSize> | undefined,
  currentViewport: ViewportTransform,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
): ViewportTransform | null {
  if (containerSize.width <= 0 || containerSize.height <= 0) return null;
  const pos = positions[targetNodeId];
  if (!pos) return null;
  const size = measuredSizes?.[targetNodeId];
  const width = size && Number.isFinite(size.width) && size.width > 0 ? size.width : CARD_WIDTH;
  const height =
    size && Number.isFinite(size.height) && size.height > 0 ? size.height : CARD_HEIGHT;

  const safe = resolveRoamSafeBox(containerSize, safeInsets);
  const maxFitZoom = Math.min((safe.width * 0.88) / width, (safe.height * 0.88) / height, 1.12);
  const preferredZoom = clamp(currentViewport.zoom, 0.78, 1.06);
  const zoom =
    Math.round(clamp(Math.min(preferredZoom, Math.max(0.45, maxFitZoom)), 0.35, 1.15) * 1000) /
    1000;

  const centerX = pos.x + width / 2;
  const centerY = pos.y + height / 2;
  return {
    x: roundCoord(safe.centerX - centerX * zoom),
    y: roundCoord(safe.centerY - centerY * zoom),
    zoom,
  };
}

/**
 * 自由漫游态下的安全视口边缘柔和跟随：当光点逼近安全区边缘时平移镜头，防止光点驶出画面视野。
 */
export function computeFreeFlightEdgePanViewport(
  dotPos: Point2D,
  currentViewport: ViewportTransform,
  containerSize: NodeSize,
  safeInsets?: SafeViewportPadding,
): ViewportTransform | null {
  if (containerSize.width <= 0 || containerSize.height <= 0) return null;
  const safe = resolveRoamSafeBox(containerSize, safeInsets);
  const marginX = Math.min(64, safe.width * 0.22);
  const marginY = Math.min(56, safe.height * 0.22);
  const minScreenX = safe.left + marginX;
  const maxScreenX = safe.right - marginX;
  const minScreenY = safe.top + marginY;
  const maxScreenY = safe.bottom - marginY;

  const screenX = dotPos.x * currentViewport.zoom + currentViewport.x;
  const screenY = dotPos.y * currentViewport.zoom + currentViewport.y;

  let shiftX = 0;
  let shiftY = 0;
  if (screenX < minScreenX) shiftX = minScreenX - screenX;
  else if (screenX > maxScreenX) shiftX = maxScreenX - screenX;

  if (screenY < minScreenY) shiftY = minScreenY - screenY;
  else if (screenY > maxScreenY) shiftY = maxScreenY - screenY;

  if (Math.abs(shiftX) < 0.5 && Math.abs(shiftY) < 0.5) return null;
  return {
    x: roundCoord(currentViewport.x + shiftX),
    y: roundCoord(currentViewport.y + shiftY),
    zoom: currentViewport.zoom,
  };
}
