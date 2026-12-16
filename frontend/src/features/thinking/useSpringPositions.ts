import { useEffect, useRef, useState } from 'react';
import { CARD_HEIGHT } from './layout';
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
}

// 阻尼时间常数 τ ≈ 75ms → 自然频率 ω = 1 / 0.075 ≈ 13.33 rad/s，临界阻尼 ζ = 0.94（约 260ms 平滑收敛且中途换向保留速度）
const OMEGA = 1 / 0.075;
const DAMPING_RATIO = 0.94;
const EPSILON_POS = 0.35;
const EPSILON_VEL = 0.6;

/**
 * requestAnimationFrame 阻尼速度继承坐标插值器：
 * - 不在 @xyflow/react 自定义节点外框开启 Motion layout FLIP（避免缩放矩阵冲突）；
 * - 逐帧推进 node.position: { x, y }，让卡片与 BezierEdge 连线锚点严丝合缝同步摆动；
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
}: UseSpringPositionsOptions): Record<string, Point2D> {
  const bodiesRef = useRef<Map<string, SpringBody>>(new Map());
  const targetsRef = useRef<Record<string, Point2D>>(targets);
  const pinnedRef = useRef<ReadonlySet<string>>(pinnedIds);
  const draggingRef = useRef<string | null>(draggingId);
  const rafRef = useRef<number | null>(null);
  const lastTimeRef = useRef<number>(0);

  const [positions, setPositions] = useState<Record<string, Point2D>>(() => ({
    ...targets,
  }));

  targetsRef.current = targets;
  pinnedRef.current = pinnedIds;
  draggingRef.current = draggingId;

  useEffect(() => {
    const bodies = bodiesRef.current;
    const nodeIds = new Set(nodes.map((n) => n.id));
    const parentMap = new Map(nodes.map((n) => [n.id, n.parent_id]));

    // 清理已移除节点的物理状态
    for (const key of Array.from(bodies.keys())) {
      if (!nodeIds.has(key)) {
        bodies.delete(key);
      }
    }

    // 为新萌发节点设置初始位置（贴近父节点底部下方偏移，产生“顺着连线长出来”的自然初速度）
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
              const startX = parentBody.x + dxTotal * 0.52;
              const startY = parentBody.y + dyTotal * 0.52;
              bodies.set(node.id, {
                x: startX,
                y: startY,
                vx: (target.x - startX) * 1.1,
                vy: (target.y - startY) * 1.1,
              });
            } else {
              const parentH = (parentId ? measuredSizes?.[parentId]?.height : undefined) ?? CARD_HEIGHT;
              const startX = parentBody.x + dxTotal * 0.58;
              const startY = parentBody.y + Math.min(parentH * 0.72, Math.max(24, dyTotal * 0.54));
              bodies.set(node.id, {
                x: startX,
                y: startY,
                vx: (target.x - startX) * 1.2,
                vy: Math.max(28, (target.y - startY) * 1.15),
              });
            }
          } else {
            bodies.set(node.id, { x: target.x, y: target.y - 14, vx: 0, vy: 22 });
          }
        }
      } else if (node.id === draggingId || pinnedIds.has(node.id)) {
        // 拖拽中与已手动锁定的节点瞬时精确落位，杜绝松手后残余 1 步惯性滑移
        bodies.set(node.id, { x: target.x, y: target.y, vx: 0, vy: 0 });
      }
    }

    const emitSnapshot = (): Record<string, Point2D> => {
      const snap: Record<string, Point2D> = {};
      for (const [id, body] of bodies.entries()) {
        snap[id] = {
          x: Math.round(body.x * 100) / 100,
          y: Math.round(body.y * 100) / 100,
        };
      }
      return snap;
    };

    if (reducedMotion || !active) {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      for (const [id, target] of Object.entries(targets)) {
        bodies.set(id, { x: target.x, y: target.y, vx: 0, vy: 0 });
      }
      setPositions(emitSnapshot());
      return;
    }

    const step = (now: number) => {
      const prevTime = lastTimeRef.current || now;
      lastTimeRef.current = now;
      // 钳制最大帧间隔避免切回前台后数值发散
      const dt = Math.min(0.032, Math.max(0.004, (now - prevTime) / 1000));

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
        // 半隐式欧拉阻尼谐振器：中途目标改变时自然继承当前瞬时速度 (vx, vy)
        const ax = OMEGA * OMEGA * dx - 2 * DAMPING_RATIO * OMEGA * body.vx;
        const ay = OMEGA * OMEGA * dy - 2 * DAMPING_RATIO * OMEGA * body.vy;
        body.vx += ax * dt;
        body.vy += ay * dt;
        body.x += body.vx * dt;
        body.y += body.vy * dt;
        moving = true;
      }

      setPositions(emitSnapshot());
      if (moving) {
        rafRef.current = requestAnimationFrame(step);
      } else {
        rafRef.current = null;
        lastTimeRef.current = 0;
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
      if (rafRef.current === null) {
        lastTimeRef.current = performance.now();
        rafRef.current = requestAnimationFrame(step);
      }
    } else {
      setPositions(emitSnapshot());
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

  return positions;
}
