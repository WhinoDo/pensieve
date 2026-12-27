import { stripEmojiText, type Point2D } from './types.ts';

// 宽心防误触双层披萨扇环几何参数（全角度 4 字+副标零溢出校验）：
// - 中心取消圆盘视觉直径 68px（死区半径 36px，面积约原版 2.45 倍），退回取消更轻松；
// - 一级内环 38~105px（环宽 67px，底座 216px），兼容 58~60px 快捷划选距离；
// - 二级局部外环 111~187px（环宽 76px，与内环留 6px 清晰间隙，穿入 108px / 退回 100px 含 8px 径向迟滞）。
export const WHEEL_SVG_CENTER = 210;
export const WHEEL_DEADZONE_R = 36;
export const WHEEL_R_IN = 38;
export const WHEEL_R_OUT = 105;
export const WHEEL_R_LABEL = 70.5;
export const WHEEL_HALF_GAP_PX = 0.9;
export const WHEEL_RC_OUT = 3.2;
export const WHEEL_RC_IN = 2.4;
export const WHEEL_STICKY_OUTER_R = 122;

export const WHEEL_RING2_ENTER_R = 108;
export const WHEEL_RING2_EXIT_R = 100;
export const WHEEL_R2_IN = 111;
export const WHEEL_R2_OUT = 187;
export const WHEEL_R2_LABEL = 148;
export const WHEEL_HALF_GAP_2_PX = 1.1;
export const WHEEL_RC2_OUT = 4.2;
export const WHEEL_RC2_IN = 2.8;
export const WHEEL_STICKY_OUTER_R2 = 206;

export const WHEEL_HYSTERESIS_DEG = 5;

export interface PolarAngleSlice {
  angleDeg: number;
}

export interface PolarTwoTierSlice extends PolarAngleSlice {
  children?: readonly { readonly id: string }[];
}

export interface SubSliceAngleGeom {
  angleDeg: number;
  spanDeg: number;
}

export interface TwoTierHitState {
  primaryIndex: number;
  subIndex: number;
  ring2Locked: boolean;
}

/**
 * 生成带等宽平行细缝与四角相切圆弧的披萨扇环 SVG Path（圆心位于 0,0）。
 */
export function roundedWedgePath(
  rIn: number,
  rOut: number,
  centerDeg: number,
  spanDeg: number,
  halfGapPx: number,
  rcOut: number,
  rcIn: number,
): string {
  const phi = ((spanDeg / 2) * Math.PI) / 180;
  const theta = (centerDeg * Math.PI) / 180;
  const rCOut = rOut - rcOut;
  const rCIn = rIn + rcIn;
  const alphaOut = Math.asin(Math.min(0.95, (halfGapPx + rcOut) / rCOut));
  const alphaIn = Math.asin(Math.min(0.95, (halfGapPx + rcIn) / rCIn));

  const aLeft = theta - phi;
  const aRight = theta + phi;

  const uLx = Math.cos(aLeft);
  const uLy = Math.sin(aLeft);
  const nLx = -uLy;
  const nLy = uLx;

  const uRx = Math.cos(aRight);
  const uRy = Math.sin(aRight);
  const nRx = uRy;
  const nRy = -uRx;

  const dIn = rCIn * Math.cos(alphaIn);
  const dOut = rCOut * Math.cos(alphaOut);

  const p1Side: Point2D = { x: uLx * dIn + nLx * halfGapPx, y: uLy * dIn + nLy * halfGapPx };
  const p2Side: Point2D = { x: uLx * dOut + nLx * halfGapPx, y: uLy * dOut + nLy * halfGapPx };
  const p2Arc: Point2D = {
    x: Math.cos(aLeft + alphaOut) * rOut,
    y: Math.sin(aLeft + alphaOut) * rOut,
  };
  const p3Arc: Point2D = {
    x: Math.cos(aRight - alphaOut) * rOut,
    y: Math.sin(aRight - alphaOut) * rOut,
  };
  const p3Side: Point2D = { x: uRx * dOut + nRx * halfGapPx, y: uRy * dOut + nRy * halfGapPx };
  const p4Side: Point2D = { x: uRx * dIn + nRx * halfGapPx, y: uRy * dIn + nRy * halfGapPx };
  const p4Arc: Point2D = {
    x: Math.cos(aRight - alphaIn) * rIn,
    y: Math.sin(aRight - alphaIn) * rIn,
  };
  const p1Arc: Point2D = {
    x: Math.cos(aLeft + alphaIn) * rIn,
    y: Math.sin(aLeft + alphaIn) * rIn,
  };

  const fmt = (pt: Point2D) => `${pt.x.toFixed(2)} ${pt.y.toFixed(2)}`;
  const largeArcOut = spanDeg - (alphaOut * 2 * 180) / Math.PI > 180 ? 1 : 0;
  const largeArcIn = spanDeg - (alphaIn * 2 * 180) / Math.PI > 180 ? 1 : 0;

  return [
    'M', fmt(p1Side),
    'L', fmt(p2Side),
    'A', rcOut, rcOut, 0, 0, 1, fmt(p2Arc),
    'A', rOut, rOut, 0, largeArcOut, 1, fmt(p3Arc),
    'A', rcOut, rcOut, 0, 0, 1, fmt(p3Side),
    'L', fmt(p4Side),
    'A', rcIn, rcIn, 0, 0, 1, fmt(p4Arc),
    'A', rIn, rIn, 0, largeArcIn, 0, fmt(p1Arc),
    'A', rcIn, rcIn, 0, 0, 1, fmt(p1Side),
    'Z',
  ].join(' ');
}

