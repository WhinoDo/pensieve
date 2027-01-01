import { useReactFlow, useViewportStore } from '@xyflow/react';
import { AnimatePresence, motion } from 'motion/react';
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from 'react';
import { isImeKeyEvent } from '../../ui/ime';
import { playUiSound } from '../../ui/sound';
import type { DistributedEdgeAnchors } from './edgeAnchors';
import {
  computeOffscreenEdgePortals,
  computePortalFocusViewport,
  computePortalPopoverPosition,
  resolvePortalSafeRect,
  type OffscreenEdgePortal,
  type PortalEdgeSide,
} from './edgePortal';
import { FormulaRenderer } from './FormulaRenderer';
import type { ThinkingFlowNode } from './ThinkingCardNode';
import type { ThinkingFlowEdge } from './ThinkingEdge';
import type { ViewportSafeInsets } from './ThinkingGraphPane';
import {
  getCardDisplayMeta,
  type LayoutMode,
  type NodeSize,
  type Point2D,
  type ThinkingGraphState,
  type ThinkingNode,
  type ViewportTransform,
} from './types';

const PEEK_HOLD_DELAY_MS = 220;
const PEEK_PAN_DURATION_MS = 260;
const PEEK_RETURN_DURATION_MS = 240;
const JUMP_PAN_DURATION_MS = 320;
const HOVER_CLOSE_DELAY_MS = 140;
const HOLD_CANCEL_MOVE_PX = 12;

export interface EdgePortalOverlayProps {
  graph: ThinkingGraphState;
  flowNodes: readonly ThinkingFlowNode[];
  targetPositions: Record<string, Point2D>;
  measuredSizes: Record<string, NodeSize>;
  edgeAnchorMap: ReadonlyMap<string, DistributedEdgeAnchors>;
  layoutMode: LayoutMode;
  activeNodeId: string | null;
  canvasWrapRef: RefObject<HTMLDivElement | null>;
  safeViewportInsets?: ViewportSafeInsets;
  disabled?: boolean;
  viewportMoving?: boolean;
  reducedMotion: boolean;
  windowActive: boolean;
  onJumpToNode: (node: ThinkingNode) => void;
  onPeekNodeChange?: (nodeId: string | null) => void;
  hideEmojiIcons?: boolean;
}

interface ActivePeekState {
  portal: OffscreenEdgePortal;
  targetNode: ThinkingNode;
}

interface PendingHoldSession {
  portal: OffscreenEdgePortal;
  targetNode: ThinkingNode;
  startX: number;
  startY: number;
  startedPeek: boolean;
  savedViewport: ViewportTransform | null;
  timerId: number | null;
  cleanupListeners: () => void;
}

function getSlideOffset(side: PortalEdgeSide): { x: number; y: number } {
  switch (side) {
    case 'top':
      return { x: 0, y: -8 };
    case 'bottom':
      return { x: 0, y: 8 };
    case 'left':
      return { x: -10, y: 0 };
    case 'right':
      return { x: 10, y: 0 };
  }
}

function truncateText(raw: string, maxChars: number): string {
  const chars = Array.from(raw.trim());
  if (chars.length <= maxChars) return chars.join('');
  return `${chars.slice(0, maxChars).join('')}…`;
}

