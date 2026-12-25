import { ViewportPortal, useReactFlow } from '@xyflow/react';
import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  type RefObject,
} from 'react';
import {
  playDotArriveCardSound,
  playDotEmergeSound,
  playDotRailSnapSound,
} from '../../ui/sound';
import type { ThinkingFlowNode } from './ThinkingCardNode';
import type { ThinkingFlowEdge } from './ThinkingEdge';
import type { ViewportSafeInsets } from './ThinkingGraphPane';
import {
  CARD_CORNER_RADIUS,
  WATER_RIPPLE_RING_COUNT,
  buildDotRoamScene,
  computeFreeFlightEdgePanViewport,
  computeOrbSurfaceVisual,
  computeRoamArrivalViewport,
  computeWaterRippleRings,
  createInitialDotRoamState,
  evalCubicBezierTangent,
  stepDotRoamPhysics,
  type DotRoamPhysicsState,
  type DotRoamScene,
} from './dotRoam';
import type { ArrowDirectionKey } from './treeNavigation';
import type {
  CardKind,
  LayoutMode,
  NodeSize,
  Point2D,
  ThinkingGraphState,
} from './types';

const ARROW_KEYS: ReadonlySet<string> = new Set([
  'ArrowUp',
  'ArrowDown',
  'ArrowLeft',
  'ArrowRight',
]);

function isArrowKey(key: string): key is ArrowDirectionKey {
  return ARROW_KEYS.has(key);
}

const TRAIL_CAPACITY = 8;
const RAIL_FADE_MS = 220;
const RIPPLE_DURATION_MS = 340;
const PORT_MARKER_POOL_SIZE = 12;

const KIND_COLOR_VAR: Record<CardKind, string> = {
  issue: 'var(--tg-issue)',
  conclusion: 'var(--tg-conclusion)',
  formula: 'var(--tg-formula)',
  source: 'var(--tg-source)',
  fact: 'var(--tg-fact)',
  action: 'var(--tg-action)',
  option: 'var(--tg-option)',
  pro: 'var(--tg-pro)',
  con: 'var(--tg-con)',
  ghost_question: 'var(--tg-ghost)',
};

export interface DotRoamOverlayProps {
  windowActive: boolean;
  reducedMotion: boolean;
  paused: boolean;
  graph: ThinkingGraphState;
  flowNodes: readonly ThinkingFlowNode[];
  targetPositions: Record<string, Point2D>;
  measuredSizes: Record<string, NodeSize>;
  layoutMode: LayoutMode;
  selectedNodeId: string | null;
  focusedNodeId: string | null;
  canvasWrapRef: RefObject<HTMLDivElement | null>;
  safeViewportInsets?: ViewportSafeInsets;
  onArriveNode: (nodeId: string) => void;
}