export function rimArcPath(radius: number, centerDeg: number, spanDeg: number): string {
  const sRad = ((centerDeg - spanDeg / 2) * Math.PI) / 180;
  const eRad = ((centerDeg + spanDeg / 2) * Math.PI) / 180;
  return [
    'M',
    (Math.cos(sRad) * radius).toFixed(2),
    (Math.sin(sRad) * radius).toFixed(2),
    'A',
    radius,
    radius,
    0,
    0,
    1,
    (Math.cos(eRad) * radius).toFixed(2),
    (Math.sin(eRad) * radius).toFixed(2),
  ].join(' ');
}

function normalizeAngleDelta(deg: number): number {
  let d = deg;
  while (d > 180) d -= 360;
  while (d < -180) d += 360;
  return d;
}

/** 方向键对应的屏幕角度（y 轴向下：上 -90°、右 0°、下 90°、左 180°）。 */
export const ARROW_KEY_ANGLE_DEG: Readonly<Record<string, number>> = {
  ArrowUp: -90,
  ArrowRight: 0,
  ArrowDown: 90,
  ArrowLeft: 180,
};

/**
 * 按方向键在一级扇区间选择：只考虑与按键方向夹角 < 90° 的扇区，按夹角由近到远排序。
 * 若当前选中项已在候选中，再按同一方向键依次轮换到下一候选，保证每个扇区都能用键盘到达，
 * 且选中位置与视觉方向一致（避免「按左却选中左下的删除」）。
 * 无候选时返回 -1。
 */
export function pickSectorByArrow(
  slices: readonly PolarAngleSlice[],
  arrowAngleDeg: number,
  currentIndex: number,
): number {
  const candidates = slices
    .map((slice, index) => ({ index, diff: Math.abs(normalizeAngleDelta(slice.angleDeg - arrowAngleDeg)) }))
    .filter((item) => item.diff < 90)
    .sort((a, b) => a.diff - b.diff || a.index - b.index);
  if (candidates.length === 0) return -1;
  const at = candidates.findIndex((item) => item.index === currentIndex);
  if (at < 0) return candidates[0]?.index ?? -1;
  return candidates[(at + 1) % candidates.length]?.index ?? -1;
}

/** 计算挂在某个一级父扇片外缘的局部外环子片角度排布（2 片各 50°，3 片各 40°）。 */
export function computeSubSliceAngles(parentAngleDeg: number, count: number): SubSliceAngleGeom[] {
  if (count <= 0) return [];
  const spanDeg = count <= 2 ? 50 : 40;
  const startOffset = -((count - 1) * spanDeg) / 2;
  return Array.from({ length: count }, (_, idx) => ({
    angleDeg: parentAngleDeg + startOffset + idx * spanDeg,
    spanDeg,
  }));
}

function findPrimaryByAngle(
  deg: number,
  actions: readonly PolarAngleSlice[],
  prevIndex: number,
): number {
  const halfSpan = 180 / actions.length;
  if (prevIndex >= 0 && prevIndex < actions.length) {
    const prevAction = actions[prevIndex];
    if (prevAction) {
      const diff = normalizeAngleDelta(deg - prevAction.angleDeg);
      if (Math.abs(diff) <= halfSpan + WHEEL_HYSTERESIS_DEG) {
        return prevIndex;
      }
    }
  }
  let bestIdx = 0;
  let bestAbs = 999;
  for (let i = 0; i < actions.length; i += 1) {
    const item = actions[i];
    if (!item) continue;
    const absDiff = Math.abs(normalizeAngleDelta(deg - item.angleDeg));
    if (absDiff < bestAbs) {
      bestAbs = absDiff;
      bestIdx = i;
    }
  }
  return bestIdx;
}

