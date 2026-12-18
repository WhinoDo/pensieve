import '@xyflow/react/dist/style.css';
import './thinking-graph.css';
import {
  Background,
  BackgroundVariant,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type EdgeTypes,
  type FitViewOptions,
  type NodeTypes,
  type OnMoveStart,
  type OnNodeDrag,
  type OnNodesChange,
} from '@xyflow/react';
import { AnimatePresence, motion, MotionConfig } from 'motion/react';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
  type RefObject,
} from 'react';
import {
  resolveWheelAddNodePresets,
  resolveWheelDivergePresets,
  type CandidateActionIntent,
} from './cardActions';
import {
  areNodesReadableInSafeViewport,
  CARD_HEIGHT,
  CARD_WIDTH,
  computeFocusViewport,
  computeTargetPositions,
  filterVisibleGraph,
} from './layout';
import {
  findWeighableIssueContext,
  isPersonalEligibleNode,
} from './routingSampling';
import {
  ManualNodePopover,
  NodeActionWheel,
  type ManualAddNodeInput,
  type ManualNodeDraft,
  type WheelActionDescriptor,
  type WheelActionId,
  type WheelOpenRequest,
  type WheelPreviewSelection,
  type WheelSubActionDescriptor,
  type WheelSubActionId,
  type WheelTriggerMode,
} from './NodeActionWheel';
import { ThinkingCardNode, type ThinkingFlowNode } from './ThinkingCardNode';
import { ThinkingEdge, type ThinkingFlowEdge } from './ThinkingEdge';
import {
  CARD_META,
  computeDeleteNodeImpact,
  countSolidDescendants,
  EFFORT_LABELS,
  ENTRY_MODE_LABELS,
  MOVE_LABELS,
  verifyCodePointEvidence,
  type CardKind,
  type DivergeMode,
  type GenerationFocusState,
  type LayoutMode,
  type NodeReferenceItem,
  type NodeSize,
  type PinnedPositionMap,
  type Point2D,
  type RagHintItem,
  type ReasoningEffort,
  type ThinkingCapabilities,
  type ThinkingGraphState,
  type ThinkingNode,
  type ThinkingTelemetry,
} from './types';
import { useSpringPositions } from './useSpringPositions';

const NODE_TYPES: NodeTypes = {
  thinkingCard: ThinkingCardNode,
};

const EDGE_TYPES: EdgeTypes = {
  thinkingEdge: ThinkingEdge,
};

const EFFORT_PILL_OPTIONS: { key: ReasoningEffort; short: string }[] = [
  { key: 'off', short: '极速' },
  { key: 'low', short: '均衡' },
  { key: 'high', short: '深度' },
];

const LAYOUT_PILL_OPTIONS: { key: LayoutMode; label: string; title: string }[] = [
  { key: 'vertical', label: '纵向', title: '自上而下纵向推演流' },
  { key: 'radial', label: '放射', title: '点状放射星图布局' },
];

const PAN_ON_DRAG_BUTTONS = [0, 1];

export interface CollapsingNodePhantom {
  id: string;
  label: string;
  kind: CardKind;
}