export function DotRoamOverlay({
  windowActive,
  reducedMotion,
  paused,
  graph,
  flowNodes,
  targetPositions,
  measuredSizes,
  layoutMode,
  selectedNodeId,
  focusedNodeId,
  canvasWrapRef,
  safeViewportInsets,
  onArriveNode,
}: DotRoamOverlayProps) {
  const { getViewport, setViewport } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();
  const rawClipId = useId();
  const cardClipId = `tg-dot-roam-card-clip-${rawClipId.replace(/[^a-zA-Z0-9_-]/g, '')}`;

  const orbGroupRef = useRef<SVGGElement>(null);
  const orbHaloWrapRef = useRef<SVGGElement>(null);
  const orbBodyWrapRef = useRef<SVGGElement>(null);
  const chevronRef = useRef<SVGPathElement>(null);
  const trailRef = useRef<SVGPolylineElement>(null);
  const tetherRef = useRef<SVGLineElement>(null);
  const railPathRef = useRef<SVGPathElement>(null);
  const rippleRef = useRef<SVGCircleElement>(null);
  const cardClipRectRef = useRef<SVGRectElement>(null);
  const waterRippleRefs = useRef<Array<SVGCircleElement | null>>([]);
  const portsGroupRef = useRef<SVGGElement>(null);
  const portMarkerRefs = useRef<Array<SVGCircleElement | null>>([]);
  const lastPortsKeyRef = useRef('');
  const lastClipKeyRef = useRef('');

  const livePositions = useMemo<Record<string, Point2D>>(() => {
    const map: Record<string, Point2D> = { ...targetPositions };
    for (const fn of flowNodes) {
      map[fn.id] = fn.position;
    }
    return map;
  }, [flowNodes, targetPositions]);

  const scene = useMemo<DotRoamScene>(
    () =>
      buildDotRoamScene(
        graph.nodes,
        graph.edges,
        livePositions,
        measuredSizes,
        layoutMode,
      ),
    [graph.nodes, graph.edges, livePositions, measuredSizes, layoutMode],
  );

  const sceneRef = useRef<DotRoamScene>(scene);
  sceneRef.current = scene;
  const targetPositionsRef = useRef<Record<string, Point2D>>(targetPositions);
  targetPositionsRef.current = targetPositions;
  const measuredSizesRef = useRef<Record<string, NodeSize>>(measuredSizes);
  measuredSizesRef.current = measuredSizes;
  const safeInsetsRef = useRef<ViewportSafeInsets | undefined>(safeViewportInsets);
  safeInsetsRef.current = safeViewportInsets;
  const onArriveNodeRef = useRef(onArriveNode);
  onArriveNodeRef.current = onArriveNode;
  const reducedMotionRef = useRef(reducedMotion);
  reducedMotionRef.current = reducedMotion;

  const pressedArrowsRef = useRef<Set<ArrowDirectionKey>>(new Set());
  /** 锁存小于单帧时长（<16ms）的极短点按方向键脉冲，确保沉入隐去态下轻敲一下方向键也必定唤醒浮出 */
  const latchedArrowsRef = useRef<Set<ArrowDirectionKey>>(new Set());
  const shiftBoostRef = useRef(false);
  const trailPointsRef = useRef<Point2D[]>([]);
  const cameraPullUntilRef = useRef(0);
  const railFadeStartRef = useRef<number | null>(null);
  const rippleStartRef = useRef<{ x: number; y: number; at: number } | null>(null);
  const syncedNodeIdRef = useRef<string | null>(null);
  const submergedIdleKeyRef = useRef<string | null>(null);

  const physicsRef = useRef<DotRoamPhysicsState>(
    createInitialDotRoamState({ x: 0, y: 0 }, null),
  );
  const initializedRef = useRef(false);

  const syncDomFromState = (st: DotRoamPhysicsState, now: number) => {
    const surfaceVisual = computeOrbSurfaceVisual(st, reducedMotionRef.current);

    const orb = orbGroupRef.current;
    if (orb) {
      const rx = Math.round(st.pos.x * 10) / 10;
      const ry = Math.round(st.pos.y * 10) / 10;
      orb.setAttribute('transform', `translate(${rx}, ${ry})`);
      orb.setAttribute('data-x', String(Math.round(st.pos.x)));
      orb.setAttribute('data-y', String(Math.round(st.pos.y)));
      orb.setAttribute('data-phase', st.phase);
      orb.setAttribute('data-presence', st.presence);
      orb.setAttribute('data-active-card-id', st.activeCardId ?? '');
      orb.setAttribute('data-last-node-id', st.lastVisitedNodeId ?? '');
      orb.setAttribute('data-rail-edge-id', st.rail?.edgeId ?? '');
      orb.style.opacity = surfaceVisual.orbOpacity.toFixed(3);
    }

    const haloWrap = orbHaloWrapRef.current;
    if (haloWrap) {
      const hs = Math.round(surfaceVisual.haloScale * 1000) / 1000;
      haloWrap.setAttribute('transform', hs === 1 ? '' : `scale(${hs})`);
      haloWrap.style.opacity = surfaceVisual.haloOpacity.toFixed(3);
    }

    const bodyWrap = orbBodyWrapRef.current;
    if (bodyWrap) {
      const bs = Math.round(surfaceVisual.bodyScale * 1000) / 1000;
      bodyWrap.setAttribute('transform', bs === 1 ? '' : `scale(${bs})`);
    }

    // 同步当前驻留卡片圆角矩形裁剪框，使沉入/浮出水波自然止于卡片边缘而不外溢至画布空白区
    const clipCardId = st.activeCardId ?? st.lastVisitedNodeId;
    const clipCard = clipCardId ? sceneRef.current.cardsById.get(clipCardId) : undefined;
    const clipRectEl = cardClipRectRef.current;
    if (clipRectEl && clipCard) {
      const cx = Math.round(clipCard.x * 10) / 10;
      const cy = Math.round(clipCard.y * 10) / 10;
      const cw = Math.round(clipCard.width * 10) / 10;
      const ch = Math.round(clipCard.height * 10) / 10;
      const clipKey = `${cx},${cy},${cw},${ch}`;
      if (clipKey !== lastClipKeyRef.current) {
        lastClipKeyRef.current = clipKey;
        clipRectEl.setAttribute('x', String(cx));
        clipRectEl.setAttribute('y', String(cy));
        clipRectEl.setAttribute('width', String(cw));
        clipRectEl.setAttribute('height', String(ch));
      }
    }

    // 渲染三道错峰同心水波涟漪（沉入与浮出阶段激活，其余时刻零开销静默）
    const waterRings = computeWaterRippleRings(st.waterRipple, reducedMotionRef.current);
    const rippleMode = st.waterRipple?.mode ?? '';
    for (let i = 0; i < WATER_RIPPLE_RING_COUNT; i += 1) {
      const ringEl = waterRippleRefs.current[i];
      if (!ringEl) continue;
      const ring = waterRings[i];
      if (!ring) {
        ringEl.style.opacity = '0';
        continue;
      }
      ringEl.setAttribute('cx', String(ring.cx));
      ringEl.setAttribute('cy', String(ring.cy));
      ringEl.setAttribute('r', ring.radius.toFixed(1));
      ringEl.setAttribute('data-mode', rippleMode);
      ringEl.style.strokeWidth = `${ring.strokeWidth.toFixed(2)}px`;
      ringEl.style.opacity = ring.opacity.toFixed(3);
    }

    const portsGroup = portsGroupRef.current;
    if (portsGroup) {
      portsGroup.style.opacity = surfaceVisual.ambientOpacity.toFixed(3);
    }

    // 在当前卡片边框的连线连接处渲染去重后的轻光端口标记（零额外 DOM 分配）
    const activePorts =
      st.phase === 'free' && st.activeCardId
        ? (sceneRef.current.portsByCardId.get(st.activeCardId) ?? [])
        : [];
    const uniquePorts: Array<{ x: number; y: number; active: boolean }> = [];
    for (const port of activePorts) {
      const px = Math.round(port.point.x * 10) / 10;
      const py = Math.round(port.point.y * 10) / 10;
      const nearTether = Boolean(st.tether && st.tether.edgeId === port.edgeId);
      const existing = uniquePorts.find(
        (u) => Math.abs(u.x - px) < 2 && Math.abs(u.y - py) < 2,
      );
      if (existing) {
        if (nearTether) existing.active = true;
      } else if (uniquePorts.length < PORT_MARKER_POOL_SIZE) {
        uniquePorts.push({ x: px, y: py, active: nearTether });
      }
    }
    const portsKey = uniquePorts
      .map((p) => `${p.x},${p.y},${p.active ? 1 : 0}`)
      .join(';');
    if (portsKey !== lastPortsKeyRef.current) {
      lastPortsKeyRef.current = portsKey;
      for (let i = 0; i < PORT_MARKER_POOL_SIZE; i += 1) {
        const el = portMarkerRefs.current[i];
        if (!el) continue;
        const entry = uniquePorts[i];
        if (!entry) {
          el.style.opacity = '0';
          continue;
        }
        el.setAttribute('cx', String(entry.x));
        el.setAttribute('cy', String(entry.y));
        el.setAttribute('r', entry.active ? '4.5' : '3.2');
        el.style.opacity = entry.active ? '0.96' : '0.62';
      }
    }

    const chevron = chevronRef.current;
    if (chevron) {
      let dirX = st.vel.x;
      let dirY = st.vel.y;
      if (st.phase === 'rail' && st.rail) {
        const edge = sceneRef.current.edgesById.get(st.rail.edgeId);
        if (edge) {
          const tan = evalCubicBezierTangent(edge, st.rail.currentT);
          const sign = st.rail.direction === 'forward' ? 1 : -1;
          dirX = tan.x * sign;
          dirY = tan.y * sign;
        }
      }
      const speed = Math.hypot(dirX, dirY);
      if (speed > 4) {
        const deg = Math.round((Math.atan2(dirY, dirX) * 180) / Math.PI);
        chevron.setAttribute('transform', `rotate(${deg})`);
        chevron.style.opacity = '1';
      } else {
        chevron.style.opacity = '0';
      }
    }

    const trailEl = trailRef.current;
    if (trailEl) {
      if (
        reducedMotionRef.current ||
        st.presence === 'submerged' ||
        trailPointsRef.current.length < 2
      ) {
        trailEl.setAttribute('points', '');
        trailEl.style.opacity = '0';
      } else {
        const pts = trailPointsRef.current
          .map((p) => `${Math.round(p.x * 10) / 10},${Math.round(p.y * 10) / 10}`)
          .join(' ');
        trailEl.setAttribute('points', pts);
        trailEl.style.opacity = surfaceVisual.ambientOpacity.toFixed(3);
      }
    }

    const tetherEl = tetherRef.current;
    if (tetherEl) {
      if (
        !reducedMotionRef.current &&
        st.tether &&
        st.phase === 'free' &&
        surfaceVisual.ambientOpacity > 0.01
      ) {
        tetherEl.setAttribute('x1', String(Math.round(st.pos.x * 10) / 10));
        tetherEl.setAttribute('y1', String(Math.round(st.pos.y * 10) / 10));
        tetherEl.setAttribute('x2', String(Math.round(st.tether.point.x * 10) / 10));
        tetherEl.setAttribute('y2', String(Math.round(st.tether.point.y * 10) / 10));
        tetherEl.style.opacity = (0.72 * surfaceVisual.ambientOpacity).toFixed(3);
      } else {
        tetherEl.style.opacity = '0';
      }
    }

    const railEl = railPathRef.current;
    if (railEl && railFadeStartRef.current !== null) {
      const elapsed = now - railFadeStartRef.current;
      if (elapsed >= RAIL_FADE_MS || reducedMotionRef.current) {
        railEl.style.opacity = '0';
        railFadeStartRef.current = null;
      } else {
        railEl.style.opacity = (1 - elapsed / RAIL_FADE_MS).toFixed(2);
      }
    }

    const rippleEl = rippleRef.current;
    if (rippleEl) {
      const rip = rippleStartRef.current;
      if (!rip || reducedMotionRef.current) {
        rippleEl.style.opacity = '0';
      } else {
        const elapsed = now - rip.at;
        if (elapsed >= RIPPLE_DURATION_MS) {
          rippleEl.style.opacity = '0';
          rippleStartRef.current = null;
        } else {
          const p = elapsed / RIPPLE_DURATION_MS;
          const eased = 1 - Math.pow(1 - p, 3);
          rippleEl.setAttribute('cx', String(Math.round(rip.x * 10) / 10));
          rippleEl.setAttribute('cy', String(Math.round(rip.y * 10) / 10));
          rippleEl.setAttribute('r', (8 + 28 * eased).toFixed(1));
          rippleEl.style.opacity = (0.76 * (1 - p)).toFixed(2);
        }
      }
    }
  };

  // 首次挂载时将光点锚定在当前选中卡片（无选中时取首个根节点）中心，避免首帧闪在 (0, 0)
  useLayoutEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;
    const anchorId =
      selectedNodeId ??
      focusedNodeId ??
      graph.nodes.find((n) => !n.parent_id)?.id ??
      graph.nodes[0]?.id ??
      null;
    const card = anchorId ? scene.cardsById.get(anchorId) : undefined;
    const startPos: Point2D = card
      ? { x: card.centerX, y: card.centerY }
      : { x: 0, y: 0 };
    syncedNodeIdRef.current = anchorId;
    physicsRef.current = createInitialDotRoamState(startPos, anchorId);
    trailPointsRef.current = [startPos];
    syncDomFromState(physicsRef.current, performance.now());
  }, [selectedNodeId, focusedNodeId, graph.nodes, scene]);

  // 外部鼠标点选切换另一张语义卡片时，将光点同步泊入新点选的卡片中心
  useEffect(() => {
    if (!initializedRef.current) return;
    if (!selectedNodeId || selectedNodeId === syncedNodeIdRef.current) return;
    const card = sceneRef.current.cardsById.get(selectedNodeId);
    if (!card) return;
    syncedNodeIdRef.current = selectedNodeId;
    const pos: Point2D = { x: card.centerX, y: card.centerY };
    physicsRef.current = createInitialDotRoamState(pos, selectedNodeId);
    trailPointsRef.current = [pos];
    syncDomFromState(physicsRef.current, performance.now());
  }, [selectedNodeId]);

  useEffect(() => {
    if (paused || !windowActive) {
      pressedArrowsRef.current.clear();
      latchedArrowsRef.current.clear();
      shiftBoostRef.current = false;
    }
  }, [paused, windowActive]);

  useEffect(() => {
    if (paused) return;

    const shouldIgnoreTarget = (target: EventTarget | null): boolean => {
      if (target instanceof HTMLElement) {
        const tag = target.tagName;
        if (
          tag === 'INPUT' ||
          tag === 'TEXTAREA' ||
          tag === 'SELECT' ||
          tag === 'MATH-FIELD' ||
          target.isContentEditable ||
          Boolean(
            target.closest(
              'math-field, .tg-formula-mathfield, .tg-focus-bar, .tg-ref-reader-drawer, .tg-qa-panel, .tg-tour-hud',
            ),
          )
        ) {
          return true;
        }
      }
      if (document.querySelector('dialog[open], [role="dialog"]')) return true;
      return false;
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing) return;
      if (shouldIgnoreTarget(event.target)) {
        pressedArrowsRef.current.clear();
        latchedArrowsRef.current.clear();
        shiftBoostRef.current = false;
        return;
      }
      if (event.key === 'Shift') {
        shiftBoostRef.current = true;
        return;
      }
      if (
        isArrowKey(event.key) &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey
      ) {
        event.preventDefault();
        event.stopPropagation();
        pressedArrowsRef.current.add(event.key);
        latchedArrowsRef.current.add(event.key);
        shiftBoostRef.current = event.shiftKey;
      }
    };

    const onKeyUp = (event: KeyboardEvent) => {
      if (event.key === 'Shift') {
        shiftBoostRef.current = false;
        return;
      }
      if (isArrowKey(event.key)) {
        pressedArrowsRef.current.delete(event.key);
        shiftBoostRef.current = event.shiftKey;
      }
    };

    const onBlur = () => {
      pressedArrowsRef.current.clear();
      latchedArrowsRef.current.clear();
      shiftBoostRef.current = false;
    };

    window.addEventListener('keydown', onKeyDown, { capture: true });
    window.addEventListener('keyup', onKeyUp, { capture: true });
    window.addEventListener('blur', onBlur);
    return () => {
      window.removeEventListener('keydown', onKeyDown, { capture: true });
      window.removeEventListener('keyup', onKeyUp, { capture: true });
      window.removeEventListener('blur', onBlur);
    };
  }, [paused]);

  // 60/120fps 纯 DOM 引用驱动物理推进环（漫游期间零 React 组件重渲染）
  useEffect(() => {
    if (!windowActive) return;
    let rafId = 0;
    let lastNow = performance.now();

    const frame = (now: number) => {
      const dtSec = (now - lastNow) / 1000;
      lastNow = now;

      const keys = pressedArrowsRef.current;
      const latched = latchedArrowsRef.current;
      const hasRight = keys.has('ArrowRight') || latched.has('ArrowRight');
      const hasLeft = keys.has('ArrowLeft') || latched.has('ArrowLeft');
      const hasDown = keys.has('ArrowDown') || latched.has('ArrowDown');
      const hasUp = keys.has('ArrowUp') || latched.has('ArrowUp');
      latched.clear();

      const inputVec: Point2D = paused
        ? { x: 0, y: 0 }
        : {
            x: (hasRight ? 1 : 0) - (hasLeft ? 1 : 0),
            y: (hasDown ? 1 : 0) - (hasUp ? 1 : 0),
          };

      const currentVp = getViewport();
      const step = stepDotRoamPhysics(
        physicsRef.current,
        inputVec,
        sceneRef.current,
        dtSec,
        now,
        currentVp.zoom,
        {
          boost: shiftBoostRef.current,
          reducedMotion: reducedMotionRef.current,
          paused,
        },
      );
      physicsRef.current = step.state;

      // 更新彗星拖尾采样缓冲（完全沉入隐去时清空残尾，防止下次浮出残留旧折线）
      const trail = trailPointsRef.current;
      if (step.state.presence === 'submerged') {
        trail.length = 0;
        trail.push({ x: step.state.pos.x, y: step.state.pos.y });
      } else {
        const lastPt = trail[trail.length - 1];
        if (
          !lastPt ||
          Math.hypot(step.state.pos.x - lastPt.x, step.state.pos.y - lastPt.y) >= 1.8
        ) {
          trail.push({ x: step.state.pos.x, y: step.state.pos.y });
          if (trail.length > TRAIL_CAPACITY) {
            trail.shift();
          }
        } else if (
          step.state.phase === 'free' &&
          Math.hypot(step.state.vel.x, step.state.vel.y) < 2 &&
          trail.length > 1
        ) {
          trail.shift();
        }
      }

      const wrapEl = canvasWrapRef.current;
      const containerSize: NodeSize = {
        width: wrapEl?.clientWidth || 960,
        height: wrapEl?.clientHeight || 640,
      };

      for (const ev of step.events) {
        if (ev.type === 'rail_enter') {
          playDotRailSnapSound();
          const railEl = railPathRef.current;
          if (railEl) {
            railEl.setAttribute('d', ev.svgPath);
            railEl.style.stroke = KIND_COLOR_VAR[ev.targetKind];
            railEl.style.opacity = '1';
            railFadeStartRef.current = null;
          }
          const arrivalVp = computeRoamArrivalViewport(
            ev.targetNodeId,
            targetPositionsRef.current,
            measuredSizesRef.current,
            currentVp,
            containerSize,
            safeInsetsRef.current,
          );
          if (arrivalVp) {
            const pullDuration = reducedMotionRef.current
              ? 0
              : Math.max(340, Math.round(ev.durationMs * 0.95));
            cameraPullUntilRef.current = now + pullDuration + 25;
            void setViewport(arrivalVp, { duration: pullDuration });
          }
        } else if (ev.type === 'rail_arrive') {
          playDotArriveCardSound();
          railFadeStartRef.current = now;
          rippleStartRef.current = {
            x: ev.landingPos.x,
            y: ev.landingPos.y,
            at: now,
          };
          syncedNodeIdRef.current = ev.targetNodeId;
          onArriveNodeRef.current(ev.targetNodeId);
        } else if (ev.type === 'dot_emerge') {
          playDotEmergeSound();
        }
      }

      // 超高展开卡片内上下移动逼近视口安全边缘时柔和跟移镜头
      if (
        step.state.phase === 'free' &&
        step.events.length === 0 &&
        now >= cameraPullUntilRef.current &&
        Math.hypot(step.state.vel.x, step.state.vel.y) > 2
      ) {
        const edgePanVp = computeFreeFlightEdgePanViewport(
          step.state.pos,
          currentVp,
          containerSize,
          safeInsetsRef.current,
        );
        if (edgePanVp) {
          void setViewport(edgePanVp);
        }
      }

      // 完全沉入隐去且无任何残余滑索/水波退场动画时短路每帧 SVG 属性覆写
      if (
        step.state.presence === 'submerged' &&
        step.state.waterRipple === null &&
        railFadeStartRef.current === null &&
        rippleStartRef.current === null
      ) {
        const idleKey = `${Math.round(step.state.pos.x * 10)},${Math.round(step.state.pos.y * 10)},${step.state.activeCardId ?? ''}`;
        if (submergedIdleKeyRef.current !== idleKey) {
          submergedIdleKeyRef.current = idleKey;
          syncDomFromState(step.state, now);
        }
      } else {
        submergedIdleKeyRef.current = null;
        syncDomFromState(step.state, now);
      }
      rafId = requestAnimationFrame(frame);
    };

    rafId = requestAnimationFrame(frame);
    return () => cancelAnimationFrame(rafId);
  }, [windowActive, paused, canvasWrapRef, getViewport, setViewport]);

  return (
    <ViewportPortal>
      <svg
        className="tg-dot-roam-layer"
        width="1"
        height="1"
        aria-hidden="true"
      >
        <defs>
          <clipPath id={cardClipId}>
            <rect
              ref={cardClipRectRef}
              x="0"
              y="0"
              width="0"
              height="0"
              rx={CARD_CORNER_RADIUS}
              ry={CARD_CORNER_RADIUS}
            />
          </clipPath>
        </defs>
        <path
          ref={railPathRef}
          className="tg-dot-roam-rail"
          fill="none"
          style={{ opacity: 0 }}
        />
        <g ref={portsGroupRef} className="tg-dot-roam-ports">
          {Array.from({ length: PORT_MARKER_POOL_SIZE }, (_, idx) => (
            <circle
              key={idx}
              ref={(el) => {
                portMarkerRefs.current[idx] = el;
              }}
              className="tg-dot-roam-port-marker"
              r="3.2"
              style={{ opacity: 0 }}
            />
          ))}
        </g>
        <line
          ref={tetherRef}
          className="tg-dot-roam-tether"
          style={{ opacity: 0 }}
        />
        <polyline
          ref={trailRef}
          className="tg-dot-roam-trail"
          fill="none"
        />
        <circle
          ref={rippleRef}
          className="tg-dot-roam-ripple"
          r="8"
          fill="none"
          style={{ opacity: 0 }}
        />
        <g
          className="tg-dot-roam-water-ripples"
          clipPath={`url(#${cardClipId})`}
        >
          {Array.from({ length: WATER_RIPPLE_RING_COUNT }, (_, idx) => (
            <circle
              key={idx}
              ref={(el) => {
                waterRippleRefs.current[idx] = el;
              }}
              className="tg-dot-roam-water-ripple"
              data-ring={idx}
              r="6"
              fill="none"
              style={{ opacity: 0 }}
            />
          ))}
        </g>
        <g
          ref={orbGroupRef}
          className="tg-dot-roam-orb"
          data-testid="tg-roam-dot"
          data-phase="free"
          data-presence="awake"
        >
          <g ref={orbHaloWrapRef}>
            <circle r="13.5" className="tg-dot-roam-halo" />
          </g>
          <g ref={orbBodyWrapRef}>
            <circle r="7.5" className="tg-dot-roam-ring" />
            <path
              ref={chevronRef}
              d="M 10.5 0 L 6.2 -3.1 L 7.4 0 L 6.2 3.1 Z"
              className="tg-dot-roam-chevron"
              style={{ opacity: 0 }}
            />
            <circle r="4.6" className="tg-dot-roam-core" />
          </g>
        </g>
      </svg>
    </ViewportPortal>
  );
}