function findSubByAngle(
  deg: number,
  subGeoms: readonly SubSliceAngleGeom[],
  prevSubIndex: number,
): number {
  if (subGeoms.length === 0) return -1;
  if (prevSubIndex >= 0 && prevSubIndex < subGeoms.length) {
    const prevSub = subGeoms[prevSubIndex];
    if (prevSub) {
      const diff = normalizeAngleDelta(deg - prevSub.angleDeg);
      if (Math.abs(diff) <= prevSub.spanDeg / 2 + WHEEL_HYSTERESIS_DEG) {
        return prevSubIndex;
      }
    }
  }
  let bestIdx = 0;
  let bestAbs = 999;
  for (let i = 0; i < subGeoms.length; i += 1) {
    const item = subGeoms[i];
    if (!item) continue;
    const absDiff = Math.abs(normalizeAngleDelta(deg - item.angleDeg));
    if (absDiff < bestAbs) {
      bestAbs = absDiff;
      bestIdx = i;
    }
  }
  return bestIdx;
}

/**
 * 极坐标单层扇片命中判定（内置加大中心取消死区与 ±5° 分界线角度迟滞）。
 */
export function computeWheelSector(
  dx: number,
  dy: number,
  actions: readonly PolarAngleSlice[],
  prevIndex: number,
  sticky: boolean,
): number {
  if (actions.length === 0) return -1;
  const dist = Math.hypot(dx, dy);
  if (dist < WHEEL_DEADZONE_R) return -1;
  if (sticky && dist > WHEEL_STICKY_OUTER_R) return -1;
  const deg = (Math.atan2(dy, dx) * 180) / Math.PI;
  return findPrimaryByAngle(deg, actions, prevIndex);
}

/**
 * 双层极坐标扇片命中判定：
 * - `r < WHEEL_DEADZONE_R`（36px）：回到中心大圆取消区；
 * - 指针滑出 `r >= WHEEL_RING2_ENTER_R`（102px）进入局部外环后，锁定当前父项，防止斜滑漂移切没外环；
 * - 退回 `r < WHEEL_RING2_EXIT_R`（94px）后解除父项锁定，恢复自由切换一级扇片。
 */
export function computeTwoTierWheelHit(
  dx: number,
  dy: number,
  actions: readonly PolarTwoTierSlice[],
  prev: TwoTierHitState,
  sticky: boolean,
): TwoTierHitState {
  if (actions.length === 0) {
    return { primaryIndex: -1, subIndex: -1, ring2Locked: false };
  }
  const dist = Math.hypot(dx, dy);
  if (dist < WHEEL_DEADZONE_R) {
    return { primaryIndex: -1, subIndex: -1, ring2Locked: false };
  }

  const deg = (Math.atan2(dy, dx) * 180) / Math.PI;

  // 若此前已锁定外环父项，保持通道锁定直到退回内环或离开外环取消区
  if (prev.ring2Locked && prev.primaryIndex >= 0 && prev.primaryIndex < actions.length) {
    const lockedAction = actions[prev.primaryIndex];
    const subs = lockedAction?.children;
    if (lockedAction && subs && subs.length > 0) {
      if (dist < WHEEL_RING2_EXIT_R) {
        return {
          primaryIndex: findPrimaryByAngle(deg, actions, prev.primaryIndex),
          subIndex: -1,
          ring2Locked: false,
        };
      }
      if (sticky && dist > WHEEL_STICKY_OUTER_R2) {
        return { primaryIndex: -1, subIndex: -1, ring2Locked: false };
      }
      const subGeoms = computeSubSliceAngles(lockedAction.angleDeg, subs.length);
      return {
        primaryIndex: prev.primaryIndex,
        subIndex: findSubByAngle(deg, subGeoms, prev.subIndex),
        ring2Locked: true,
      };
    }
  }

  const primaryIndex = findPrimaryByAngle(deg, actions, prev.primaryIndex);
  const chosen = actions[primaryIndex];
  const subs = chosen?.children;

  if (!chosen || !subs || subs.length === 0) {
    if (sticky && dist > WHEEL_STICKY_OUTER_R) {
      return { primaryIndex: -1, subIndex: -1, ring2Locked: false };
    }
    return { primaryIndex, subIndex: -1, ring2Locked: false };
  }

  if (dist >= WHEEL_RING2_ENTER_R) {
    if (sticky && dist > WHEEL_STICKY_OUTER_R2) {
      return { primaryIndex: -1, subIndex: -1, ring2Locked: false };
    }
    const subGeoms = computeSubSliceAngles(chosen.angleDeg, subs.length);
    const prevSub = prev.primaryIndex === primaryIndex ? prev.subIndex : -1;
    return {
      primaryIndex,
      subIndex: findSubByAngle(deg, subGeoms, prevSub),
      ring2Locked: true,
    };
  }

  return { primaryIndex, subIndex: -1, ring2Locked: false };
}