function EdgePortalOverlayActive({
  graph,
  flowNodes,
  targetPositions,
  measuredSizes,
  edgeAnchorMap,
  layoutMode,
  activeNodeId,
  canvasWrapRef,
  safeViewportInsets,
  disabled = false,
  viewportMoving = false,
  reducedMotion,
  windowActive,
  onJumpToNode,
  onPeekNodeChange,
  hideEmojiIcons = true,
}: EdgePortalOverlayProps) {
  const transform = useViewportStore((state) => state.transform);
  const { getViewport, setViewport } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();

  const [containerSize, setContainerSize] = useState<NodeSize>(() => ({
    width: canvasWrapRef.current?.clientWidth || 0,
    height: canvasWrapRef.current?.clientHeight || 0,
  }));
  const [hoveredPortalId, setHoveredPortalId] = useState<string | null>(null);
  const [peekState, setPeekState] = useState<ActivePeekState | null>(null);

  const hoverCloseTimerRef = useRef<number | null>(null);
  const holdSessionRef = useRef<PendingHoldSession | null>(null);
  const suppressNextClickRef = useRef(false);
  const suppressResetTimerRef = useRef<number | null>(null);

  const onPeekNodeChangeRef = useRef(onPeekNodeChange);
  onPeekNodeChangeRef.current = onPeekNodeChange;
  const reducedMotionRef = useRef(reducedMotion);
  reducedMotionRef.current = reducedMotion;
  const targetPositionsRef = useRef(targetPositions);
  targetPositionsRef.current = targetPositions;
  const measuredSizesRef = useRef(measuredSizes);
  measuredSizesRef.current = measuredSizes;
  const safeInsetsRef = useRef(safeViewportInsets);
  safeInsetsRef.current = safeViewportInsets;

  const measureContainer = useCallback((): NodeSize => {
    const el = canvasWrapRef.current;
    return {
      width: el?.clientWidth || containerSize.width || 960,
      height: el?.clientHeight || containerSize.height || 640,
    };
  }, [canvasWrapRef, containerSize.width, containerSize.height]);

  useLayoutEffect(() => {
    const el = canvasWrapRef.current;
    if (!el) return;
    const syncSize = () => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      setContainerSize((prev) =>
        Math.abs(prev.width - w) < 1 && Math.abs(prev.height - h) < 1
          ? prev
          : { width: w, height: h },
      );
    };
    syncSize();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(syncSize);
    observer.observe(el);
    return () => observer.disconnect();
  }, [canvasWrapRef]);

  const livePositions = useMemo<Record<string, Point2D>>(() => {
    const map: Record<string, Point2D> = { ...targetPositions };
    for (const fn of flowNodes) {
      map[fn.id] = fn.position;
    }
    return map;
  }, [flowNodes, targetPositions]);

  const viewport = useMemo<ViewportTransform>(
    () => ({ x: transform[0], y: transform[1], zoom: transform[2] }),
    [transform],
  );

  const safeRect = useMemo(
    () => resolvePortalSafeRect(containerSize, safeViewportInsets),
    [containerSize, safeViewportInsets],
  );

  const computedPortals = useMemo<OffscreenEdgePortal[]>(() => {
    if (disabled || !activeNodeId || !safeRect) return [];
    return computeOffscreenEdgePortals({
      graph,
      activeNodeId,
      positions: livePositions,
      targetPositions,
      measuredSizes,
      edgeAnchorMap,
      layoutMode,
      viewport,
      containerSize,
      safeInsets: safeViewportInsets,
      pinnedPortalId: peekState?.portal.id ?? null,
    });
  }, [
    disabled,
    activeNodeId,
    safeRect,
    graph,
    livePositions,
    targetPositions,
    measuredSizes,
    edgeAnchorMap,
    layoutMode,
    viewport,
    containerSize,
    safeViewportInsets,
    peekState?.portal.id,
  ]);

  // 偷看期间冻结当前按住的那枚传送门，防止镜头飞向父卡时按钮从光标下位移或消失
  const displayPortals = useMemo<OffscreenEdgePortal[]>(() => {
    if (peekState) {
      return [peekState.portal];
    }
    return computedPortals;
  }, [peekState, computedPortals]);

  const cancelHoverClose = useCallback(() => {
    if (hoverCloseTimerRef.current !== null) {
      window.clearTimeout(hoverCloseTimerRef.current);
      hoverCloseTimerRef.current = null;
    }
  }, []);

  const scheduleHoverClose = useCallback(() => {
    cancelHoverClose();
    hoverCloseTimerRef.current = window.setTimeout(() => {
      hoverCloseTimerRef.current = null;
      setHoveredPortalId(null);
    }, HOVER_CLOSE_DELAY_MS);
  }, [cancelHoverClose]);

  const endHoldSession = useCallback(
    (restoreCamera: boolean) => {
      const session = holdSessionRef.current;
      if (!session) return;
      holdSessionRef.current = null;
      if (session.timerId !== null) {
        window.clearTimeout(session.timerId);
        session.timerId = null;
      }
      session.cleanupListeners();

      if (session.startedPeek) {
        suppressNextClickRef.current = true;
        if (suppressResetTimerRef.current !== null) {
          window.clearTimeout(suppressResetTimerRef.current);
        }
        suppressResetTimerRef.current = window.setTimeout(() => {
          suppressNextClickRef.current = false;
          suppressResetTimerRef.current = null;
        }, 90);

        setPeekState(null);
        onPeekNodeChangeRef.current?.(null);

        if (restoreCamera && session.savedViewport) {
          void setViewport(session.savedViewport, {
            duration: reducedMotionRef.current ? 0 : PEEK_RETURN_DURATION_MS,
          });
        }
      }
    },
    [setViewport],
  );

  // 画布主动平移/缩放或面板禁用、切换焦点卡时关闭悬停浮窗（若正在偷看且禁用则安全还原）
  useEffect(() => {
    if (viewportMoving && !peekState) {
      cancelHoverClose();
      setHoveredPortalId(null);
    }
  }, [viewportMoving, peekState, cancelHoverClose]);

  useEffect(() => {
    if (disabled) {
      cancelHoverClose();
      setHoveredPortalId(null);
      endHoldSession(true);
    }
  }, [disabled, cancelHoverClose, endHoldSession]);

  useEffect(() => {
    if (!hoveredPortalId) return;
    if (!displayPortals.some((p) => p.id === hoveredPortalId)) {
      setHoveredPortalId(null);
    }
  }, [displayPortals, hoveredPortalId]);

  useEffect(() => {
    return () => {
      cancelHoverClose();
      if (suppressResetTimerRef.current !== null) {
        window.clearTimeout(suppressResetTimerRef.current);
      }
      endHoldSession(false);
    };
  }, [cancelHoverClose, endHoldSession]);

  const handleJumpToNode = useCallback(
    (targetNode: ThinkingNode) => {
      cancelHoverClose();
      setHoveredPortalId(null);
      endHoldSession(false);
      playUiSound('pill');
      onJumpToNode(targetNode);

      const vp = computePortalFocusViewport(
        targetNode.id,
        targetPositionsRef.current,
        measuredSizesRef.current,
        getViewport(),
        measureContainer(),
        safeInsetsRef.current,
      );
      if (vp) {
        void setViewport(vp, {
          duration: reducedMotionRef.current ? 0 : JUMP_PAN_DURATION_MS,
        });
      }
    },
    [cancelHoverClose, endHoldSession, onJumpToNode, getViewport, measureContainer, setViewport],
  );

  const startHoldPeekSession = useCallback(
    (
      portal: OffscreenEdgePortal,
      targetNode: ThinkingNode,
      event: ReactPointerEvent<HTMLButtonElement>,
      delayMs = PEEK_HOLD_DELAY_MS,
    ) => {
      if (event.button !== 0) return;
      event.stopPropagation();
      endHoldSession(false);

      const startX = event.clientX;
      const startY = event.clientY;

      const onWindowPointerMove = (moveEvent: PointerEvent) => {
        const cur = holdSessionRef.current;
        if (!cur || cur.startedPeek) return;
        if (Math.hypot(moveEvent.clientX - cur.startX, moveEvent.clientY - cur.startY) > HOLD_CANCEL_MOVE_PX) {
          endHoldSession(false);
        }
      };

      const onWindowRelease = () => {
        endHoldSession(true);
      };

      const onWindowKeyDown = (keyEvent: KeyboardEvent) => {
        if (isImeKeyEvent(keyEvent)) return;
        if (keyEvent.key === 'Escape') {
          const cur = holdSessionRef.current;
          if (cur?.startedPeek) {
            keyEvent.preventDefault();
            keyEvent.stopPropagation();
            endHoldSession(true);
          }
        }
      };

      window.addEventListener('pointermove', onWindowPointerMove, { passive: true });
      window.addEventListener('pointerup', onWindowRelease, true);
      window.addEventListener('pointercancel', onWindowRelease, true);
      window.addEventListener('blur', onWindowRelease);
      window.addEventListener('keydown', onWindowKeyDown, true);

      const cleanupListeners = () => {
        window.removeEventListener('pointermove', onWindowPointerMove);
        window.removeEventListener('pointerup', onWindowRelease, true);
        window.removeEventListener('pointercancel', onWindowRelease, true);
        window.removeEventListener('blur', onWindowRelease);
        window.removeEventListener('keydown', onWindowKeyDown, true);
      };

      const session: PendingHoldSession = {
        portal,
        targetNode,
        startX,
        startY,
        startedPeek: false,
        savedViewport: null,
        timerId: null,
        cleanupListeners,
      };

      const triggerPeek = () => {
        const cur = holdSessionRef.current;
        if (!cur || cur !== session) return;
        cur.timerId = null;
        const currentVp = getViewport();
        const peekVp = computePortalFocusViewport(
          targetNode.id,
          targetPositionsRef.current,
          measuredSizesRef.current,
          currentVp,
          measureContainer(),
          safeInsetsRef.current,
        );
        if (!peekVp) return;

        cur.savedViewport = currentVp;
        cur.startedPeek = true;
        cancelHoverClose();
        setHoveredPortalId(null);
        setPeekState({ portal, targetNode });
        onPeekNodeChangeRef.current?.(targetNode.id);
        playUiSound('pill');
        void setViewport(peekVp, {
          duration: reducedMotionRef.current ? 0 : PEEK_PAN_DURATION_MS,
        });
      };

      holdSessionRef.current = session;
      if (delayMs <= 0) {
        triggerPeek();
      } else {
        session.timerId = window.setTimeout(triggerPeek, delayMs);
      }
    },
    [endHoldSession, getViewport, measureContainer, cancelHoverClose, setViewport],
  );

  const handlePortalClick = useCallback(
    (portal: OffscreenEdgePortal, event: ReactMouseEvent<HTMLButtonElement>) => {
      event.stopPropagation();
      if (suppressNextClickRef.current) {
        suppressNextClickRef.current = false;
        return;
      }
      handleJumpToNode(portal.sourceNode);
    },
    [handleJumpToNode],
  );

  const stopCanvasEvent = useCallback((event: ReactMouseEvent | ReactPointerEvent) => {
    event.stopPropagation();
  }, []);

  const hoveredPortal = useMemo(
    () =>
      !peekState && hoveredPortalId
        ? displayPortals.find((p) => p.id === hoveredPortalId) ?? null
        : null,
    [peekState, hoveredPortalId, displayPortals],
  );

  const popoverPlacement = useMemo(() => {
    if (!hoveredPortal || !safeRect) return null;
    const hasFormula = Boolean(hoveredPortal.sourceNode.latex?.trim());
    const hasNote = Boolean(hoveredPortal.sourceNode.note?.trim());
    const estimatedHeight =
      148 +
      (hoveredPortal.ancestors.length > 1 ? 38 : 0) +
      (hasFormula ? 46 : 0) +
      (hasNote ? 42 : 0);
    return computePortalPopoverPosition(hoveredPortal, safeRect, {
      width: 304,
      height: Math.min(310, estimatedHeight),
    });
  }, [hoveredPortal, safeRect]);

  if (!safeRect || (displayPortals.length === 0 && !peekState)) {
    return null;
  }

  return (
    <div
      className="tg-edge-portal-layer"
      data-testid="tg-edge-portal-layer"
      data-peeking={peekState ? 'true' : 'false'}
      aria-label="出屏父卡片与关联源导航"
    >
      <AnimatePresence initial={false}>
        {displayPortals.map((portal) => {
          const meta = getCardDisplayMeta(portal.sourceNode);
          const isPeekingThis = peekState?.portal.id === portal.id;
          const isHovered = hoveredPortal?.id === portal.id;
          const slide = getSlideOffset(portal.side);
          const rolePrefix = portal.isOutgoingRef
            ? '关联引用'
            : portal.isReferenceLink
              ? '引用源'
              : '父卡片';
          const depthText =
            !portal.isReferenceLink && portal.ancestorDepth >= 2
              ? `${portal.ancestorDepth}层`
              : null;

          return (
            <div
              key={portal.id}
              className={`tg-edge-portal-anchor tg-edge-portal-anchor--${portal.side}`}
              style={{
                left: `${portal.anchorX}px`,
                top: `${portal.anchorY}px`,
              }}
            >
              <motion.button
                type="button"
                className={`tg-edge-portal-pill nopan nodrag nowheel${portal.isReferenceLink ? ' is-ref' : ''}${isHovered ? ' is-hovered' : ''}${isPeekingThis ? ' is-peeking' : ''}`}
                data-testid="tg-edge-portal-pill"
                data-portal-source-id={portal.sourceNode.id}
                data-portal-side={portal.side}
                data-portal-ref={portal.isReferenceLink ? 'true' : 'false'}
                style={{ '--portal-accent': meta.accentVar } as CSSProperties}
                aria-label={`${rolePrefix}：${portal.sourceNode.label}${portal.relation ? `（${portal.relation}）` : ''}，单击跳转，按住临时偷看`}
                title={`${rolePrefix}：${portal.sourceNode.label} · 单击跳转，按住偷看`}
                initial={
                  reducedMotion || !windowActive
                    ? { opacity: 0 }
                    : { opacity: 0, x: slide.x, y: slide.y, scale: 0.94 }
                }
                animate={{
                  opacity: isPeekingThis ? 0.68 : 1,
                  x: 0,
                  y: 0,
                  scale: 1,
                }}
                exit={
                  reducedMotion || !windowActive
                    ? { opacity: 0 }
                    : { opacity: 0, x: slide.x * 0.7, y: slide.y * 0.7, scale: 0.95 }
                }
                transition={
                  reducedMotion
                    ? { duration: 0.08 }
                    : { type: 'spring', stiffness: 420, damping: 32 }
                }
                onMouseEnter={() => {
                  if (peekState) return;
                  cancelHoverClose();
                  setHoveredPortalId(portal.id);
                }}
                onMouseMove={() => {
                  if (peekState || hoveredPortalId === portal.id) return;
                  cancelHoverClose();
                  setHoveredPortalId(portal.id);
                }}
                onMouseLeave={scheduleHoverClose}
                onFocus={() => {
                  if (peekState) return;
                  cancelHoverClose();
                  setHoveredPortalId(portal.id);
                }}
                onBlur={scheduleHoverClose}
                onPointerDown={(e) => startHoldPeekSession(portal, portal.sourceNode, e)}
                onMouseDown={stopCanvasEvent}
                onDoubleClick={stopCanvasEvent}
                onClick={(e) => handlePortalClick(portal, e)}
              >
                <span
                  className="tg-edge-portal-arrow"
                  style={{ transform: `rotate(${portal.arrowAngleDeg}deg)` }}
                  aria-hidden="true"
                >
                  <svg viewBox="0 0 12 12" width="11" height="11" fill="none">
                    <path
                      d="M2.5 6h7M6.5 3l3 3-3 3"
                      stroke="currentColor"
                      strokeWidth="1.6"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </span>

                {portal.isReferenceLink && !hideEmojiIcons ? (
                  <span className="tg-edge-portal-ref-icon" aria-hidden="true">📎</span>
                ) : (
                  <span className="tg-edge-portal-kind-dot" aria-hidden="true" />
                )}

                <span className="tg-edge-portal-label">
                  {truncateText(portal.sourceNode.label, 18)}
                </span>

                {portal.relation ? (
                  <span className="tg-edge-portal-relation">
                    · {truncateText(portal.relation, 10)}
                  </span>
                ) : null}

                {depthText ? (
                  <span
                    className="tg-edge-portal-depth"
                    title={`上方共有 ${portal.ancestorDepth} 层祖先脉络，悬停查看`}
                  >
                    {depthText}
                  </span>
                ) : null}
              </motion.button>
            </div>
          );
        })}
      </AnimatePresence>

      {/* 悬停预览弹层：完整祖先路径面包屑（逐层可跳）+ 父卡完整摘要（含公式与备注） */}
      <AnimatePresence>
        {hoveredPortal && popoverPlacement ? (
          <motion.div
            key={`preview_${hoveredPortal.id}`}
            className="tg-edge-portal-popover nopan nodrag nowheel"
            data-testid="tg-edge-portal-popover"
            role="region"
            aria-label="父卡片摘要与祖先路径预览"
            style={{
              left: `${popoverPlacement.left}px`,
              top: `${popoverPlacement.top}px`,
              width: `${popoverPlacement.width}px`,
              '--portal-accent': getCardDisplayMeta(hoveredPortal.sourceNode).accentVar,
            } as CSSProperties}
            initial={reducedMotion || !windowActive ? { opacity: 0 } : { opacity: 0, y: 4, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={reducedMotion || !windowActive ? { opacity: 0 } : { opacity: 0, y: 3, scale: 0.98 }}
            transition={reducedMotion ? { duration: 0.08 } : { duration: 0.14, ease: [0.22, 1, 0.36, 1] }}
            onMouseEnter={cancelHoverClose}
            onMouseLeave={scheduleHoverClose}
            onPointerDown={stopCanvasEvent}
            onMouseDown={stopCanvasEvent}
            onClick={stopCanvasEvent}
            onDoubleClick={stopCanvasEvent}
          >
            {hoveredPortal.ancestors.length > 0 ? (
              <div className="tg-edge-portal-ancestors" aria-label="完整祖先路径">
                <div className="tg-edge-portal-ancestors-head">
                  <span>{hoveredPortal.isReferenceLink ? '引用来源路径' : '上游思考脉络'}</span>
                  <span className="tg-edge-portal-ancestors-count">
                    {hoveredPortal.ancestors.length} 层
                  </span>
                </div>
                <div className="tg-edge-portal-crumb-list">
                  {hoveredPortal.ancestors.map((anc, idx) => {
                    const ancMeta = getCardDisplayMeta(anc);
                    const isDirectSource = idx === hoveredPortal.ancestors.length - 1;
                    return (
                      <span key={anc.id} className="tg-edge-portal-crumb-wrap">
                        {idx > 0 ? (
                          <span className="tg-edge-portal-crumb-sep" aria-hidden="true">›</span>
                        ) : null}
                        <button
                          type="button"
                          className={`tg-edge-portal-crumb${isDirectSource ? ' is-direct' : ''}`}
                          style={{ '--crumb-accent': ancMeta.accentVar } as CSSProperties}
                          title={`跳转到「${ancMeta.badge}」：${anc.label}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleJumpToNode(anc);
                          }}
                        >
                          <span className="tg-edge-portal-crumb-dot" aria-hidden="true" />
                          <span>{truncateText(anc.label, isDirectSource ? 16 : 12)}</span>
                        </button>
                      </span>
                    );
                  })}
                </div>
              </div>
            ) : null}

            <div className="tg-edge-portal-summary">
              <div className="tg-edge-portal-summary-head">
                <span className={`tg-card-kind tg-card-kind--${hoveredPortal.sourceNode.kind}`}>
                  {!hideEmojiIcons ? (
                    <span aria-hidden="true">{getCardDisplayMeta(hoveredPortal.sourceNode).icon}</span>
                  ) : null}
                  <span>{getCardDisplayMeta(hoveredPortal.sourceNode).badge}</span>
                </span>
                {hoveredPortal.relation ? (
                  <span className="tg-edge-portal-rel-badge">
                    {hoveredPortal.isReferenceLink && !hideEmojiIcons ? '📎' : '↳'} {hoveredPortal.relation}
                  </span>
                ) : null}
              </div>

              <p className="tg-edge-portal-summary-title">{hoveredPortal.sourceNode.label}</p>

              {hoveredPortal.sourceNode.latex?.trim() ? (
                <div className="tg-edge-portal-summary-formula">
                  <FormulaRenderer
                    latex={hoveredPortal.sourceNode.latex}
                    displayMode={false}
                    compact
                  />
                </div>
              ) : null}

              {hoveredPortal.sourceNode.note?.trim() ? (
                <p className="tg-edge-portal-summary-note">{hoveredPortal.sourceNode.note}</p>
              ) : null}
            </div>

            <div className="tg-edge-portal-popover-footer">
              <span className="tg-edge-portal-hint">单击跳转 · 按住胶囊偷看</span>
              <div className="tg-edge-portal-popover-actions">
                <button
                  type="button"
                  className="tg-edge-portal-mini-btn"
                  title="按住可临时偷看该卡片，松手返回当前卡片"
                  onPointerDown={(e) =>
                    startHoldPeekSession(hoveredPortal, hoveredPortal.sourceNode, e, 40)
                  }
                  onClick={(e) => {
                    e.stopPropagation();
                    if (suppressNextClickRef.current) {
                      suppressNextClickRef.current = false;
                    }
                  }}
                >
                  按住偷看
                </button>
                <button
                  type="button"
                  className="tg-edge-portal-mini-btn is-primary"
                  onClick={(e) => {
                    e.stopPropagation();
                    handleJumpToNode(hoveredPortal.sourceNode);
                  }}
                >
                  跳转 ↗
                </button>
              </div>
            </div>
          </motion.div>
        ) : null}
      </AnimatePresence>

      {/* 按住偷看态提示条（自动避开按住的传送门所在边，防止重叠） */}
      <AnimatePresence>
        {peekState ? (
          <motion.div
            key="tg-edge-portal-peek-banner"
            className="tg-edge-portal-peek-banner"
            data-testid="tg-edge-portal-peek-banner"
            role="status"
            aria-live="polite"
            style={{
              left: `${safeRect.centerX}px`,
              top: `${peekState.portal.side === 'top' ? Math.max(safeRect.top + 42, safeRect.bottom - 38) : safeRect.top + 6}px`,
              '--portal-accent': getCardDisplayMeta(peekState.targetNode).accentVar,
            } as CSSProperties}
            initial={reducedMotion || !windowActive ? { opacity: 0 } : { opacity: 0, y: -6, scale: 0.96 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={reducedMotion || !windowActive ? { opacity: 0 } : { opacity: 0, y: -4, scale: 0.97 }}
            transition={reducedMotion ? { duration: 0.08 } : { duration: 0.14 }}
          >
            <span className="tg-edge-portal-peek-dot" aria-hidden="true" />
            <span>
              偷看「{truncateText(peekState.targetNode.label, 18)}」· 松手返回原卡片
            </span>
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
}

function EdgePortalOverlayGate(props: EdgePortalOverlayProps) {
  // 无选中/聚焦节点或被禁用时不订阅 useViewportStore，消除平移/缩放期间每帧 60~120Hz 空转重渲染
  if (props.disabled || !props.activeNodeId) {
    return null;
  }
  return <EdgePortalOverlayActive {...props} />;
}

export const EdgePortalOverlay = memo(EdgePortalOverlayGate);
