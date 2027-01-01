import { useEffect, useRef, useState } from 'react';
import { CARD_HEIGHT, CARD_WIDTH, resolveSiblingSpringClearance } from './layout';
import type { LayoutMode, NodeSize, Point2D, ThinkingNode } from './types';

interface SpringBody {
  x: number;
  y: number;
  vx: number;
  vy: number;
}

interface UseSpringPositionsOptions {
  nodes: ThinkingNode[];
  targets: Record<string, Point2D>;
  measuredSizes?: Record<string, NodeSize>;
  layoutMode?: LayoutMode;
  pinnedIds: ReadonlySet<string>;
  draggingId: string | null;
  reducedMotion: boolean;
  active: boolean;
  onMovingChange?: (moving: boolean) => void;
}

// 阻尼自然频率 ω = 18 rad/s（τ ≈ 55.6ms），欠阻尼比 ζ = 0.94（过冲仅 0.017%，约 350ms 与镜头同步无超调落定并提早停表省帧）
export const SPRING_OMEGA = 18;
export const SPRING_DAMPING_RATIO = 0.94;
const EPSILON_POS = 0.35;
const EPSILON_VEL = 0.6;

/**
 * 一维欠阻尼谐振子闭合解析推进器（Exact Closed-Form Underdamped Harmonic Oscillator）：
 * - 对任意步长 dt > 0 给出二阶常微分方程 u'' + 2ζω u' + ω² u = 0（其中 u = x - target）的精确解析解；
 * - 严格满足半群帧率无关性：120Hz 连跑两帧（2 × 8.33ms）与 60Hz 单帧（16.67ms）或掉帧大步长的轨迹和速度在机器精度下完全一致；
 * - 无条件数值稳定，中途 target 跳变时自动以当前 (x, v) 作为新初值实现 C¹ 连续速度继承。
 */
export function stepAnalyticalSpring1D(
  pos: number,
  vel: number,
  target: number,
  dt: number,
  omega: number = SPRING_OMEGA,
  zeta: number = SPRING_DAMPING_RATIO,
): { pos: number; vel: number } {
  if (dt <= 0) return { pos, vel };
  const u0 = pos - target;
  const decay = Math.exp(-zeta * omega * dt);
  if (zeta < 1) {
    const omegaD = omega * Math.sqrt(1 - zeta * zeta);
    const angle = omegaD * dt;
    const cosA = Math.cos(angle);
    const sinA = Math.sin(angle);
    const c2 = (vel + zeta * omega * u0) / omegaD;
    const uNext = decay * (u0 * cosA + c2 * sinA);
    const vNext =
      decay * (vel * cosA - ((zeta * omega * vel + omega * omega * u0) / omegaD) * sinA);
    return { pos: target + uNext, vel: vNext };
  }
  // ζ === 1 临界阻尼退化分支
  const c2 = vel + omega * u0;
  const uNext = decay * (u0 + c2 * dt);
  const vNext = decay * (vel - omega * c2 * dt);
  return { pos: target + uNext, vel: vNext };
}

/**
 * requestAnimationFrame 精确解析阻尼弹簧坐标插值器：
 * - 不在 @xyflow/react 自定义节点外框开启 Motion layout FLIP（避免缩放矩阵冲突）；
 * - 逐帧推进 node.position: { x, y }，让卡片与 BezierEdge 连线锚点严丝合缝同步摆动；
 * - 对已收敛静止的节点复用上一帧 { x, y } 对象引用，配合两段式 flowNodes 缓存实现静止卡片零 React 重渲染；
 * - 全部收敛后自动停止 rAF，空闲时零 CPU/GPU 消耗；
 * - reducedMotion 或窗口失焦时直接落位，不空转动画。
 */