export const WHEEL_INNER_CLAMP_MARGIN = 120;
export const WHEEL_OUTER_CLAMP_MARGIN = 204;

export interface WheelSafeBand {
  effectStageTop: number;
  pillClearBottom: number;
  topInset: number;
  flipEffectBottom: boolean;
}

/**
 * 计算操作轮盘顶部效果提示胶囊与二级外环之间的安全避让带：
 * - 顶栏下方预留 24px（容纳 3 层景深堆叠上浮 -20px 的旧胶囊而不压盖 .tg-header）；
 * - topInset 同时计入胶囊底边与安全间隙，确保 clampWheelAnchor 后外环扇区完全落在胶囊下方；
 * - 矮屏容器无法上下同时容纳时自动将效果胶囊翻转到底部停靠。
 */
export function computeWheelSafeBand(params: {
  containerWidth: number;
  containerHeight: number;
  headerBottomInContainer: number;
  hasOuterRing: boolean;
  anchorY?: number;
  pillHeight?: number;
}): WheelSafeBand {
  const headerBottom = Math.max(0, Math.ceil(params.headerBottomInContainer));
  const effectStageTop = headerBottom > 0 ? Math.max(80, headerBottom + 24) : 80;
  const defaultPillHeight = params.containerWidth <= 640 ? 52 : 38;
  const pillHeight = Math.max(36, Math.ceil(params.pillHeight ?? defaultPillHeight));
  const pillClearBottom = effectStageTop + pillHeight + 8;
  const topInset = pillClearBottom + 8;
  const outerPad = params.hasOuterRing ? WHEEL_OUTER_CLAMP_MARGIN : WHEEL_INNER_CLAMP_MARGIN;
  const flipEffectBottom =
    typeof params.anchorY === 'number' &&
    params.anchorY - outerPad < pillClearBottom &&
    params.containerHeight - (params.anchorY + outerPad) >= pillHeight + 24;
  return { effectStageTop, pillClearBottom, topInset, flipEffectBottom };
}

export function clampWheelAnchor(
  rawX: number,
  rawY: number,
  containerWidth: number,
  containerHeight: number,
  hasOuterRing = false,
  topInset = 0,
): Point2D {
  const w = Math.max(240, containerWidth);
  const h = Math.max(240, containerHeight);
  const targetMargin = hasOuterRing ? 196 : 120;
  const marginX = Math.min(targetMargin, w * 0.45);
  const marginY = Math.min(targetMargin, h * 0.45);
  const safeTop = topInset > 0 ? Math.max(0, topInset) : 0;
  const outerPadY = hasOuterRing ? WHEEL_OUTER_CLAMP_MARGIN : WHEEL_INNER_CLAMP_MARGIN;
  const maxY = h - marginY;
  const minY =
    safeTop > 0
      ? Math.min(Math.max(marginY, safeTop + outerPadY), maxY)
      : marginY;
  return {
    x: Math.max(marginX, Math.min(w - marginX, rawX)),
    y: Math.max(minY, Math.min(maxY, rawY)),
  };
}

const WHEEL_DECORATIVE_SYMBOL_RE = /[\u2600-\u27BF]+/gu;

/**
 * 生成无装饰性 Emoji 与符号前缀的轮盘菜单项无障碍标签（保留文字标题与可选副标题）。
 */
export function formatWheelMenuAriaLabel(label: string, caption?: string): string {
  const combined = caption ? `${label} ${caption}` : label;
  const cleaned = stripEmojiText(combined)
    .replace(WHEEL_DECORATIVE_SYMBOL_RE, '')
    .replace(/[ \t]{2,}/g, ' ')
    .trim();
  return cleaned || combined.trim();
}