export interface ViewportSafeInsets {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

function toFlowPadding(
  insets: ViewportSafeInsets | undefined,
): NonNullable<FitViewOptions['padding']> {
  if (!insets) return 0.18;
  return {
    top: `${Math.max(16, Math.round(insets.top))}px`,
    right: `${Math.max(16, Math.round(insets.right))}px`,
    bottom: `${Math.max(16, Math.round(insets.bottom))}px`,
    left: `${Math.max(16, Math.round(insets.left))}px`,
  };
}

export interface ThinkingGraphPaneProps {
  graph: ThinkingGraphState;
  rawText: string;
  telemetry: ThinkingTelemetry;
  capabilities?: ThinkingCapabilities;
  pinnedPositions: PinnedPositionMap;
  onPinPosition: (nodeId: string, pos: Point2D) => void;
  onUnlockPin: (nodeId: string) => void;
  hoveredNodeId: string | null;
  onHoverNode: (nodeId: string | null) => void;
  cursorMatchedNodeId: string | null;
  onSelectNode: (node: ThinkingNode) => void;
  onAcceptGhost: (node: ThinkingNode, rect: DOMRect) => void;
  focusedNodeId?: string | null;
  generationFocus?: GenerationFocusState | null;
  diverging?: boolean;
  collapsedNodeIds?: ReadonlySet<string>;
  nodeReferences?: NodeReferenceItem[];
  onFocusDiverge?: (node: ThinkingNode) => void;
  onQuickDiverge?: (node: ThinkingNode, mode: DivergeMode) => void;
  onAttachReference?: (node: ThinkingNode | null) => void;
  onOpenReference?: (docId: string, highlight?: { start: number; end: number; quote: string }) => void;
  onToggleCollapse?: (nodeId: string) => void;
  onAddManualNode?: (input: ManualAddNodeInput) => Promise<unknown> | void;
  onAdoptCandidate?: (node: ThinkingNode, continueDiverge: boolean) => void;
  onCandidateAction?: (node: ThinkingNode, intent: CandidateActionIntent) => void;
  onPreferOption?: (node: ThinkingNode) => void;
  onWeighIssue?: (node: ThinkingNode) => void;
  onInsertNodeToBody?: (node: ThinkingNode) => void;
  onDismissCandidate?: (nodeId: string) => void;
  onDeleteNode?: (nodeId: string, options?: { cascade?: boolean; fromWheel?: boolean }) => void;
  weighedOptionNodeIds?: ReadonlySet<string>;
  onSynthesizeToDiary?: () => void;
  synthesizing?: boolean;
  previewDimmedNodeIds?: ReadonlySet<string>;
  previewTargetNodeIds?: ReadonlySet<string>;
  collapsingNodes?: CollapsingNodePhantom[];
  sidecarHints?: RagHintItem[];
  renderSidecarBadge?: (nodeId: string, hints: RagHintItem[]) => ReactNode;
  timelineSlot?: ReactNode;
  footerExtraSlot?: ReactNode;
  onSaveCheckpoint?: () => void;
  savingCheckpoint?: boolean;
  onOpenProfileDrawer?: () => void;
  profileEnabled?: boolean;
  contextKbCount?: number;
  onClose?: () => void;
  fullScreenStage?: boolean;
  safeViewportInsets?: ViewportSafeInsets;
  fitViewNonce?: number;
  windowActive?: boolean;
  reducedMotion?: boolean;
}

interface InnerCanvasProps {
  canvasWrapRef: RefObject<HTMLDivElement | null>;
  flowNodes: ThinkingFlowNode[];
  flowEdges: ThinkingFlowEdge[];
  targetPositions: Record<string, Point2D>;
  measuredSizes: Record<string, NodeSize>;
  onNodesChange: OnNodesChange<ThinkingFlowNode>;
  onNodeDragStart: OnNodeDrag<ThinkingFlowNode>;
  onNodeDrag: OnNodeDrag<ThinkingFlowNode>;
  onNodeDragStop: OnNodeDrag<ThinkingFlowNode>;
  fitViewNonce: number;
  nodeCount: number;
  pinnedCount: number;
  focusNodeRequest: { nodeId: string; nonce: number } | null;
  generationFocus: GenerationFocusState | null;
  autoFocusGeneration: boolean;
  manualRefocusNonce: number;
  isGenerating: boolean;
  focusedNodeId: string | null;
  layoutMode: LayoutMode;
  safeViewportInsets?: ViewportSafeInsets;
  reducedMotion: boolean;
}

function FlowViewport({
  canvasWrapRef,
  flowNodes,
  flowEdges,
  targetPositions,
  measuredSizes,
  onNodesChange,
  onNodeDragStart,
  onNodeDrag,
  onNodeDragStop,
  fitViewNonce,
  nodeCount,
  pinnedCount,
  focusNodeRequest,
  generationFocus,
  autoFocusGeneration,
  manualRefocusNonce,
  isGenerating,
  focusedNodeId,
  layoutMode,
  safeViewportInsets,
  reducedMotion,
}: InnerCanvasProps) {
  const { fitView, setViewport, getViewport } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();
  const prevCountRef = useRef(0);
  const prevModeRef = useRef<LayoutMode>(layoutMode);
  const prevNonceRef = useRef(fitViewNonce);
  const prevRefocusNonceRef = useRef(manualRefocusNonce);
  const pannedBatchIdRef = useRef(-1);
  const currentBatchIdRef = useRef(0);
  const safeInsetsRef = useRef<ViewportSafeInsets | undefined>(safeViewportInsets);
  const targetPositionsRef = useRef<Record<string, Point2D>>(targetPositions);
  const measuredSizesRef = useRef<Record<string, NodeSize>>(measuredSizes);
  const generationFocusRef = useRef<GenerationFocusState | null>(generationFocus);
  const autoFocusRef = useRef(autoFocusGeneration);
  const flowNodesRef = useRef<ThinkingFlowNode[]>(flowNodes);
  const focusedNodeIdRef = useRef<string | null>(focusedNodeId);
  const pinnedCountRef = useRef(pinnedCount);

  safeInsetsRef.current = safeViewportInsets;
  targetPositionsRef.current = targetPositions;
  measuredSizesRef.current = measuredSizes;
  generationFocusRef.current = generationFocus;
  autoFocusRef.current = autoFocusGeneration;
  flowNodesRef.current = flowNodes;
  focusedNodeIdRef.current = focusedNodeId;
  pinnedCountRef.current = pinnedCount;
  if (generationFocus) {
    currentBatchIdRef.current = generationFocus.batchId;
  }

  const handleMoveStart = useCallback<OnMoveStart>((event) => {
    if (event) {
      pannedBatchIdRef.current = currentBatchIdRef.current;
    }
  }, []);

  // 全图概览适配：仅在显式点击「适配」、切换纵向/放射布局、回滚检查点或静态挂载初始图谱时触发，
  // 生成节点增长期间交由下方局部聚焦逻辑接管，杜绝子节点深层发散时把镜头拉远到全图。
  useEffect(() => {
    const firstBloom = prevCountRef.current === 0 && nodeCount > 0;
    const modeChanged = prevModeRef.current !== layoutMode && nodeCount > 0;
    const explicitFit = prevNonceRef.current !== fitViewNonce && nodeCount > 0;
    prevCountRef.current = nodeCount;
    prevModeRef.current = layoutMode;
    prevNonceRef.current = fitViewNonce;

    if (explicitFit || modeChanged) {
      pannedBatchIdRef.current = -1;
    }

    const staticFirstBloom =
      firstBloom && (!generationFocusRef.current || !autoFocusRef.current);
    if (!staticFirstBloom && !modeChanged && !explicitFit) return;

    const delay = modeChanged ? 160 : 60;
    const duration = reducedMotion ? 0 : 380;
    const timer = window.setTimeout(() => {
      void fitView({
        padding: toFlowPadding(safeInsetsRef.current),
        maxZoom: 1.08,
        minZoom: 0.28,
        duration,
      });
    }, delay);
    return () => window.clearTimeout(timer);
  }, [nodeCount, layoutMode, fitViewNonce, fitView, reducedMotion]);

  const activeFocusMeasuredKey = useMemo(() => {
    if (!isGenerating || !generationFocus) return '';
    return generationFocus.focusNodeIds
      .map((id) => `${id}:${measuredSizes[id]?.height ?? 0}`)
      .join('|');
  }, [isGenerating, generationFocus, measuredSizes]);

  // 生成态局部跟随聚焦：始终聚焦在正在生成的节点（及直接父锚点）上，保持可读缩放，不被远端分支拉远
  useEffect(() => {
    const manualTriggered = prevRefocusNonceRef.current !== manualRefocusNonce;
    prevRefocusNonceRef.current = manualRefocusNonce;
    if (manualTriggered) {
      pannedBatchIdRef.current = -1;
    }

    const latestNodes = flowNodesRef.current;
    if (!autoFocusGeneration || latestNodes.length === 0) return;

    let focusIds: string[] = [];
    let anchorNodeId: string | null = null;
    let latestNodeId: string | null = null;
    let explicitNodeAction = false;
    let onlyIfOutsideOrZoomedOut = false;

    if (generationFocus && (!manualTriggered || generationFocus.focusNodeIds.length > 0)) {
      if (!manualTriggered && generationFocus.batchId === pannedBatchIdRef.current) {
        return;
      }
      focusIds = generationFocus.focusNodeIds;
      anchorNodeId = generationFocus.anchorNodeId;
      latestNodeId = generationFocus.latestNodeId;
      explicitNodeAction = generationFocus.explicitNodeAction;
      onlyIfOutsideOrZoomedOut = Boolean(generationFocus.onlyIfOutsideOrZoomedOut);
    } else if (manualTriggered) {
      const fallbackId =
        focusedNodeIdRef.current ??
        latestNodes[latestNodes.length - 1]?.id ??
        null;
      if (!fallbackId) return;
      focusIds = [fallbackId];
      anchorNodeId = fallbackId;
      latestNodeId = fallbackId;
      explicitNodeAction = true;
    } else {
      return;
    }

    if (focusIds.length === 0) return;

    const delay = reducedMotion ? 0 : 48;
    const timer = window.setTimeout(() => {
      const wrapEl = canvasWrapRef.current;
      const containerSize: NodeSize = {
        width: wrapEl?.clientWidth || 960,
        height: wrapEl?.clientHeight || 640,
      };
      const latestTargets = targetPositionsRef.current;
      const latestMeasured = measuredSizesRef.current;
      const insets = safeInsetsRef.current;

      if (!manualTriggered && pinnedCountRef.current > 0 && !explicitNodeAction) {
        return;
      }

      if (!manualTriggered && onlyIfOutsideOrZoomedOut) {
        if (
          areNodesReadableInSafeViewport(
            focusIds,
            latestTargets,
            latestMeasured,
            getViewport(),
            containerSize,
            insets,
          )
        ) {
          return;
        }
      }

      const vp = computeFocusViewport(
        focusIds,
        latestTargets,
        latestMeasured,
        containerSize,
        insets,
        {
          anchorNodeId,
          latestNodeId,
          minZoom: 0.28,
          maxZoom: 1.04,
          readableMinZoom: 0.68,
        },
      );
      if (!vp) return;
      void setViewport(vp, {
        duration: reducedMotion ? 0 : 280,
      });
    }, delay);

    return () => window.clearTimeout(timer);
  }, [
    generationFocus,
    autoFocusGeneration,
    manualRefocusNonce,
    activeFocusMeasuredKey,
    canvasWrapRef,
    getViewport,
    setViewport,
    reducedMotion,
  ]);

  useEffect(() => {
    if (!focusNodeRequest) return;
    void fitView({
      nodes: [{ id: focusNodeRequest.nodeId }],
      padding: safeInsetsRef.current ? toFlowPadding(safeInsetsRef.current) : 0.48,
      maxZoom: 1.15,
      duration: reducedMotion ? 0 : 320,
    });
  }, [focusNodeRequest, fitView, reducedMotion]);

  const initialFitOptions = useMemo(
    () => ({
      padding: toFlowPadding(safeViewportInsets),
      maxZoom: 1.05,
      minZoom: 0.28,
    }),
    [safeViewportInsets],
  );

  return (
    <ReactFlow<ThinkingFlowNode, ThinkingFlowEdge>
      nodes={flowNodes}
      edges={flowEdges}
      nodeTypes={NODE_TYPES}
      edgeTypes={EDGE_TYPES}
      onNodesChange={onNodesChange}
      onNodeDragStart={onNodeDragStart}
      onNodeDrag={onNodeDrag}
      onNodeDragStop={onNodeDragStop}
      onMoveStart={handleMoveStart}
      nodesDraggable
      nodesConnectable={false}
      elementsSelectable={false}
      panOnDrag={PAN_ON_DRAG_BUTTONS}
      panOnScroll
      zoomOnPinch
      zoomOnScroll
      minZoom={0.25}
      maxZoom={1.75}
      fitViewOptions={initialFitOptions}
      proOptions={{ hideAttribution: true }}
    >
      <Background
        variant={BackgroundVariant.Dots}
        gap={20}
        size={1}
        className="tg-canvas-dots"
      />
    </ReactFlow>
  );
}

export function ThinkingGraphPane({
  graph,
  rawText,
  telemetry,
  capabilities,
  pinnedPositions,
  onPinPosition,
  onUnlockPin,
  hoveredNodeId,
  onHoverNode,
  cursorMatchedNodeId,
  onSelectNode,
  onAcceptGhost,
  focusedNodeId = null,
  generationFocus = null,
  diverging = false,
  collapsedNodeIds,
  nodeReferences = [],
  onFocusDiverge,
  onQuickDiverge,
  onAttachReference,
  onOpenReference,
  onToggleCollapse,
  onAddManualNode,
  onAdoptCandidate,
  onCandidateAction,
  onPreferOption,
  onWeighIssue,
  onInsertNodeToBody,
  onDismissCandidate,
  onDeleteNode,
  weighedOptionNodeIds,
  onSynthesizeToDiary,
  synthesizing = false,
  previewDimmedNodeIds,
  previewTargetNodeIds,
  collapsingNodes = [],
  sidecarHints = [],
  renderSidecarBadge,
  timelineSlot,
  footerExtraSlot,
  onSaveCheckpoint,
  savingCheckpoint = false,
  onOpenProfileDrawer,
  profileEnabled = false,
  contextKbCount = 0,
  onClose,
  fullScreenStage = false,
  safeViewportInsets,
  fitViewNonce = 0,
  windowActive = true,
  reducedMotion: reducedMotionProp,
}: ThinkingGraphPaneProps) {
  const paneRef = useRef<HTMLElement>(null);
  const canvasWrapRef = useRef<HTMLDivElement>(null);
  const holdRingRef = useRef<SVGSVGElement>(null);
  const holdRingBarRef = useRef<SVGCircleElement>(null);
  const holdStateRef = useRef<{
    raf: number;
    node: ThinkingNode | null;
    startClientX: number;
    startClientY: number;
    startAt: number;
  }>({
    raf: 0,
    node: null,
    startClientX: 0,
    startClientY: 0,
    startAt: 0,
  });

  const [layoutMode, setLayoutMode] = useState<LayoutMode>('vertical');
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [measuredSizes, setMeasuredSizes] = useState<Record<string, NodeSize>>({});
  const [expandedNodeIds, setExpandedNodeIds] = useState<ReadonlySet<string>>(() => new Set());
  const [autoFocusGeneration, setAutoFocusGeneration] = useState(true);
  const [manualRefocusNonce, setManualRefocusNonce] = useState(0);
  const [localFitNonce, setLocalFitNonce] = useState(0);
  const [focusNodeRequest, setFocusNodeRequest] = useState<{ nodeId: string; nonce: number } | null>(null);
  const [wheelRequest, setWheelRequest] = useState<WheelOpenRequest | null>(null);
  const [wheelTargetId, setWheelTargetId] = useState<string | null>(null);
  const [wheelPreview, setWheelPreview] = useState<WheelPreviewSelection | null>(null);
  const [manualNodeDraft, setManualNodeDraft] = useState<ManualNodeDraft | null>(null);
  const [osReducedMotion, setOsReducedMotion] = useState(() =>
    typeof window !== 'undefined'
      ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
      : false,
  );

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const media = window.matchMedia('(prefers-reduced-motion: reduce)');
    const onChange = () => setOsReducedMotion(media.matches);
    media.addEventListener('change', onChange);
    return () => media.removeEventListener('change', onChange);
  }, []);

  const reducedMotion = reducedMotionProp ?? osReducedMotion;

  const handleToggleExpandNode = useCallback((nodeId: string) => {
    setExpandedNodeIds((prev) => {
      const next = new Set(prev);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  }, []);

  useEffect(() => {
    setExpandedNodeIds((prev) => {
      if (prev.size === 0) return prev;
      const alive = new Set(graph.nodes.map((n) => n.id));
      let changed = false;
      for (const id of prev) {
        if (!alive.has(id)) {
          changed = true;
          break;
        }
      }
      if (!changed) return prev;
      const next = new Set<string>();
      for (const id of prev) {
        if (alive.has(id)) next.add(id);
      }
      return next;
    });
  }, [graph.nodes]);

  const isGenerating = telemetry.phase === 'streaming' || diverging;
  const activeGeneratingNodeId = isGenerating
    ? (generationFocus?.latestNodeId ?? focusedNodeId ?? null)
    : null;

  const emptyCollapsed = useMemo<ReadonlySet<string>>(() => new Set(), []);
  const effectiveCollapsed = collapsedNodeIds ?? emptyCollapsed;

  const { graph: visibleGraph, hiddenDescendantCount } = useMemo(
    () => filterVisibleGraph(graph, effectiveCollapsed),
    [graph, effectiveCollapsed],
  );

  const childrenCountByNode = useMemo(() => {
    const counts = new Map<string, number>();
    for (const node of graph.nodes) {
      if (node.parent_id) {
        counts.set(node.parent_id, (counts.get(node.parent_id) ?? 0) + 1);
      }
    }
    return counts;
  }, [graph.nodes]);

  const refsByNode = useMemo(() => {
    const map = new Map<string, NodeReferenceItem[]>();
    for (const ref of nodeReferences) {
      const bucket = map.get(ref.node_id);
      if (bucket) bucket.push(ref);
      else map.set(ref.node_id, [ref]);
    }
    return map;
  }, [nodeReferences]);

  const targetPositions = useMemo(
    () => computeTargetPositions(visibleGraph, layoutMode, pinnedPositions, measuredSizes),
    [visibleGraph, layoutMode, pinnedPositions, measuredSizes],
  );

  const pinnedIdSet = useMemo<ReadonlySet<string>>(
    () => new Set(Object.keys(pinnedPositions)),
    [pinnedPositions],
  );

  const springPositions = useSpringPositions({
    nodes: visibleGraph.nodes,
    targets: targetPositions,
    measuredSizes,
    layoutMode,
    pinnedIds: pinnedIdSet,
    draggingId,
    reducedMotion,
    active: windowActive,
  });

  // 按目标节点挂载旁路历史参考（未指定 target_node_id 时挂在首张实线卡片上）
  const hintsByNode = useMemo(() => {
    const map = new Map<string, RagHintItem[]>();
    const firstNode = graph.nodes[0];
    if (!sidecarHints.length || !firstNode) return map;
    const fallbackId =
      graph.nodes.find((n) => n.kind !== 'ghost_question')?.id ??
      firstNode.id;
    const nodeIds = new Set(graph.nodes.map((n) => n.id));
    for (const hint of sidecarHints) {
      const targetId =
        hint.target_node_id && nodeIds.has(hint.target_node_id)
          ? hint.target_node_id
          : fallbackId;
      const bucket = map.get(targetId);
      if (bucket) bucket.push(hint);
      else map.set(targetId, [hint]);
    }
    return map;
  }, [sidecarHints, graph.nodes]);

  const cancelWheelHold = useCallback(() => {
    const hs = holdStateRef.current;
    if (hs.raf) {
      cancelAnimationFrame(hs.raf);
      hs.raf = 0;
    }
    hs.node = null;
    if (holdRingRef.current) {
      holdRingRef.current.style.opacity = '0';
    }
    if (holdRingBarRef.current) {
      holdRingBarRef.current.style.strokeDashoffset = '94.2';
    }
  }, []);

  const handleOpenActionWheel = useCallback(
    (node: ThinkingNode, clientPt: Point2D, mode: WheelTriggerMode) => {
      cancelWheelHold();
      setManualNodeDraft(null);
      setWheelPreview(null);
      setWheelTargetId(node.id);
      setWheelRequest((prev) => ({
        node,
        clientX: clientPt.x,
        clientY: clientPt.y,
        mode,
        nonce: (prev?.nonce ?? 0) + 1,
      }));
    },
    [cancelWheelHold],
  );

  const handleStartWheelHold = useCallback(
    (node: ThinkingNode, clientPt: Point2D) => {
      cancelWheelHold();
      const rect = paneRef.current?.getBoundingClientRect();
      if (!rect) return;
      const hs = holdStateRef.current;
      hs.node = node;
      hs.startClientX = clientPt.x;
      hs.startClientY = clientPt.y;
      hs.startAt = performance.now();

      if (holdRingRef.current) {
        holdRingRef.current.style.left = `${(clientPt.x - rect.left).toFixed(1)}px`;
        holdRingRef.current.style.top = `${(clientPt.y - rect.top).toFixed(1)}px`;
      }

      const tick = (now: number) => {
        if (!hs.node) return;
        const elapsed = now - hs.startAt;
        if (elapsed > 60 && holdRingRef.current && holdRingBarRef.current) {
          const ratio = Math.min(1, (elapsed - 60) / 200);
          holdRingRef.current.style.opacity = '1';
          holdRingBarRef.current.style.strokeDashoffset = (94.2 * (1 - ratio)).toFixed(1);
        }
        if (elapsed >= 260) {
          const targetNode = hs.node;
          const sx = hs.startClientX;
          const sy = hs.startClientY;
          cancelWheelHold();
          handleOpenActionWheel(targetNode, { x: sx, y: sy }, 'drag');
          return;
        }
        hs.raf = requestAnimationFrame(tick);
      };
      hs.raf = requestAnimationFrame(tick);
    },
    [cancelWheelHold, handleOpenActionWheel],
  );

  useEffect(() => {
    const onMove = (e: PointerEvent) => {
      const hs = holdStateRef.current;
      if (!hs.node) return;
      if (Math.hypot(e.clientX - hs.startClientX, e.clientY - hs.startClientY) > 6) {
        cancelWheelHold();
      }
    };
    const onUpOrCancel = () => {
      if (holdStateRef.current.node) {
        cancelWheelHold();
      }
    };
    window.addEventListener('pointermove', onMove, { passive: true });
    window.addEventListener('pointerup', onUpOrCancel, { passive: true });
    window.addEventListener('pointercancel', onUpOrCancel, { passive: true });
    return () => {
      cancelWheelHold();
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUpOrCancel);
      window.removeEventListener('pointercancel', onUpOrCancel);
    };
  }, [cancelWheelHold]);

  const { deletePreviewIds, deleteBranchPreviewIds, promotePreviewIds } = useMemo<{
    deletePreviewIds: ReadonlySet<string>;
    deleteBranchPreviewIds: ReadonlySet<string>;
    promotePreviewIds: ReadonlySet<string>;
  }>(() => {
    const empty = new Set<string>();
    if (!wheelPreview || wheelPreview.actionId !== 'delete_node') {
      return {
        deletePreviewIds: empty,
        deleteBranchPreviewIds: empty,
        promotePreviewIds: empty,
      };
    }
    const solidDescCount = countSolidDescendants(graph, wheelPreview.nodeId);
    if (solidDescCount === 0) {
      const impact = computeDeleteNodeImpact(graph, wheelPreview.nodeId, false);
      return {
        deletePreviewIds: impact.removedIds,
        deleteBranchPreviewIds: empty,
        promotePreviewIds: impact.promotedIds,
      };
    }
    if (wheelPreview.subActionId === 'delete_branch') {
      const impact = computeDeleteNodeImpact(graph, wheelPreview.nodeId, true);
      return {
        deletePreviewIds: impact.removedIds,
        deleteBranchPreviewIds: impact.removedIds,
        promotePreviewIds: empty,
      };
    }
    if (wheelPreview.subActionId === 'delete_only') {
      const impact = computeDeleteNodeImpact(graph, wheelPreview.nodeId, false);
      return {
        deletePreviewIds: impact.removedIds,
        deleteBranchPreviewIds: empty,
        promotePreviewIds: impact.promotedIds,
      };
    }
    return {
      deletePreviewIds: empty,
      deleteBranchPreviewIds: empty,
      promotePreviewIds: empty,
    };
  }, [graph, wheelPreview]);

  const flowNodes = useMemo<ThinkingFlowNode[]>(() => {
    return visibleGraph.nodes.map((node) => {
      // 用户已手动拖拽锁定的节点直取 pinnedPositions，零 1 帧滞后且增量重排绝对坐标纹丝不动
      const pos =
        pinnedPositions[node.id] ??
        springPositions[node.id] ??
        targetPositions[node.id] ??
        { x: 0, y: 0 };
      const verified = verifyCodePointEvidence(rawText, node.evidence) !== null;
      const measured = measuredSizes[node.id] ?? {
        width: CARD_WIDTH,
        height: CARD_HEIGHT,
      };
      return {
        id: node.id,
        type: 'thinkingCard',
        position: pos,
        initialWidth: CARD_WIDTH,
        initialHeight: CARD_HEIGHT,
        measured,
        draggable: true,
        data: {
          node,
          layoutMode,
          isPinned: Boolean(pinnedPositions[node.id]),
          isHovered: hoveredNodeId === node.id,
          isFocused: focusedNodeId === node.id,
          isExpanded: expandedNodeIds.has(node.id),
          isGeneratingTarget: activeGeneratingNodeId === node.id,
          isWheelTarget: wheelTargetId === node.id,
          isCursorLinked: cursorMatchedNodeId === node.id,
          isPreviewDimmed: Boolean(previewDimmedNodeIds?.has(node.id)),
          isPreviewTarget: Boolean(previewTargetNodeIds?.has(node.id)),
          isDeletePreview: deletePreviewIds.has(node.id),
          isDeleteBranchPreview: deleteBranchPreviewIds.has(node.id),
          isPromotePreview: promotePreviewIds.has(node.id),
          isWeighedSelected: Boolean(weighedOptionNodeIds?.has(node.id)),
          hasVerifiedEvidence: verified,
          hasChildren: (childrenCountByNode.get(node.id) ?? 0) > 0,
          isCollapsed: effectiveCollapsed.has(node.id),
          hiddenChildCount: hiddenDescendantCount[node.id] ?? 0,
          attachedRefs: refsByNode.get(node.id) ?? [],
          reducedMotion,
          active: windowActive,
          sidecarHints: hintsByNode.get(node.id) ?? [],
          onHoverNode,
          onSelectNode,
          onUnlockPin,
          onAcceptGhost,
          onFocusDiverge,
          onQuickDiverge,
          onAttachReference: onAttachReference ? (n) => onAttachReference(n) : undefined,
          onOpenReference,
          onToggleCollapse,
          onOpenActionWheel: handleOpenActionWheel,
          onStartWheelHold: handleStartWheelHold,
          onAdoptCandidate,
          onCandidateAction,
          onPreferOption,
          onInsertNodeToBody,
          canPreferOption: Boolean(onPreferOption),
          canInsertToBody: Boolean(onInsertNodeToBody),
          onDismissCandidate,
          onDeleteNode,
          onToggleExpand: handleToggleExpandNode,
          renderSidecarBadge,
        },
      };
    });
  }, [
    visibleGraph.nodes,
    layoutMode,
    springPositions,
    targetPositions,
    measuredSizes,
    rawText,
    pinnedPositions,
    hoveredNodeId,
    focusedNodeId,
    expandedNodeIds,
    activeGeneratingNodeId,
    wheelTargetId,
    cursorMatchedNodeId,
    previewDimmedNodeIds,
    previewTargetNodeIds,
    deletePreviewIds,
    deleteBranchPreviewIds,
    promotePreviewIds,
    weighedOptionNodeIds,
    childrenCountByNode,
    effectiveCollapsed,
    hiddenDescendantCount,
    refsByNode,
    reducedMotion,
    windowActive,
    hintsByNode,
    onHoverNode,
    onSelectNode,
    onUnlockPin,
    onAcceptGhost,
    onFocusDiverge,
    onQuickDiverge,
    onAttachReference,
    onOpenReference,
    onToggleCollapse,
    handleOpenActionWheel,
    handleStartWheelHold,
    onAdoptCandidate,
    onCandidateAction,
    onPreferOption,
    onInsertNodeToBody,
    onDismissCandidate,
    onDeleteNode,
    handleToggleExpandNode,
    renderSidecarBadge,
  ]);

  const flowEdges = useMemo<ThinkingFlowEdge[]>(() => {
    const nodeById = new Map(visibleGraph.nodes.map((n) => [n.id, n]));
    return visibleGraph.edges
      .filter((edge) => {
        const targetNode = nodeById.get(edge.to);
        if (!nodeById.has(edge.from) || !targetNode) return false;
        if (
          edge.edge_kind !== 'reference_link' &&
          targetNode.parent_id !== null &&
          edge.from !== targetNode.parent_id
        ) {
          return false;
        }
        return true;
      })
      .map((edge) => {
        const targetNode = nodeById.get(edge.to);
        const targetKind = targetNode?.kind ?? 'issue';
        return {
          id: edge.id,
          source: edge.from,
          target: edge.to,
          type: 'thinkingEdge',
          data: {
            relation: edge.relation,
            isGhost: targetKind === 'ghost_question',
            isCandidate: targetNode?.stage === 'candidate',
            edgeKind: edge.edge_kind,
            targetKind,
            layoutMode,
            isHighlighted:
              hoveredNodeId === edge.from ||
              hoveredNodeId === edge.to ||
              focusedNodeId === edge.from ||
              focusedNodeId === edge.to ||
              cursorMatchedNodeId === edge.to,
            isStreamingTarget: Boolean(
              activeGeneratingNodeId &&
                (activeGeneratingNodeId === edge.from || activeGeneratingNodeId === edge.to),
            ),
            isPreviewDimmed: Boolean(
              previewDimmedNodeIds?.has(edge.from) ||
                previewDimmedNodeIds?.has(edge.to),
            ),
            bornAt: edge.bornAt,
            reducedMotion,
            active: windowActive,
          },
        };
      });
  }, [
    visibleGraph.edges,
    visibleGraph.nodes,
    layoutMode,
    hoveredNodeId,
    focusedNodeId,
    expandedNodeIds,
    activeGeneratingNodeId,
    wheelTargetId,
    cursorMatchedNodeId,
    previewDimmedNodeIds,
    reducedMotion,
    windowActive,
  ]);

  const handleNodesChange = useCallback<OnNodesChange<ThinkingFlowNode>>(
    (changes) => {
      const dimChanges = changes.getByType('dimensions');
      if (dimChanges.length > 0) {
        setMeasuredSizes((prev) => {
          let changed = false;
          const merged = { ...prev };
          for (const change of dimChanges) {
            if (
              change.dimensions &&
              change.dimensions.width > 0 &&
              change.dimensions.height > 0
            ) {
              const width = Math.round(change.dimensions.width);
              const height = Math.round(change.dimensions.height);
              const current = prev[change.id];
              if (!current || Math.abs(current.width - width) > 2 || Math.abs(current.height - height) > 2) {
                merged[change.id] = { width, height };
                changed = true;
              }
            }
          }
          return changed ? merged : prev;
        });
      }
      for (const change of changes.getByType('position')) {
        if (change.position && change.dragging) {
          onPinPosition(change.id, change.position);
        }
      }
    },
    [onPinPosition],
  );

  const handleNodeDragStart = useCallback<OnNodeDrag<ThinkingFlowNode>>(
    (_event, node) => {
      cancelWheelHold();
      setDraggingId(node.id);
    },
    [cancelWheelHold],
  );

  const handleNodeDrag = useCallback<OnNodeDrag<ThinkingFlowNode>>(
    (_event, node) => {
      onPinPosition(node.id, { x: node.position.x, y: node.position.y });
    },
    [onPinPosition],
  );

  const handleNodeDragStop = useCallback<OnNodeDrag<ThinkingFlowNode>>(
    (_event, node) => {
      onPinPosition(node.id, { x: node.position.x, y: node.position.y });
      setDraggingId(null);
    },
    [onPinPosition],
  );

  const handleFocusFirstHintNode = useCallback(() => {
    const firstNodeId = Array.from(hintsByNode.keys())[0];
    if (!firstNodeId) return;
    onHoverNode(firstNodeId);
    setFocusNodeRequest((prev) => ({
      nodeId: firstNodeId,
      nonce: (prev?.nonce ?? 0) + 1,
    }));
  }, [hintsByNode, onHoverNode]);

  const activeWheelNode = useMemo(() => {
    const reqNode = wheelRequest?.node ?? null;
    const targetId = wheelTargetId ?? reqNode?.id ?? null;
    if (!targetId) return reqNode;
    return graph.nodes.find((n) => n.id === targetId) ?? reqNode;
  }, [graph.nodes, wheelTargetId, wheelRequest]);

  const wheelActions = useMemo<WheelActionDescriptor[]>(() => {
    const target = activeWheelNode;
    const hasKids = target ? (childrenCountByNode.get(target.id) ?? 0) > 0 : false;
    const isCollapsed = target ? effectiveCollapsed.has(target.id) : false;
    const isPinned = target ? Boolean(pinnedPositions[target.id]) : false;
    const attached = target ? (refsByNode.get(target.id) ?? []) : [];
    const isRefEvidence =
      target?.evidence?.source_type === 'inbox_doc' && Boolean(target.evidence.source_id);
    const primaryDocId =
      (isRefEvidence ? target?.evidence?.source_id : undefined) ??
      target?.ref_doc_ids?.[0] ??
      attached[0]?.doc_id;

    const solidDescCount = target ? countSolidDescendants(graph, target.id) : 0;

    const canOpenRef = Boolean(primaryDocId && onOpenReference);
    const canToggleKids = Boolean(hasKids && onToggleCollapse);
    const pinSub: WheelSubActionDescriptor = isPinned
      ? {
          id: 'inspect_pin',
          label: '解锁排版',
          shortHint: '解锁',
          icon: '🔓',
          colorVar: '--tg-action',
        }
      : {
          id: 'inspect_pin',
          label: '锁定位置',
          shortHint: '锁定',
          icon: '📌',
          colorVar: '--tg-action',
        };
    const collapseSub: WheelSubActionDescriptor | null = canToggleKids
      ? isCollapsed
        ? {
            id: 'inspect_collapse',
            label: '展开子树',
            shortHint: '展开',
            icon: '▸',
            colorVar: '--tg-action',
          }
        : {
            id: 'inspect_collapse',
            label: '折叠子树',
            shortHint: '折叠',
            icon: '▾',
            colorVar: '--tg-action',
          }
      : null;
    const openRefSub: WheelSubActionDescriptor | null = canOpenRef
      ? {
          id: 'inspect_open_ref',
          label: '查看原文',
          shortHint: '原文',
          icon: '📖',
          colorVar: '--tg-source',
        }
      : null;
    const insertBodySub: WheelSubActionDescriptor | null =
      target?.kind === 'action' && onInsertNodeToBody
        ? {
            id: 'inspect_insert_body',
            label: '写入正文',
            shortHint: '入正文',
            icon: '📝',
            colorVar: '--tg-action',
          }
        : null;
    const isTargetOptionPreferred = Boolean(target && weighedOptionNodeIds?.has(target.id));
    const preferOptionSub: WheelSubActionDescriptor | null =
      target?.kind === 'option' && onPreferOption && isPersonalEligibleNode(target)
        ? {
            id: 'inspect_prefer_option',
            label: isTargetOptionPreferred ? '取消倾向' : '设为倾向',
            shortHint: isTargetOptionPreferred ? '取消倾向' : '设倾向',
            icon: '★',
            colorVar: '--tg-option',
          }
        : null;
    const weighIssueSub: WheelSubActionDescriptor | null =
      target?.kind === 'issue' && onWeighIssue && findWeighableIssueContext(graph, target) !== null
        ? {
            id: 'inspect_weigh_issue',
            label: '拍板权衡',
            shortHint: '拍板',
            icon: '⚖️',
            colorVar: '--tg-pro',
          }
        : null;

    const inspectSubCandidates: WheelSubActionDescriptor[] = [];
    if (insertBodySub) inspectSubCandidates.push(insertBodySub);
    if (preferOptionSub) inspectSubCandidates.push(preferOptionSub);
    if (weighIssueSub) inspectSubCandidates.push(weighIssueSub);
    if (openRefSub) inspectSubCandidates.push(openRefSub);
    if (collapseSub) inspectSubCandidates.push(collapseSub);
    inspectSubCandidates.push(pinSub);
    const inspectChildren = inspectSubCandidates.length >= 2 ? inspectSubCandidates.slice(0, 3) : undefined;

    let inspectSlice: WheelActionDescriptor;
    if (insertBodySub) {
      inspectSlice = {
        id: 'inspect',
        label: insertBodySub.label,
        shortHint: insertBodySub.shortHint,
        icon: insertBodySub.icon,
        angleDeg: -162,
        colorVar: insertBodySub.colorVar,
        innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
        children: inspectChildren,
      };
    } else if (preferOptionSub) {
      inspectSlice = {
        id: 'inspect',
        label: preferOptionSub.label,
        shortHint: preferOptionSub.shortHint,
        icon: preferOptionSub.icon,
        angleDeg: -162,
        colorVar: preferOptionSub.colorVar,
        innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
        children: inspectChildren,
      };
    } else if (weighIssueSub) {
      inspectSlice = {
        id: 'inspect',
        label: weighIssueSub.label,
        shortHint: weighIssueSub.shortHint,
        icon: weighIssueSub.icon,
        angleDeg: -162,
        colorVar: weighIssueSub.colorVar,
        innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
        children: inspectChildren,
      };
    } else if (
      target &&
      (target.kind === 'source' || (!hasKids && Boolean(primaryDocId))) &&
      canOpenRef
    ) {
      inspectSlice = {
        id: 'inspect',
        label: '查看原文',
        shortHint: '原文',
        icon: '📖',
        angleDeg: -162,
        colorVar: '--tg-action',
        innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
        children: inspectChildren,
      };
    } else if (canToggleKids) {
      inspectSlice = isCollapsed
        ? {
            id: 'inspect',
            label: '展开子树',
            shortHint: '展开',
            icon: '▸',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          }
        : {
            id: 'inspect',
            label: '折叠子树',
            shortHint: '折叠',
            icon: '▾',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          };
    } else {
      inspectSlice = isPinned
        ? {
            id: 'inspect',
            label: '解锁排版',
            shortHint: '解锁',
            icon: '🔓',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          }
        : {
            id: 'inspect',
            label: '锁定位置',
            shortHint: '锁定',
            icon: '📌',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          };
    }

    const divergeChildren: WheelSubActionDescriptor[] | undefined =
      onQuickDiverge || onFocusDiverge
        ? resolveWheelDivergePresets(target?.kind).map((preset) => ({
            id: preset.id,
            label: preset.label,
            shortHint: preset.shortHint,
            icon: preset.icon,
            colorVar: preset.colorVar,
            disabled: !onQuickDiverge && !onFocusDiverge,
          }))
        : undefined;

    const referenceChildren: WheelSubActionDescriptor[] | undefined =
      onAttachReference && canOpenRef
        ? [
            {
              id: 'ref_attach',
              label: '新增挂载',
              shortHint: '挂载',
              icon: '📎',
              colorVar: '--tg-source',
            },
            {
              id: 'ref_open',
              label: '阅读文献',
              shortHint: '阅读',
              icon: '📖',
              colorVar: '--tg-action',
            },
          ]
        : undefined;

    const addChildren: WheelSubActionDescriptor[] | undefined = onAddManualNode
      ? resolveWheelAddNodePresets(target?.kind).presets.map((preset) => ({
          id: preset.id,
          label: preset.label,
          shortHint: preset.shortHint,
          icon: preset.icon,
          colorVar: preset.colorVar,
        }))
      : undefined;

    const deleteChildren: WheelSubActionDescriptor[] | undefined =
      onDeleteNode && solidDescCount > 0
        ? [
            {
              id: 'delete_only',
              label: '仅删此卡',
              caption: '子卡上移',
              shortHint: '仅删此卡',
              icon: '↑',
              colorVar: '--tg-con',
            },
            {
              id: 'delete_branch',
              label: '删整分支',
              caption: `含 ${solidDescCount} 子`,
              shortHint: `删含${solidDescCount}子`,
              icon: '✕',
              colorVar: '--tg-danger',
            },
          ]
        : undefined;

    return [
      {
        id: 'diverge',
        label: 'AI 发散',
        shortHint: '发散',
        icon: '✦',
        angleDeg: -90,
        colorVar: '--tg-issue',
        disabled: !onFocusDiverge && !onQuickDiverge,
        innerBehavior: divergeChildren ? 'default_or_sub' : 'direct',
        children: divergeChildren,
      },
      {
        id: 'reference',
        label: '挂载文献',
        shortHint: '文献',
        icon: '📎',
        angleDeg: -18,
        colorVar: '--tg-source',
        disabled: !onAttachReference,
        innerBehavior: referenceChildren ? 'default_or_sub' : 'direct',
        children: referenceChildren,
      },
      {
        id: 'add_node',
        label: '添加节点',
        shortHint: '新增',
        icon: '✎',
        angleDeg: 54,
        colorVar: '--tg-option',
        disabled: !onAddManualNode,
        innerBehavior: addChildren ? 'default_or_sub' : 'direct',
        children: addChildren,
      },
      {
        id: 'delete_node',
        label: solidDescCount > 0 ? '删除…' : '删除节点',
        shortHint: solidDescCount > 0 ? '选删法' : '删除',
        icon: '🗑',
        angleDeg: 126,
        colorVar: '--tg-danger',
        disabled: !onDeleteNode,
        innerBehavior: solidDescCount > 0 ? 'require_sub' : 'direct',
        children: deleteChildren,
      },
      inspectSlice,
    ];
  }, [
    graph,
    activeWheelNode,
    childrenCountByNode,
    effectiveCollapsed,
    pinnedPositions,
    refsByNode,
    weighedOptionNodeIds,
    onFocusDiverge,
    onQuickDiverge,
    onAttachReference,
    onAddManualNode,
    onPreferOption,
    onWeighIssue,
    onInsertNodeToBody,
    onDeleteNode,
    onOpenReference,
    onToggleCollapse,
  ]);

  const handleTriggerWheelAction = useCallback(
    (
      actionId: WheelActionId,
      rawNode: ThinkingNode,
      anchor: Point2D,
      subActionId?: WheelSubActionId,
    ) => {
      const latestNode = graph.nodes.find((n) => n.id === rawNode.id) ?? rawNode;

      const openNodePrimaryRef = () => {
        const attached = refsByNode.get(latestNode.id) ?? [];
        const isRefEvidence =
          latestNode.evidence?.source_type === 'inbox_doc' && Boolean(latestNode.evidence.source_id);
        const primaryDocId =
          (isRefEvidence ? latestNode.evidence?.source_id : undefined) ??
          latestNode.ref_doc_ids?.[0] ??
          attached[0]?.doc_id;
        if (!primaryDocId || !onOpenReference) return false;
        const hl =
          isRefEvidence && latestNode.evidence
            ? {
                start: latestNode.evidence.start,
                end: latestNode.evidence.end,
                quote: latestNode.evidence.quote,
              }
            : undefined;
        onOpenReference(primaryDocId, hl);
        return true;
      };

      const toggleNodePin = () => {
        if (pinnedPositions[latestNode.id]) {
          onUnlockPin(latestNode.id);
        } else {
          const curPos =
            springPositions[latestNode.id] ?? targetPositions[latestNode.id] ?? { x: 0, y: 0 };
          onPinPosition(latestNode.id, curPos);
        }
      };

      if (actionId === 'diverge') {
        if (subActionId) {
          const matchedPreset = resolveWheelDivergePresets(latestNode.kind).find(
            (p) => p.id === subActionId,
          );
          const fallbackMode: DivergeMode | undefined =
            subActionId === 'diverge_drill'
              ? 'drill_down'
              : subActionId === 'diverge_challenge'
                ? 'challenge'
                : subActionId === 'diverge_action'
                  ? 'actionize'
                  : subActionId === 'diverge_explore'
                    ? 'broad_explore'
                    : undefined;
          const resolvedMode = matchedPreset?.mode ?? fallbackMode;
          if (resolvedMode) {
            if (onQuickDiverge) onQuickDiverge(latestNode, resolvedMode);
            else onFocusDiverge?.(latestNode);
            return;
          }
        }
        onFocusDiverge?.(latestNode);
        return;
      }

      if (actionId === 'reference') {
        if (subActionId === 'ref_open' && openNodePrimaryRef()) {
          return;
        }
        onAttachReference?.(latestNode);
        return;
      }

      if (actionId === 'add_node') {
        const addConfig = resolveWheelAddNodePresets(latestNode.kind);
        const presetKind: CardKind =
          addConfig.presets.find((p) => p.id === subActionId)?.kind ?? addConfig.defaultKind;
        setManualNodeDraft({
          parentNode: latestNode,
          anchorX: anchor.x,
          anchorY: anchor.y,
          initialKind: presetKind,
        });
        return;
      }

      if (actionId === 'delete_node') {
        if (subActionId === 'delete_branch') {
          onDeleteNode?.(latestNode.id, { cascade: true, fromWheel: true });
        } else {
          onDeleteNode?.(latestNode.id, { cascade: false, fromWheel: true });
        }
        return;
      }

      if (actionId === 'inspect') {
        if (subActionId === 'inspect_insert_body' && onInsertNodeToBody) {
          onInsertNodeToBody(latestNode);
          return;
        }
        if (subActionId === 'inspect_prefer_option' && onPreferOption) {
          onPreferOption(latestNode);
          return;
        }
        if (subActionId === 'inspect_weigh_issue' && onWeighIssue) {
          onWeighIssue(latestNode);
          return;
        }
        if (subActionId === 'inspect_open_ref' && openNodePrimaryRef()) {
          return;
        }
        if (subActionId === 'inspect_collapse' && onToggleCollapse) {
          onToggleCollapse(latestNode.id);
          return;
        }
        if (subActionId === 'inspect_pin') {
          toggleNodePin();
          return;
        }

        if (latestNode.kind === 'action' && onInsertNodeToBody) {
          onInsertNodeToBody(latestNode);
          return;
        }
        if (
          latestNode.kind === 'option' &&
          onPreferOption &&
          isPersonalEligibleNode(latestNode)
        ) {
          onPreferOption(latestNode);
          return;
        }
        if (
          latestNode.kind === 'issue' &&
          onWeighIssue &&
          findWeighableIssueContext(graph, latestNode) !== null
        ) {
          onWeighIssue(latestNode);
          return;
        }

        const hasKids = (childrenCountByNode.get(latestNode.id) ?? 0) > 0;
        const attached = refsByNode.get(latestNode.id) ?? [];
        const isRefEvidence =
          latestNode.evidence?.source_type === 'inbox_doc' && Boolean(latestNode.evidence.source_id);
        const primaryDocId =
          (isRefEvidence ? latestNode.evidence?.source_id : undefined) ??
          latestNode.ref_doc_ids?.[0] ??
          attached[0]?.doc_id;

        if (
          (latestNode.kind === 'source' || (!hasKids && Boolean(primaryDocId))) &&
          openNodePrimaryRef()
        ) {
          return;
        }
        if (hasKids && onToggleCollapse) {
          onToggleCollapse(latestNode.id);
          return;
        }
        toggleNodePin();
      }
    },
    [
      graph,
      childrenCountByNode,
      refsByNode,
      pinnedPositions,
      springPositions,
      targetPositions,
      onFocusDiverge,
      onQuickDiverge,
      onAttachReference,
      onPreferOption,
      onWeighIssue,
      onInsertNodeToBody,
      onDeleteNode,
      onOpenReference,
      onToggleCollapse,
      onUnlockPin,
      onPinPosition,
    ],
  );

  const handleWheelStateChange = useCallback((open: boolean, targetId: string | null) => {
    setWheelTargetId(open ? targetId : null);
    if (!open) setWheelPreview(null);
  }, []);

  const activeEffortKey: ReasoningEffort =
    telemetry.effort === 'xhigh' ? 'high' : telemetry.effort;
  const pinnedCount = Object.keys(pinnedPositions).length;
  const solidCount = graph.nodes.filter((n) => n.kind !== 'ghost_question').length;
  const ghostCount = graph.nodes.length - solidCount;
  const isFlowActive = telemetry.phase === 'gating' || telemetry.phase === 'streaming';

  const sceneLabel = ENTRY_MODE_LABELS[telemetry.entryMode];
  const statusText =
    telemetry.phase === 'pending'
      ? '感知停笔…'
      : telemetry.phase === 'gating'
        ? '判别中'
        : telemetry.phase === 'streaming'
          ? `生长 · ${sceneLabel}`
          : telemetry.phase === 'error'
            ? '离线待命'
            : graph.nodes.length > 0
              ? `${sceneLabel} · ${MOVE_LABELS[telemetry.thinkingMove]}`
              : MOVE_LABELS[telemetry.thinkingMove];

  const paneStyle = useMemo<CSSProperties | undefined>(() => {
    if (!fullScreenStage || !safeViewportInsets) return undefined;
    return {
      '--tg-safe-top': `${Math.max(16, Math.round(safeViewportInsets.top))}px`,
      '--tg-safe-right': `${Math.max(16, Math.round(safeViewportInsets.right))}px`,
      '--tg-safe-bottom': `${Math.max(16, Math.round(safeViewportInsets.bottom))}px`,
      '--tg-safe-left': `${Math.max(16, Math.round(safeViewportInsets.left))}px`,
    } as CSSProperties;
  }, [fullScreenStage, safeViewportInsets]);

  const gateMode = capabilities?.gate_mode ?? 'sglang_decisions';
  const runtimeMode = capabilities?.runtime_mode ?? 'local_sglang';
  const isHeuristicGate = gateMode === 'heuristic_only';
  const isCloudApiMode = runtimeMode === 'cloud_api';

  return (
    <MotionConfig reducedMotion={reducedMotion ? 'always' : 'user'}>
      <section
        ref={paneRef}
        className={`tg-pane${fullScreenStage ? ' tg-pane--fullscreen' : ''}`}
        aria-label="实时思考图谱"
        style={paneStyle}
        data-fullscreen={fullScreenStage ? 'true' : 'false'}
        data-phase={telemetry.phase}
        data-layout-mode={layoutMode}
        data-active={windowActive ? 'true' : 'false'}
        data-reduced-motion={reducedMotion ? 'true' : 'false'}
      >
        <div className="tg-top-chrome">
        <header className="tg-header">
          <div className="tg-header-row">
            <div className="tg-title-group">
              <span
                className={`tg-status-dot tg-status-dot--${telemetry.phase}`}
                aria-hidden="true"
              />
              <h2 className="tg-title">思考图谱</h2>
              <span className="tg-move-tag" role="status" aria-live="polite">
                {statusText}
              </span>
            </div>

            <div className="tg-header-actions">
              <div className="tg-layout-switch" role="group" aria-label="图谱生长方向">
                {LAYOUT_PILL_OPTIONS.map((opt) => {
                  const active = layoutMode === opt.key;
                  return (
                    <button
                      key={opt.key}
                      type="button"
                      className={active ? 'active' : ''}
                      aria-pressed={active}
                      title={opt.title}
                      onClick={() => setLayoutMode(opt.key)}
                    >
                      {active ? (
                        <motion.span
                          layoutId="tg-layout-pill"
                          className="tg-layout-pill"
                          transition={
                            reducedMotion
                              ? { duration: 0.12 }
                              : { type: 'spring', stiffness: 420, damping: 34 }
                          }
                        />
                      ) : null}
                      <span className="tg-layout-text">{opt.label}</span>
                    </button>
                  );
                })}
              </div>

              {onOpenProfileDrawer ? (
                <button
                  type="button"
                  className={`tg-icon-btn tg-profile-btn${profileEnabled || contextKbCount > 0 ? ' is-configured' : ''}`}
                  title="配置个人画像、私人术语与知识库背景"
                  aria-label="打开个人画像与知识库配置"
                  onClick={onOpenProfileDrawer}
                >
                  <span>画像·知识库</span>
                  {contextKbCount > 0 ? (
                    <span className="tg-profile-count">{contextKbCount}</span>
                  ) : null}
                </button>
              ) : null}

              {onSaveCheckpoint ? (
                <button
                  type="button"
                  className="tg-icon-btn"
                  disabled={savingCheckpoint || graph.nodes.length === 0}
                  title="保存思考检查点（⌘/Ctrl+Shift+S）"
                  aria-label="保存思考检查点"
                  onClick={onSaveCheckpoint}
                >
                  打点
                </button>
              ) : null}

              {onSynthesizeToDiary ? (
                <button
                  type="button"
                  className="tg-icon-btn"
                  disabled={synthesizing || solidCount === 0}
                  title="按拓扑将已确认的个人思考节点汇编到正文草稿（不混入纯外部文献摘录）"
                  aria-label="汇编已确认节点为正文"
                  onClick={onSynthesizeToDiary}
                >
                  {synthesizing ? '汇编中…' : '汇编正文'}
                </button>
              ) : null}

              <button
                type="button"
                className={`tg-icon-btn${autoFocusGeneration ? ' is-active' : ''}`}
                aria-pressed={autoFocusGeneration}
                title={
                  autoFocusGeneration
                    ? '已开启生成跟随：自动聚焦到正在生成或发散的节点（点击可暂停跟随）'
                    : '生成跟随已暂停：点击重新聚焦并跟随正在生成的节点'
                }
                aria-label="聚焦正在生成的节点"
                onClick={() => {
                  setAutoFocusGeneration((prev) => {
                    const next = !prev;
                    if (next) setManualRefocusNonce((n) => n + 1);
                    return next;
                  });
                }}
              >
                聚焦生成
              </button>

              <button
                type="button"
                className="tg-icon-btn"
                title="适配全部卡片视野"
                aria-label="适配全部卡片视野"
                onClick={() => setLocalFitNonce((v) => v + 1)}
              >
                适配
              </button>

              {onClose && !fullScreenStage ? (
                <button
                  type="button"
                  className="tg-icon-btn"
                  title="收起思考图谱（⌘/Ctrl+\）"
                  aria-label="收起思考图谱"
                  onClick={onClose}
                >
                  ×
                </button>
              ) : null}
            </div>
          </div>

          <div className="tg-telemetry-row">
            <div
              className="tg-effort-track"
              aria-label={`当前思考档位：${EFFORT_LABELS[telemetry.effort]}`}
            >
              {EFFORT_PILL_OPTIONS.map((opt) => {
                const selected = activeEffortKey === opt.key;
                return (
                  <span
                    key={opt.key}
                    className={`tg-effort-item${selected ? ' is-selected' : ''}`}
                  >
                    {selected ? (
                      <motion.span
                        layoutId="tg-effort-pill"
                        className="tg-effort-pill"
                        transition={
                          reducedMotion
                            ? { duration: 0.12 }
                            : { type: 'spring', stiffness: 420, damping: 34 }
                        }
                      />
                    ) : null}
                    <span className="tg-effort-text">
                      {opt.key === 'high' && telemetry.effort === 'xhigh'
                        ? '极限'
                        : opt.short}
                    </span>
                  </span>
                );
              })}
              {!reducedMotion && windowActive && telemetry.gatePulseKey > 0 ? (
                <motion.span
                  key={telemetry.gatePulseKey}
                  className="tg-aurora-sweep"
                  initial={{ x: '-110%', opacity: 0.88 }}
                  animate={{ x: '230%', opacity: 0 }}
                  transition={{ duration: 0.65, ease: [0.22, 1, 0.36, 1] }}
                  aria-hidden="true"
                />
              ) : null}
            </div>

            <div
              className="tg-metrics"
              aria-label={isCloudApiMode ? '云端思考流实时遥测' : 'SGLang 实时遥测'}
            >
              {telemetry.profileActive ? (
                <span className="tg-profile-active-chip" title="本篇已固化个人认知画像前缀">
                  画像
                </span>
              ) : null}
              {telemetry.activeKb.length > 0 ? (
                <span
                  className="tg-kb-active-chip"
                  title={telemetry.activeKb
                    .map((k) => `${k.title}${k.heading && k.heading !== k.title ? ` · ${k.heading}` : ''}：${k.snippet}`)
                    .join('\n')}
                >
                  知识库 {telemetry.activeKb.length}
                </span>
              ) : null}
              {telemetry.cacheHit ? (
                <span
                  className="tg-cache-chip"
                  title={
                    isCloudApiMode
                      ? '命中上下文前缀缓存'
                      : '命中 SGLang RadixAttention 前缀树缓存'
                  }
                >
                  ⚡ 缓存
                </span>
              ) : null}
              {isHeuristicGate ? (
                <span
                  title={
                    isCloudApiMode
                      ? '纯云端 API 模式 · 已自动跳过本地 0.6B 门控并启用 1.2s 省流防抖'
                      : '启发式门控 · 未启用本地 0.6B 决策网关'
                  }
                >
                  <strong>{isCloudApiMode ? '云端 API' : '启发门控'}</strong>
                </span>
              ) : (
                <span>
                  0.6B{' '}
                  <strong>
                    {telemetry.gateMs !== null ? `${Math.round(telemetry.gateMs)}ms` : '—'}
                  </strong>
                </span>
              )}
              <span aria-hidden="true">·</span>
              <span>
                <strong>
                  {telemetry.tokPerSec !== null
                    ? `${Math.round(telemetry.tokPerSec)}`
                    : '—'}
                </strong>{' '}
                tok/s
              </span>
            </div>
          </div>

          {telemetry.errorMessage ? (
            <p className="tg-error-strip" role="alert">
              {telemetry.errorMessage}
            </p>
          ) : null}

          {isFlowActive && !reducedMotion && windowActive ? (
            <span className="tg-header-stream-bar" aria-hidden="true" />
          ) : null}
        </header>

        {timelineSlot}
        </div>

        <div ref={canvasWrapRef} className="tg-canvas-wrap">
          {graph.nodes.length === 0 ? (
            <div className="tg-empty-state">
              <div className="tg-empty-orb" aria-hidden="true" />
              <strong>
                {telemetry.phase === 'gating'
                  ? isHeuristicGate
                    ? '正在整理当前写作语境…'
                    : '正在通过 0.6B 门控判断思考动作…'
                  : telemetry.phase === 'streaming'
                    ? '正在推演首批思考卡片…'
                    : '边写边长出你的思考脉络'}
              </strong>
              <p>
                {telemetry.phase === 'gating' || telemetry.phase === 'streaming'
                  ? `当前场景：${sceneLabel} · ${EFFORT_LABELS[telemetry.effort]}，首批卡片就绪后将自动淡入画布。`
                  : '在悬浮写作舱里自由输入，停笔片刻即自动区分日常计划、方案权衡与复盘要点。画布支持自由缩放平移，卡片可随时拖拽微调。'}
              </p>
              <div className="tg-empty-legend" aria-hidden="true">
                <span>🎯 议题</span>
                <span>📚 文献源</span>
                <span>📌 事实</span>
                <span>✅ 计划</span>
                <span>🔀 方案</span>
                <span>⚖️ 利弊</span>
                <span>💭 盲点</span>
              </div>
              {onAttachReference ? (
                <button
                  type="button"
                  className="tg-empty-ref-cta"
                  onClick={() => onAttachReference(null)}
                >
                  📚 或直接添加一篇参考文献作为源节点起步
                </button>
              ) : null}
            </div>
          ) : (
            <ReactFlowProvider>
              <FlowViewport
                canvasWrapRef={canvasWrapRef}
                flowNodes={flowNodes}
                flowEdges={flowEdges}
                targetPositions={targetPositions}
                measuredSizes={measuredSizes}
                onNodesChange={handleNodesChange}
                onNodeDragStart={handleNodeDragStart}
                onNodeDrag={handleNodeDrag}
                onNodeDragStop={handleNodeDragStop}
                fitViewNonce={fitViewNonce + localFitNonce}
                nodeCount={visibleGraph.nodes.length}
                pinnedCount={pinnedCount}
                focusNodeRequest={focusNodeRequest}
                generationFocus={generationFocus}
                autoFocusGeneration={autoFocusGeneration}
                manualRefocusNonce={manualRefocusNonce}
                isGenerating={isGenerating}
                focusedNodeId={focusedNodeId}
                layoutMode={layoutMode}
                safeViewportInsets={safeViewportInsets}
                reducedMotion={reducedMotion}
              />
            </ReactFlowProvider>
          )}

          {/* 回滚收拢残影：将被归档子树轻盈抽向顶部归档胶囊（纯装饰合成层，零遮挡交互） */}
          <AnimatePresence>
            {!reducedMotion && windowActive && collapsingNodes.length > 0 ? (
              <div className="tg-collapse-ghost-layer" aria-hidden="true">
                {collapsingNodes.slice(0, 4).map((item, idx) => (
                  <motion.div
                    key={item.id}
                    className="tg-collapse-ghost-pill"
                    initial={{ opacity: 0.9, y: 76 + idx * 24, scale: 1 }}
                    animate={{ opacity: 0, y: -12, scale: 0.52 }}
                    exit={{ opacity: 0 }}
                    transition={{
                      type: 'spring',
                      stiffness: 340,
                      damping: 30,
                      delay: idx * 0.03,
                    }}
                  >
                    <span>{CARD_META[item.kind].icon}</span>
                    <span>{item.label.slice(0, 22)}</span>
                  </motion.div>
                ))}
              </div>
            ) : null}
          </AnimatePresence>
        </div>

        <footer className="tg-footer">
          <div className="tg-footer-stats">
            <span>{solidCount} 张推演卡</span>
            {ghostCount > 0 ? <span>· {ghostCount} 项待追问</span> : null}
            {pinnedCount > 0 ? (
              <span title="双击锁定图标可恢复自动排版">
                · 已锚定 {pinnedCount} 张
              </span>
            ) : null}
          </div>
          {footerExtraSlot ?? (
            <div className="tg-footer-refs">
              {sidecarHints.length > 0 ? (
                <button
                  type="button"
                  className="tg-ref-counter"
                  title="定位到挂载过往参考的卡片"
                  onClick={handleFocusFirstHintNode}
                >
                  📎 {sidecarHints.length} 条过往参考
                </button>
              ) : (
                <span className="tg-footer-hint">右键滑选轮盘 · 拖拽微调</span>
              )}
            </div>
          )}
        </footer>

        <svg
          ref={holdRingRef}
          className="tg-hold-ring"
          viewBox="0 0 40 40"
          aria-hidden="true"
        >
          <circle cx="20" cy="20" r="15" className="tg-hold-ring-track" />
          <circle
            ref={holdRingBarRef}
            cx="20"
            cy="20"
            r="15"
            className="tg-hold-ring-bar"
            strokeDasharray="94.2"
            strokeDashoffset="94.2"
            transform="rotate(-90 20 20)"
          />
        </svg>

        <NodeActionWheel
          containerRef={paneRef}
          request={wheelRequest}
          actions={wheelActions}
          reducedMotion={reducedMotion}
          onActiveStateChange={handleWheelStateChange}
          onPreviewChange={setWheelPreview}
          onTriggerAction={handleTriggerWheelAction}
        />

        <ManualNodePopover
          containerRef={paneRef}
          draft={manualNodeDraft}
          onClose={() => setManualNodeDraft(null)}
          onSubmit={(input) => onAddManualNode?.(input)}
        />
      </section>
    </MotionConfig>
  );
}