export function useSpringPositions({
  nodes,
  targets,
  measuredSizes,
  layoutMode = 'vertical',
  pinnedIds,
  draggingId,
  reducedMotion,
  active,
  onMovingChange,
}: UseSpringPositionsOptions): Record<string, Point2D> {
  const bodiesRef = useRef<Map<string, SpringBody>>(new Map());
  const prevSnapRef = useRef<Record<string, Point2D>>({});
  const nodesRef = useRef<ThinkingNode[]>(nodes);
  const targetsRef = useRef<Record<string, Point2D>>(targets);
  const measuredSizesRef = useRef<Record<string, NodeSize> | undefined>(measuredSizes);
  const layoutModeRef = useRef<LayoutMode>(layoutMode);
  const pinnedRef = useRef<ReadonlySet<string>>(pinnedIds);
  const draggingRef = useRef<string | null>(draggingId);
  const onMovingChangeRef = useRef<((moving: boolean) => void) | undefined>(onMovingChange);
  const wasMovingRef = useRef(false);
  const rafRef = useRef<number | null>(null);
  const lastTimeRef = useRef<number>(0);

  const [positions, setPositions] = useState<Record<string, Point2D>>(() => {
    const initial: Record<string, Point2D> = { ...targets };
    prevSnapRef.current = initial;
    return initial;
  });

  nodesRef.current = nodes;
  targetsRef.current = targets;
  measuredSizesRef.current = measuredSizes;
  layoutModeRef.current = layoutMode;
  pinnedRef.current = pinnedIds;
  draggingRef.current = draggingId;
  onMovingChangeRef.current = onMovingChange;

  useEffect(() => {
    const bodies = bodiesRef.current;
    const nodeIds = new Set(nodes.map((n) => n.id));
    const parentMap = new Map(nodes.map((n) => [n.id, n.parent_id]));

    const notifyMoving = (nextMoving: boolean) => {
      if (wasMovingRef.current !== nextMoving) {
        wasMovingRef.current = nextMoving;
        onMovingChangeRef.current?.(nextMoving);
      }
    };

    // 清理已移除节点的物理状态
    for (const key of Array.from(bodies.keys())) {
      if (!nodeIds.has(key)) {
        bodies.delete(key);
      }
    }

    // 为新萌发或刚展开的子节点设置出口端口锚定初值（从父卡片连接端口顺着流向舒展而出）
    for (const node of nodes) {
      const target = targets[node.id];
      if (!target) continue;
      if (!bodies.has(node.id)) {
        if (reducedMotion || !active) {
          bodies.set(node.id, { x: target.x, y: target.y, vx: 0, vy: 0 });
        } else {
          const parentId = parentMap.get(node.id);
          const parentBody = parentId ? bodies.get(parentId) : undefined;
          if (parentBody) {
            const dxTotal = target.x - parentBody.x;
            const dyTotal = target.y - parentBody.y;
            if (layoutMode === 'radial') {
              const startX = parentBody.x + dxTotal * 0.46;
              const startY = parentBody.y + dyTotal * 0.46;
              bodies.set(node.id, {
                x: startX,
                y: startY,
                vx: (target.x - startX) * 1.15,
                vy: (target.y - startY) * 1.15,
              });
            } else if (layoutMode === 'horizontal') {
              const startX = parentBody.x + Math.min(CARD_WIDTH * 0.62, Math.max(36, dxTotal * 0.45));
              const startY = parentBody.y + dyTotal * 0.38;
              bodies.set(node.id, {
                x: startX,
                y: startY,
                vx: Math.max(36, (target.x - startX) * 1.25),
                vy: (target.y - startY) * 1.15,
              });
            } else {
              const parentH = (parentId ? measuredSizes?.[parentId]?.height : undefined) ?? CARD_HEIGHT;
              const startX = parentBody.x + dxTotal * 0.44;
              const startY = parentBody.y + Math.min(parentH * 0.66, Math.max(24, dyTotal * 0.48));
              bodies.set(node.id, {
                x: startX,
                y: startY,
                vx: (target.x - startX) * 1.2,
                vy: Math.max(28, (target.y - startY) * 1.18),
              });
            }
          } else if (layoutMode === 'horizontal') {
            bodies.set(node.id, { x: target.x - 16, y: target.y, vx: 24, vy: 0 });
          } else {
            bodies.set(node.id, { x: target.x, y: target.y - 14, vx: 0, vy: 22 });
          }
        }
      } else if (node.id === draggingId || pinnedIds.has(node.id)) {
        // 拖拽中与已手动锁定的节点瞬时精确落位，杜绝松手后残余 1 步惯性滑移
        bodies.set(node.id, { x: target.x, y: target.y, vx: 0, vy: 0 });
      }
    }

    const commitSnapshotIfChanged = (): void => {
      const prevSnap = prevSnapRef.current;
      const rawSnap: Record<string, Point2D> = {};
      for (const [id, body] of bodies.entries()) {
        rawSnap[id] = {
          x: Math.round(body.x * 100) / 100,
          y: Math.round(body.y * 100) / 100,
        };
      }
      const activeDrag = draggingRef.current;
      const currentPinned = pinnedRef.current;
      const fixedIds = activeDrag ? new Set([...currentPinned, activeDrag]) : currentPinned;
      const clearedSnap = resolveSiblingSpringClearance(
        nodesRef.current,
        rawSnap,
        targetsRef.current,
        measuredSizesRef.current,
        layoutModeRef.current,
        fixedIds,
      );

      const snap: Record<string, Point2D> = {};
      let anyChanged = false;
      let nextCount = 0;
      for (const [id, pt] of Object.entries(clearedSnap)) {
        nextCount += 1;
        const rx = Math.round(pt.x * 100) / 100;
        const ry = Math.round(pt.y * 100) / 100;
        const prevPt = prevSnap[id];
        if (prevPt && prevPt.x === rx && prevPt.y === ry) {
          snap[id] = prevPt;
        } else {
          snap[id] = { x: rx, y: ry };
          anyChanged = true;
        }
      }

      if (!anyChanged && Object.keys(prevSnap).length !== nextCount) {
        anyChanged = true;
      }

      if (anyChanged) {
        prevSnapRef.current = snap;
        setPositions(snap);
      }
    };

    if (reducedMotion || !active) {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      for (const [id, target] of Object.entries(targets)) {
        bodies.set(id, { x: target.x, y: target.y, vx: 0, vy: 0 });
      }
      notifyMoving(false);
      commitSnapshotIfChanged();
      return;
    }

    const step = (now: number) => {
      const prevTime = lastTimeRef.current || now;
      lastTimeRef.current = now;
      // 解析推进器对大步长无条件稳定；钳制上限 64ms 防止后台长挂起恢复瞬间跳变过快
      const dt = Math.min(0.064, Math.max(0.001, (now - prevTime) / 1000));

      const currentTargets = targetsRef.current;
      const activeDrag = draggingRef.current;
      let moving = false;

      for (const [id, body] of bodies.entries()) {
        const target = currentTargets[id];
        if (!target) continue;
        if (id === activeDrag || pinnedRef.current.has(id)) {
          body.x = target.x;
          body.y = target.y;
          body.vx = 0;
          body.vy = 0;
          continue;
        }
        const dx = target.x - body.x;
        const dy = target.y - body.y;
        if (
          Math.abs(dx) < EPSILON_POS &&
          Math.abs(dy) < EPSILON_POS &&
          Math.abs(body.vx) < EPSILON_VEL &&
          Math.abs(body.vy) < EPSILON_VEL
        ) {
          body.x = target.x;
          body.y = target.y;
          body.vx = 0;
          body.vy = 0;
          continue;
        }

        const nextX = stepAnalyticalSpring1D(body.x, body.vx, target.x, dt);
        const nextY = stepAnalyticalSpring1D(body.y, body.vy, target.y, dt);
        if (
          Math.abs(target.x - nextX.pos) < EPSILON_POS &&
          Math.abs(target.y - nextY.pos) < EPSILON_POS &&
          Math.abs(nextX.vel) < EPSILON_VEL &&
          Math.abs(nextY.vel) < EPSILON_VEL
        ) {
          body.x = target.x;
          body.y = target.y;
          body.vx = 0;
          body.vy = 0;
        } else {
          body.x = nextX.pos;
          body.y = nextY.pos;
          body.vx = nextX.vel;
          body.vy = nextY.vel;
          moving = true;
        }
      }

      commitSnapshotIfChanged();
      if (moving) {
        notifyMoving(true);
        rafRef.current = requestAnimationFrame(step);
      } else {
        rafRef.current = null;
        lastTimeRef.current = 0;
        notifyMoving(false);
      }
    };

    // 若存在任何未收敛节点，启动或续接 rAF
    let needsLoop = false;
    for (const [id, body] of bodies.entries()) {
      const target = targets[id];
      if (!target) continue;
      if (
        Math.abs(target.x - body.x) >= EPSILON_POS ||
        Math.abs(target.y - body.y) >= EPSILON_POS ||
        Math.abs(body.vx) >= EPSILON_VEL ||
        Math.abs(body.vy) >= EPSILON_VEL
      ) {
        needsLoop = true;
        break;
      }
    }

    if (needsLoop) {
      notifyMoving(true);
      if (rafRef.current === null) {
        lastTimeRef.current = performance.now();
        rafRef.current = requestAnimationFrame(step);
      }
    } else {
      notifyMoving(false);
      commitSnapshotIfChanged();
    }
  }, [nodes, targets, measuredSizes, layoutMode, pinnedIds, draggingId, reducedMotion, active]);

  useEffect(() => {
    return () => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
    };
  }, []);

  let hasMissingNode = false;
  for (const node of nodes) {
    if (targets[node.id] && !positions[node.id]) {
      hasMissingNode = true;
      break;
    }
  }
  if (!hasMissingNode) return positions;
  const merged: Record<string, Point2D> = { ...positions };
  for (const node of nodes) {
    const tgt = targets[node.id];
    if (tgt && !merged[node.id]) merged[node.id] = tgt;
  }
  const fixed = draggingId ? new Set([...pinnedIds, draggingId]) : pinnedIds;
  return resolveSiblingSpringClearance(nodes, merged, targets, measuredSizes, layoutMode, fixed);
}
