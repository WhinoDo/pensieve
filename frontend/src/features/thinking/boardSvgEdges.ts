import {
  measureTextUnits,
  svgTextGraphemeUnits,
  truncateGraphemesWithEllipsis,
} from './boardSvgText.ts';
import { CARD_HEIGHT, CARD_WIDTH } from './layout.ts';
import type { LayoutMode, ThinkingGraphState, ThinkingNode } from './types.ts';

const CARD_VERTICAL_MIN_GAP = 24;

export interface SvgCardHeightLookup {
  get(id: string): { height: number } | undefined;
}

export interface ObstacleBox {
  id: string;
  x: number;
  y: number;
  h: number;
}

export interface ComputedEdgeGeom {
  isRef: boolean;
  x1: number;
  y1: number;
  cx1: number;
  cy1: number;
  cx2: number;
  cy2: number;
  x2: number;
  y2: number;
  relation: string;
  pillX: number;
  pillY: number;
  pillW: number;
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
}

function lowerBoundByX(bucket: ReadonlyArray<ObstacleBox>, targetX: number): number {
  let lo = 0;
  let hi = bucket.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if ((bucket[mid]?.x ?? 0) < targetX) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function lowerBoundByY(bucket: ReadonlyArray<ObstacleBox>, targetY: number): number {
  let lo = 0;
  let hi = bucket.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if ((bucket[mid]?.y ?? 0) < targetY) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

export function resolveVerticalOverlaps(
  nodes: readonly ThinkingNode[],
  positions: Map<string, { x: number; y: number }>,
  plansById: SvgCardHeightLookup,
): void {
  const ordered = nodes
    .map((n) => {
      const pos = positions.get(n.id) ?? { x: 0, y: 0 };
      const h = plansById.get(n.id)?.height ?? CARD_HEIGHT;
      return { id: n.id, x: pos.x, y: pos.y, h };
    })
    .sort((a, b) => (a.y !== b.y ? a.y - b.y : a.x - b.x));

  for (let i = 0; i < ordered.length; i += 1) {
    const cur = ordered[i]!;
    for (let j = 0; j < i; j += 1) {
      const prev = ordered[j]!;
      const overlapX = prev.x < cur.x + CARD_WIDTH + 8 && prev.x + CARD_WIDTH + 8 > cur.x;
      if (overlapX && cur.y < prev.y + prev.h + CARD_VERTICAL_MIN_GAP) {
        cur.y = prev.y + prev.h + CARD_VERTICAL_MIN_GAP;
      }
    }
    positions.set(cur.id, { x: cur.x, y: cur.y });
  }
}

/** 精确求一维三次贝塞尔 B(t) 在 t ∈ [0, 1] 上的最小/最大极值（求导解二次方程） */
export function cubicBezier1DExtrema(
  p0: number,
  p1: number,
  p2: number,
  p3: number,
): [number, number] {
  let lo = Math.min(p0, p3);
  let hi = Math.max(p0, p3);
  const evalAt = (t: number) => {
    const u = 1 - t;
    return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3;
  };
  const a = -p0 + 3 * p1 - 3 * p2 + p3;
  const b = 2 * (p0 - 2 * p1 + p2);
  const c = p1 - p0;
  const roots: number[] = [];
  if (Math.abs(a) < 1e-8) {
    if (Math.abs(b) > 1e-8) roots.push(-c / b);
  } else {
    const disc = b * b - 4 * a * c;
    if (disc >= 0) {
      const sqrtD = Math.sqrt(disc);
      roots.push((-b + sqrtD) / (2 * a), (-b - sqrtD) / (2 * a));
    }
  }
  for (const t of roots) {
    if (t > 0 && t < 1) {
      const v = evalAt(t);
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
  }
  return [lo, hi];
}

function evalCubic(p0: number, p1: number, p2: number, p3: number, t: number): number {
  const u = 1 - t;
  return u * u * u * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t * t * t * p3;
}

export function buildObstacleBands(
  nodes: readonly ThinkingNode[],
  positions: ReadonlyMap<string, { x: number; y: number }>,
  plansById: SvgCardHeightLookup,
  bandUnit: number,
): Map<number, ObstacleBox[]> {
  const yBands = new Map<number, ObstacleBox[]>();
  for (const node of nodes) {
    const pos = positions.get(node.id);
    if (!pos) continue;
    const h = plansById.get(node.id)?.height ?? CARD_HEIGHT;
    const b0 = Math.floor(pos.y / bandUnit);
    const b1 = Math.floor((pos.y + h) / bandUnit);
    const entry: ObstacleBox = { x: pos.x, y: pos.y, h, id: node.id };
    for (let bIdx = b0; bIdx <= b1; bIdx += 1) {
      const list = yBands.get(bIdx) ?? [];
      list.push(entry);
      yBands.set(bIdx, list);
    }
  }
  for (const bucket of yBands.values()) {
    bucket.sort((a, b) => a.x - b.x);
  }
  return yBands;
}

export function buildHorizontalObstacleBands(
  nodes: readonly ThinkingNode[],
  positions: ReadonlyMap<string, { x: number; y: number }>,
  plansById: SvgCardHeightLookup,
  xBandUnit = CARD_WIDTH,
): Map<number, ObstacleBox[]> {
  const xBands = new Map<number, ObstacleBox[]>();
  for (const node of nodes) {
    const pos = positions.get(node.id);
    if (!pos) continue;
    const h = plansById.get(node.id)?.height ?? CARD_HEIGHT;
    const b0 = Math.floor(pos.x / xBandUnit);
    const b1 = Math.floor((pos.x + CARD_WIDTH) / xBandUnit);
    const entry: ObstacleBox = { x: pos.x, y: pos.y, h, id: node.id };
    for (let bIdx = b0; bIdx <= b1; bIdx += 1) {
      const list = xBands.get(bIdx) ?? [];
      list.push(entry);
      xBands.set(bIdx, list);
    }
  }
  for (const bucket of xBands.values()) {
    bucket.sort((a, b) => a.y - b.y);
  }
  return xBands;
}

function queryObstaclesInRect(
  yBands: ReadonlyMap<number, ObstacleBox[]>,
  bandUnit: number,
  left: number,
  top: number,
  right: number,
  bottom: number,
  excludeA?: string,
  excludeB?: string,
): ObstacleBox[] {
  const hits: ObstacleBox[] = [];
  if (right <= left || bottom <= top || yBands.size === 0) return hits;
  const seen = new Set<string>();
  const bandStart = Math.floor(top / bandUnit);
  const bandEnd = Math.floor(bottom / bandUnit);
  const minOx = left - CARD_WIDTH;
  for (let bIdx = bandStart; bIdx <= bandEnd; bIdx += 1) {
    const bucket = yBands.get(bIdx);
    if (!bucket) continue;
    for (let idx = lowerBoundByX(bucket, minOx); idx < bucket.length; idx += 1) {
      const cand = bucket[idx]!;
      if (cand.x >= right) break;
      if (cand.id === excludeA || cand.id === excludeB || seen.has(cand.id)) continue;
      if (cand.x + CARD_WIDTH > left && cand.y + cand.h > top && cand.y < bottom) {
        seen.add(cand.id);
        hits.push(cand);
      }
    }
  }
  return hits;
}

function queryVerticalCorridorBlocked(
  xBands: ReadonlyMap<number, ObstacleBox[]>,
  xBandUnit: number,
  left: number,
  top: number,
  right: number,
  bottom: number,
  excludeA: string,
  excludeB: string,
): { blocked: boolean; maxRight: number; minLeft: number } {
  let blocked = false;
  let maxRight = right;
  let minLeft = left;
  if (bottom <= top + 4 || xBands.size === 0) return { blocked, maxRight, minLeft };
  const b0 = Math.floor((left + 4) / xBandUnit);
  const b1 = Math.floor((right - 4) / xBandUnit);
  for (let bIdx = b0; bIdx <= b1; bIdx += 1) {
    const bucket = xBands.get(bIdx);
    if (!bucket) continue;
    for (let idx = lowerBoundByY(bucket, top - 800); idx < bucket.length; idx += 1) {
      const cand = bucket[idx]!;
      if (cand.y >= bottom - 4) break;
      if (cand.id === excludeA || cand.id === excludeB) continue;
      if (
        cand.y + cand.h > top + 4 &&
        cand.x + CARD_WIDTH > left + 4 &&
        cand.x < right - 4
      ) {
        blocked = true;
        if (cand.x + CARD_WIDTH > maxRight) maxRight = cand.x + CARD_WIDTH;
        if (cand.x < minLeft) minLeft = cand.x;
      }
    }
  }
  return { blocked, maxRight, minLeft };
}

function pillHitsAnyCard(
  yBands: ReadonlyMap<number, ObstacleBox[]>,
  bandUnit: number,
  px: number,
  py: number,
  pillW: number,
): boolean {
  if (pillW <= 0 || yBands.size === 0) return false;
  const pad = 2;
  const hits = queryObstaclesInRect(
    yBands,
    bandUnit,
    px - pillW / 2 - pad,
    py - 9 - pad,
    px + pillW / 2 + pad,
    py + 9 + pad,
  );
  return hits.length > 0;
}

export function buildEdgeGeometry(
  edge: ThinkingGraphState['edges'][number],
  fromPos: { x: number; y: number },
  toPos: { x: number; y: number },
  fromH: number,
  toH: number,
  layoutMode: LayoutMode,
  yBands: ReadonlyMap<number, ObstacleBox[]>,
  bandUnit: number,
  xBands?: ReadonlyMap<number, ObstacleBox[]>,
  xBandUnit = CARD_WIDTH,
): ComputedEdgeGeom {
  const isRef = edge.edge_kind === 'reference_link';
  let x1: number;
  let y1: number;
  let x2: number;
  let y2: number;
  let cx1: number;
  let cy1: number;
  let cx2: number;
  let cy2: number;

  if (isRef && layoutMode === 'vertical') {
    const dxCenter = toPos.x - fromPos.x;
    if (toPos.y >= fromPos.y + fromH + 12) {
      x1 = fromPos.x + CARD_WIDTH / 2;
      y1 = fromPos.y + fromH;
      x2 = toPos.x + CARD_WIDTH / 2;
      y2 = toPos.y;
      cx1 = x1;
      cy1 = (y1 + y2) / 2;
      cx2 = x2;
      cy2 = (y1 + y2) / 2;
    } else if (fromPos.y >= toPos.y + toH + 12) {
      x1 = fromPos.x + CARD_WIDTH / 2;
      y1 = fromPos.y;
      x2 = toPos.x + CARD_WIDTH / 2;
      y2 = toPos.y + toH;
      cx1 = x1;
      cy1 = (y1 + y2) / 2;
      cx2 = x2;
      cy2 = (y1 + y2) / 2;
    } else {
      const cLeft = dxCenter >= 0 ? fromPos.x + CARD_WIDTH : toPos.x + CARD_WIDTH;
      const cRight = dxCenter >= 0 ? toPos.x : fromPos.x;
      const bTop = Math.min(fromPos.y, toPos.y);
      const bBot = Math.max(fromPos.y + fromH, toPos.y + toH);
      const hits =
        cRight > cLeft + 4
          ? queryObstaclesInRect(yBands, bandUnit, cLeft + 2, bTop + 4, cRight - 2, bBot - 4, edge.from, edge.to)
          : [];
      if (hits.length === 0) {
        x1 = dxCenter >= 0 ? fromPos.x + CARD_WIDTH : fromPos.x;
        y1 = fromPos.y + fromH / 2;
        x2 = dxCenter >= 0 ? toPos.x : toPos.x + CARD_WIDTH;
        y2 = toPos.y + toH / 2;
        cx1 = (x1 + x2) / 2;
        cy1 = y1;
        cx2 = (x1 + x2) / 2;
        cy2 = y2;
      } else {
        const maxObsBot = hits.reduce((m, c) => Math.max(m, c.y + c.h), bBot);
        x1 = fromPos.x + CARD_WIDTH / 2;
        y1 = fromPos.y + fromH;
        x2 = toPos.x + CARD_WIDTH / 2;
        y2 = toPos.y + toH;
        const clearance = Math.min(48, Math.max(24, 18 + Math.abs(dxCenter) * 0.025));
        const apexY = maxObsBot + clearance;
        const avgY = 0.5 * (y1 + y2);
        const ctrlY = (4 * apexY - avgY) / 3;
        cx1 = x1;
        cy1 = ctrlY;
        cx2 = x2;
        cy2 = ctrlY;
      }
    }
  } else if (isRef && layoutMode === 'horizontal') {
    const fRight = fromPos.x + CARD_WIDTH;
    const tRight = toPos.x + CARD_WIDTH;
    const dyCenter = toPos.y + toH / 2 - (fromPos.y + fromH / 2);

    if (toPos.x >= fRight + 12 || fromPos.x >= tRight + 12) {
      // Cross-column reference in horizontal layout
      const leftToRight = toPos.x >= fRight + 12;
      const cLeft = leftToRight ? fRight : tRight;
      const cRight = leftToRight ? toPos.x : fromPos.x;
      const bTop = Math.min(fromPos.y, toPos.y);
      const bBot = Math.max(fromPos.y + fromH, toPos.y + toH);
      const hits = queryObstaclesInRect(
        yBands,
        bandUnit,
        cLeft + 2,
        bTop + 4,
        cRight - 2,
        bBot - 4,
        edge.from,
        edge.to,
      );
      if (hits.length === 0) {
        x1 = leftToRight ? fRight : fromPos.x;
        y1 = fromPos.y + fromH / 2;
        x2 = leftToRight ? toPos.x : tRight;
        y2 = toPos.y + toH / 2;
        cx1 = (x1 + x2) / 2;
        cy1 = y1;
        cx2 = (x1 + x2) / 2;
        cy2 = y2;
      } else {
        const maxObsBot = hits.reduce((m, c) => Math.max(m, c.y + c.h), bBot);
        x1 = fromPos.x + CARD_WIDTH / 2;
        y1 = fromPos.y + fromH;
        x2 = toPos.x + CARD_WIDTH / 2;
        y2 = toPos.y + toH;
        const clearance = Math.min(54, Math.max(26, 20 + Math.abs(toPos.x - fromPos.x) * 0.03));
        const apexY = maxObsBot + clearance;
        const avgY = 0.5 * (y1 + y2);
        const ctrlY = (4 * apexY - avgY) / 3;
        cx1 = x1;
        cy1 = ctrlY;
        cx2 = x2;
        cy2 = ctrlY;
      }
    } else {
      // Same-column (or horizontally overlapping) reference in horizontal layout
      const bLeft = Math.min(fromPos.x, toPos.x);
      const bRight = Math.max(fRight, tRight);
      const cTop = dyCenter >= 0 ? fromPos.y + fromH : toPos.y + toH;
      const cBot = dyCenter >= 0 ? toPos.y : fromPos.y;
      const corridor =
        xBands && cBot > cTop + 4
          ? queryVerticalCorridorBlocked(xBands, xBandUnit, bLeft, cTop, bRight, cBot, edge.from, edge.to)
          : {
              blocked:
                cBot > cTop + 4 &&
                queryObstaclesInRect(yBands, bandUnit, bLeft + 4, cTop + 4, bRight - 4, cBot - 4, edge.from, edge.to)
                  .length > 0,
              maxRight: bRight,
              minLeft: bLeft,
            };

      if (!corridor.blocked && cBot >= cTop + 8) {
        // Adjacent cards in same column: clean vertical center-to-center link in the gap
        x1 = fromPos.x + CARD_WIDTH / 2;
        y1 = dyCenter >= 0 ? fromPos.y + fromH : fromPos.y;
        x2 = toPos.x + CARD_WIDTH / 2;
        y2 = dyCenter >= 0 ? toPos.y : toPos.y + toH;
        cx1 = x1;
        cy1 = (y1 + y2) / 2;
        cx2 = x2;
        cy2 = (y1 + y2) / 2;
      } else {
        // Intermediate cards in same column: loop smoothly outside the right margin of all blockers
        const spanY = Math.abs(dyCenter);
        const clearance = Math.min(72, Math.max(36, 28 + spanY * 0.05));
        const rightApexX = Math.max(bRight, corridor.maxRight) + clearance;
        const rightClear =
          queryObstaclesInRect(
            yBands,
            bandUnit,
            bRight + 4,
            Math.min(fromPos.y, toPos.y),
            rightApexX + 24,
            Math.max(fromPos.y + fromH, toPos.y + toH),
            edge.from,
            edge.to,
          ).length === 0;
        if (rightClear) {
          x1 = fRight;
          y1 = fromPos.y + fromH / 2;
          x2 = tRight;
          y2 = toPos.y + toH / 2;
          const avgX = 0.5 * (x1 + x2);
          const ctrlX = (4 * rightApexX - avgX) / 3;
          cx1 = ctrlX;
          cy1 = y1;
          cx2 = ctrlX;
          cy2 = y2;
        } else {
          // Right side occupied by another column -> arc cleanly to the left margin instead
          const leftApexX = Math.min(bLeft, corridor.minLeft) - clearance;
          x1 = fromPos.x;
          y1 = fromPos.y + fromH / 2;
          x2 = toPos.x;
          y2 = toPos.y + toH / 2;
          const avgX = 0.5 * (x1 + x2);
          const ctrlX = (4 * leftApexX - avgX) / 3;
          cx1 = ctrlX;
          cy1 = y1;
          cx2 = ctrlX;
          cy2 = y2;
        }
      }
    }
  } else if (layoutMode === 'radial') {
    const fCx = fromPos.x + CARD_WIDTH / 2;
    const fCy = fromPos.y + fromH / 2;
    const tCx = toPos.x + CARD_WIDTH / 2;
    const tCy = toPos.y + toH / 2;
    const dx = tCx - fCx;
    const dy = tCy - fCy;
    if (Math.abs(dx) > Math.abs(dy)) {
      x1 = dx >= 0 ? fromPos.x + CARD_WIDTH : fromPos.x;
      y1 = fCy;
      x2 = dx >= 0 ? toPos.x : toPos.x + CARD_WIDTH;
      y2 = tCy;
      cx1 = (x1 + x2) / 2;
      cy1 = y1;
      cx2 = (x1 + x2) / 2;
      cy2 = y2;
    } else {
      x1 = fCx;
      y1 = dy >= 0 ? fromPos.y + fromH : fromPos.y;
      x2 = tCx;
      y2 = dy >= 0 ? toPos.y : toPos.y + toH;
      cx1 = x1;
      cy1 = (y1 + y2) / 2;
      cx2 = x2;
      cy2 = (y1 + y2) / 2;
    }
    if (isRef && yBands.size > 0) {
      const midX = evalCubic(x1, cx1, cx2, x2, 0.5);
      const midY = evalCubic(y1, cy1, cy2, y2, 0.5);
      const blockers = queryObstaclesInRect(
        yBands,
        bandUnit,
        midX - 24,
        midY - 16,
        midX + 24,
        midY + 16,
        edge.from,
        edge.to,
      );
      if (blockers.length > 0) {
        const len = Math.hypot(x2 - x1, y2 - y1) || 1;
        const nx = -(y2 - y1) / len;
        const ny = (x2 - x1) / len;
        for (const sign of [1, -1]) {
          const push = 90 * sign;
          const testX = midX + nx * push * 0.75;
          const testY = midY + ny * push * 0.75;
          if (
            queryObstaclesInRect(yBands, bandUnit, testX - 24, testY - 14, testX + 24, testY + 14, edge.from, edge.to)
              .length === 0
          ) {
            cx1 += nx * push;
            cy1 += ny * push;
            cx2 += nx * push;
            cy2 += ny * push;
            break;
          }
        }
      }
    }
  } else if (layoutMode === 'horizontal') {
    x1 = fromPos.x + CARD_WIDTH;
    y1 = fromPos.y + fromH / 2;
    x2 = toPos.x;
    y2 = toPos.y + toH / 2;
    cx1 = (x1 + x2) / 2;
    cy1 = y1;
    cx2 = (x1 + x2) / 2;
    cy2 = y2;
  } else {
    x1 = fromPos.x + CARD_WIDTH / 2;
    y1 = fromPos.y + fromH;
    x2 = toPos.x + CARD_WIDTH / 2;
    y2 = toPos.y;
    cx1 = x1;
    cy1 = (y1 + y2) / 2;
    cx2 = x2;
    cy2 = (y1 + y2) / 2;
  }

  const rawRel = (edge.relation ?? '').replace(/\s+/g, ' ').trim();
  const relation = rawRel ? truncateGraphemesWithEllipsis(rawRel, 16, svgTextGraphemeUnits) : '';
  const pillW = relation ? Math.max(36, Math.round(measureTextUnits(relation) * 5.6 + 14)) : 0;
  let pillX = evalCubic(x1, cx1, cx2, x2, 0.5);
  let pillY = evalCubic(y1, cy1, cy2, y2, 0.5);

  if (relation && pillW > 0 && pillHitsAnyCard(yBands, bandUnit, pillX, pillY, pillW)) {
    for (const candidateT of [0.35, 0.65, 0.28, 0.72]) {
      const tx = evalCubic(x1, cx1, cx2, x2, candidateT);
      const ty = evalCubic(y1, cy1, cy2, y2, candidateT);
      if (!pillHitsAnyCard(yBands, bandUnit, tx, ty, pillW)) {
        pillX = tx;
        pillY = ty;
        break;
      }
    }
  }

  const [curveMinX, curveMaxX] = cubicBezier1DExtrema(x1, cx1, cx2, x2);
  const [curveMinY, curveMaxY] = cubicBezier1DExtrema(y1, cy1, cy2, y2);
  const minX = Math.min(curveMinX - 2, pillX - pillW / 2);
  const maxX = Math.max(curveMaxX + 2, pillX + pillW / 2);
  const minY = Math.min(curveMinY - 2, relation ? pillY - 10 : curveMinY - 2);
  const maxY = Math.max(curveMaxY + 2, relation ? pillY + 10 : curveMaxY + 2);

  return {
    isRef,
    x1,
    y1,
    cx1,
    cy1,
    cx2,
    cy2,
    x2,
    y2,
    relation,
    pillX,
    pillY,
    pillW,
    minX,
    minY,
    maxX,
    maxY,
  };
}
