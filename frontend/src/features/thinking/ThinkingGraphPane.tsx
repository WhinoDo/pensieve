import '@xyflow/react/dist/style.css';
import './thinking-graph.css';
import {
  Background,
  BackgroundVariant,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useUpdateNodeInternals,
  useViewportStore,
  type EdgeTypes,
  type FitViewOptions,
  type NodeTypes,
  type OnMoveEnd,
  type OnMoveStart,
  type OnNodeDrag,
  type OnNodesChange,
} from '@xyflow/react';
import { AnimatePresence, motion, MotionConfig } from 'motion/react';
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import { hasActiveEscapeLayer, useEscapeLayer } from '../../ui/escapeLayer';
import { isImeKeyEvent, isPrimaryModifierKey } from '../../ui/ime';
import { BrandMark, SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import {
  resolveWheelAddNodePresets,
  resolveWheelDivergePresets,
  type CandidateActionIntent,
} from './cardActions';
import {
  applyPinnedPositions,
  areNodesReadableInSafeViewport,
  AUTO_READABLE_MIN_ZOOM,
  CARD_HEIGHT,
  CARD_WIDTH,
  computeAutoForestLayout,
  computeBalancedAutoViewport,
  computeFocusViewport,
  computeFullscreenSafeInsets,
  computeOutgoingPortCollapseTarget,
  computeRadarExclusionRect,
  computeSafeFitAllViewport,
  DEFAULT_FULLSCREEN_SAFE_INSETS,
  filterVisibleGraph,
  RADAR_MIN_NODES,
  readStoredLayoutMode,
  shouldAutoSettleFitAfterGeneration,
  writeStoredLayoutMode,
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
import { DotRoamOverlay } from './DotRoamOverlay';
import { EdgePortalOverlay } from './EdgePortalOverlay';
import { CanvasCognitiveNavigator } from './CanvasCognitiveNavigator';
import { CanvasRadarMinimap } from './CanvasRadarMinimap';
import {
  collectCollapsedAncestorsToUnfold,
  computeCanvasMaskState,
  computeCollapsedIdsForMaxDepth,
  computeJudgmentBranchProjection,
  computeLineageSpotlight,
  computeSoloBranchCollapsedIds,
  computeSpineFocusProjection,
  filterAndSearchGraphNodes,
  isExternalReferenceNode,
  isJudgmentSpineKind,
  type CanvasFilterPreset,
} from './graphNavigation';
import { ZoomControlBar } from './ZoomControlBar';
import {
  computeDistributedEdgeAnchors,
  type DistributedEdgeAnchors,
} from './edgeAnchors';
import {
  CANVAS_MAX_ZOOM,
  CANVAS_MIN_ZOOM,
  createZoomControlBus,
  type ZoomControlBus,
} from './zoomControl';
import {
  collectFormulaChildPairs,
  evaluateLightweightFormulaEquivalences,
  type BranchNodeDiffInfo,
  type FormulaEquivalenceStatus,
} from './types';
import {
  ThinkingCardNode,
  type OutgoingPortSide,
  type ThinkingCardNodeData,
  type ThinkingFlowNode,
} from './ThinkingCardNode';
import { shouldClearHoveredNode } from './cardHover';
import {
  ThinkingEdge,
  type ThinkingEdgeData,
  type ThinkingFlowEdge,
} from './ThinkingEdge';
import {
  getCardDisplayMeta,
  stripEmojiText,
  computeDeleteNodeImpact,
  countSolidDescendants,
  EFFORT_LABELS,
  ENTRY_MODE_LABELS,
  TOPOLOGY_LABELS,
  resolveGhostPromptInBody,
  resolveGraphStatusText,
  resolveSemanticZoomLod,
  verifyCodePointEvidenceFromPoints,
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
  type SemanticZoomLod,
  type ThinkingCapabilities,
  type ThinkingGraphState,
  type ThinkingNode,
  type ThinkingTelemetry,
} from './types';
import {
  resolveSelectionAfterDelete,
  resolveSpatialNeighbor,
  type ArrowDirectionKey,
} from './treeNavigation';
import { useSpringPositions } from './useSpringPositions';

const NODE_TYPES: NodeTypes = {
  thinkingCard: ThinkingCardNode,
};

const EDGE_TYPES: EdgeTypes = {
  thinkingEdge: ThinkingEdge,
};

const EFFORT_SHORT_LABELS: Record<ReasoningEffort, string> = {
  off: '极速',
  low: '均衡',
  high: '深度',
  xhigh: '极限',
};

const ARROW_KEY_SET: ReadonlySet<string> = new Set([
  'ArrowUp',
  'ArrowDown',
  'ArrowLeft',
  'ArrowRight',
]);

function isArrowDirectionKey(key: string): key is ArrowDirectionKey {
  return ARROW_KEY_SET.has(key);
}

function outflowArrowForPort(port: OutgoingPortSide): ArrowDirectionKey {
  if (port === 'right') return 'ArrowRight';
  if (port === 'left') return 'ArrowLeft';
  if (port === 'top') return 'ArrowUp';
  return 'ArrowDown';
}

function inflowArrowForPort(port: OutgoingPortSide): ArrowDirectionKey {
  if (port === 'right') return 'ArrowLeft';
  if (port === 'left') return 'ArrowRight';
  if (port === 'top') return 'ArrowDown';
  return 'ArrowUp';
}

const LAYOUT_PILL_OPTIONS: { key: LayoutMode; label: string; title: string }[] = [
  { key: 'vertical', label: '纵向', title: '自上而下纵向推演流' },
  { key: 'horizontal', label: '横向', title: '自左向右横向推演流' },
  { key: 'radial', label: '放射', title: '点状放射星图布局' },
];

const TELEMETRY_VISIBLE_STORAGE_KEY = 'pensieve-tg-show-telemetry-v1';

function readStoredTelemetryVisible(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return window.localStorage.getItem(TELEMETRY_VISIBLE_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

function writeStoredTelemetryVisible(visible: boolean): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(TELEMETRY_VISIBLE_STORAGE_KEY, visible ? 'true' : 'false');
  } catch {
    // 忽略存储配额异常
  }
}

const PAN_ON_DRAG_BUTTONS = [0, 1];
const ZERO_POINT: Point2D = { x: 0, y: 0 };
const DEFAULT_MEASURED_SIZE: NodeSize = { width: CARD_WIDTH, height: CARD_HEIGHT };
const EMPTY_NODE_REFS: NodeReferenceItem[] = [];
const EMPTY_RAG_HINTS: RagHintItem[] = [];

function shallowEqualRecord(
  a: Record<string, unknown>,
  b: Record<string, unknown>,
): boolean {
  const keysA = Object.keys(a);
  if (keysA.length !== Object.keys(b).length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const k = keysA[i]!;
    if (!Object.is(a[k], b[k])) return false;
  }
  return true;
}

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
  layoutMode?: LayoutMode;
  onLayoutModeChange?: (mode: LayoutMode) => void;
  pinnedPositions: PinnedPositionMap;
  onPinPosition: (nodeId: string, pos: Point2D) => void;
  onUnlockPin: (nodeId: string) => void;
  onResetAllPins?: () => void;
  hoveredNodeId: string | null;
  onHoverNode: (nodeId: string | null) => void;
  selectedNodeId?: string | null;
  onClearSelection?: () => void;
  onExitFocusNode?: () => void;
  cursorMatchedNodeId: string | null;
  highlightedNodeIds?: ReadonlySet<string>;
  onSelectNode: (node: ThinkingNode) => void;
  onEditNode?: (node: ThinkingNode) => void;
  onAcceptGhost: (node: ThinkingNode, rect: DOMRect) => void;
  focusedNodeId?: string | null;
  generationFocus?: GenerationFocusState | null;
  diverging?: boolean;
  collapsedNodeIds?: ReadonlySet<string>;
  nodeReferences?: NodeReferenceItem[];
  onFocusDiverge?: (node: ThinkingNode) => void;
  onQuickDiverge?: (node: ThinkingNode, mode: DivergeMode) => void;
  onAttachReference?: (node: ThinkingNode | null) => void;
  onAskNode?: (node: ThinkingNode) => void;
  onStartTour?: () => void;
  tourActive?: boolean;
  tourFocusRequest?: {
    nodeIds: string[];
    primaryNodeId: string;
    isOverview: boolean;
    stepIndex: number;
    nonce: number;
  } | null;
  tourHighlightedNodeIds?: ReadonlySet<string>;
  onTourUserPan?: () => void;
  tourHudSlot?: ReactNode;
  onOpenReference?: (docId: string, highlight?: { start: number; end: number; quote: string }) => void;
  onNavigateBoardPortal?: (route: string) => void;
  onToggleCollapse?: (nodeId: string) => void;
  onSetCollapsedNodes?: (nextCollapsed: Set<string>) => void;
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
  headerExtraSlot?: ReactNode;
  previewDimmedNodeIds?: ReadonlySet<string>;
  previewTargetNodeIds?: ReadonlySet<string>;
  branchDiffByNodeId?: ReadonlyMap<string, BranchNodeDiffInfo>;
  branchDiffHudSlot?: ReactNode;
  collapsingNodes?: CollapsingNodePhantom[];
  sidecarHints?: RagHintItem[];
  renderSidecarBadge?: (nodeId: string, hints: RagHintItem[]) => ReactNode;
  renderPluginFooterSlot?: (node: ThinkingNode) => ReactNode;
  hideEmojiIcons?: boolean;
  timelineSlot?: ReactNode;
  hasTimeline?: boolean;
  footerExtraSlot?: ReactNode;
  onSaveCheckpoint?: () => void;
  savingCheckpoint?: boolean;
  onOpenProfileDrawer?: () => void;
  onLoadSampleBoard?: () => Promise<void> | void;
  loadingSampleBoard?: boolean;
  onOpenModelSettings?: () => void;
  profileEnabled?: boolean;
  contextKbCount?: number;
  onClose?: () => void;
  fullScreenStage?: boolean;
  safeViewportInsets?: ViewportSafeInsets;
  fitViewNonce?: number;
  hideTelemetryRow?: boolean;
  externalFocusRequest?: { nodeId: string; nonce: number } | null;
  onEvaluateFormulaEquivalences?: (
    graph: ThinkingGraphState,
  ) => Promise<Record<string, FormulaEquivalenceStatus>>;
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
  onPaneClick?: () => void;
  onViewportMoveStateChange?: (moving: boolean) => void;
  fitViewNonce: number;
  arrangeNonce: number;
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
  safeInsetsReady?: boolean;
  reducedMotion: boolean;
  windowActive: boolean;
  tourActive?: boolean;
  tourFocusRequest?: ThinkingGraphPaneProps['tourFocusRequest'];
  onTourUserPan?: () => void;
  dotRoamActive: boolean;
  dotRoamPaused: boolean;
  dotRoamGraph: ThinkingGraphState;
  edgeAnchorMap: ReadonlyMap<string, DistributedEdgeAnchors>;
  edgePortalDisabled: boolean;
  viewportMoving: boolean;
  selectedNodeId: string | null;
  onDotRoamArriveNode: (nodeId: string) => void;
  onPortalJumpToNode: (node: ThinkingNode) => void;
  onPeekNodeChange: (nodeId: string | null) => void;
  zoomBus: ZoomControlBus;
  onRequestFitView: () => void;
  onLodChange?: (lod: SemanticZoomLod) => void;
  radarNodes: readonly ThinkingNode[];
  radarHighlightedIds?: ReadonlySet<string>;
  hideEmojiIcons?: boolean;
}

const FlowZoomBridge = memo(function FlowZoomBridge({
  bus,
  nodeCount,
  onRequestFitView,
  onManualZoom,
  onTourUserPan,
  onLodChange,
  reducedMotion,
}: {
  bus: ZoomControlBus;
  nodeCount: number;
  onRequestFitView: () => void;
  onManualZoom?: () => void;
  onTourUserPan?: () => void;
  onLodChange?: (lod: SemanticZoomLod) => void;
  reducedMotion: boolean;
}) {
  const zoom = useViewportStore((state) => state.transform[2]);
  const { zoomTo } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();
  const lodRef = useRef<SemanticZoomLod>('detail');

  useEffect(() => {
    bus.setZoom(zoom);
    const nextLod = resolveSemanticZoomLod(zoom, lodRef.current, nodeCount);
    if (nextLod !== lodRef.current) {
      lodRef.current = nextLod;
      onLodChange?.(nextLod);
    }
  }, [bus, zoom, nodeCount, onLodChange]);

  useEffect(() => {
    bus.bindActions({
      zoomTo: (zoomLevel, options) => {
        onManualZoom?.();
        onTourUserPan?.();
        void zoomTo(zoomLevel, {
          duration: options?.immediate || reducedMotion ? 0 : 180,
        });
      },
      fitView: () => {
        onTourUserPan?.();
        onRequestFitView();
      },
    });
    return () => {
      bus.bindActions(null);
    };
  }, [bus, zoomTo, onRequestFitView, onManualZoom, onTourUserPan, reducedMotion]);

  return null;
});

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
  onPaneClick,
  onViewportMoveStateChange,
  fitViewNonce,
  arrangeNonce,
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
  safeInsetsReady = true,
  reducedMotion,
  windowActive,
  tourActive = false,
  tourFocusRequest,
  onTourUserPan,
  dotRoamActive,
  dotRoamPaused,
  dotRoamGraph,
  edgeAnchorMap,
  edgePortalDisabled,
  viewportMoving,
  selectedNodeId,
  onDotRoamArriveNode,
  onPortalJumpToNode,
  onPeekNodeChange,
  zoomBus,
  onRequestFitView,
  onLodChange,
  radarNodes,
  radarHighlightedIds,
  hideEmojiIcons = true,
}: InnerCanvasProps) {
  const { fitView, setViewport, getViewport } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();
  const updateNodeInternals = useUpdateNodeInternals();
  const prevCountRef = useRef(0);
  const prevModeRef = useRef<LayoutMode>(layoutMode);
  const prevNonceRef = useRef(fitViewNonce);
  const prevArrangeNonceRef = useRef(arrangeNonce);
  const prevRefocusNonceRef = useRef(manualRefocusNonce);
  const pannedBatchIdRef = useRef(-1);
  const currentBatchIdRef = useRef(0);
  const manualCameraInteractedRef = useRef(false);
  const firstBloomTimerRef = useRef<number | null>(null);
  const safeInsetsRef = useRef<ViewportSafeInsets | undefined>(safeViewportInsets);
  const targetPositionsRef = useRef<Record<string, Point2D>>(targetPositions);
  const measuredSizesRef = useRef<Record<string, NodeSize>>(measuredSizes);
  const generationFocusRef = useRef<GenerationFocusState | null>(generationFocus);
  const autoFocusRef = useRef(autoFocusGeneration);
  const flowNodesRef = useRef<ThinkingFlowNode[]>(flowNodes);
  const focusedNodeIdRef = useRef<string | null>(focusedNodeId);
  const pinnedCountRef = useRef(pinnedCount);
  const isGeneratingRef = useRef(isGenerating);
  const tourActiveRef = useRef(tourActive);
  const wasGeneratingRef = useRef(isGenerating);
  const pendingSettleBatchRef = useRef(-1);
  const lastSafeInsetsKeyRef = useRef<string | null>(null);
  const [radarCollapsed, setRadarCollapsed] = useState(false);
  const radarCollapsedRef = useRef(radarCollapsed);
  const radarNodesCountRef = useRef(radarNodes.length);
  const prevRadarVisibleRef = useRef(radarNodes.length >= RADAR_MIN_NODES && !radarCollapsed);
  const prevAutoRefitNodeCountRef = useRef(nodeCount);
  const dotRoamGraphRef = useRef(dotRoamGraph);
  const selectedNodeIdRef = useRef(selectedNodeId);

  safeInsetsRef.current = safeViewportInsets;
  targetPositionsRef.current = targetPositions;
  measuredSizesRef.current = measuredSizes;
  generationFocusRef.current = generationFocus;
  autoFocusRef.current = autoFocusGeneration;
  flowNodesRef.current = flowNodes;
  focusedNodeIdRef.current = focusedNodeId;
  pinnedCountRef.current = pinnedCount;
  isGeneratingRef.current = isGenerating;
  tourActiveRef.current = tourActive;
  radarCollapsedRef.current = radarCollapsed;
  radarNodesCountRef.current = radarNodes.length;
  dotRoamGraphRef.current = dotRoamGraph;
  selectedNodeIdRef.current = selectedNodeId;
  if (generationFocus) {
    currentBatchIdRef.current = generationFocus.batchId;
  }

  const resolveExclusionRects = useCallback((containerSize: NodeSize) => {
    const rect = computeRadarExclusionRect(
      containerSize,
      radarNodesCountRef.current,
      radarCollapsedRef.current,
    );
    return rect ? [rect] : undefined;
  }, []);

  const fitAllNodesToSafeViewport = useCallback(
    (duration: number) => {
      const wrapEl = canvasWrapRef.current;
      const containerSize: NodeSize = {
        width: wrapEl?.clientWidth || 960,
        height: wrapEl?.clientHeight || 640,
      };
      const allIds = flowNodesRef.current.map((n) => n.id);
      if (allIds.length === 0) return;
      const vp = computeSafeFitAllViewport(
        allIds,
        targetPositionsRef.current,
        measuredSizesRef.current,
        containerSize,
        safeInsetsRef.current,
        { exclusionRects: resolveExclusionRects(containerSize) },
      );
      if (vp) {
        void setViewport(vp, { duration });
        return;
      }
      void fitView({
        padding: toFlowPadding(safeInsetsRef.current),
        maxZoom: 1.06,
        minZoom: 0.12,
        duration,
      });
    },
    [canvasWrapRef, fitView, setViewport, resolveExclusionRects],
  );

  const autoFitBalancedViewport = useCallback(
    (duration: number, preferredFocusIds?: readonly string[]) => {
      const wrapEl = canvasWrapRef.current;
      const containerSize: NodeSize = {
        width: wrapEl?.clientWidth || 960,
        height: wrapEl?.clientHeight || 640,
      };
      const allIds = flowNodesRef.current.map((n) => n.id);
      if (allIds.length === 0) return;
      const gf = generationFocusRef.current;
      const focusAnchorIds = [
        ...(preferredFocusIds ?? []),
        ...(selectedNodeIdRef.current ? [selectedNodeIdRef.current] : []),
        ...(focusedNodeIdRef.current ? [focusedNodeIdRef.current] : []),
        ...(gf?.anchorNodeId ? [gf.anchorNodeId] : []),
        ...(gf?.latestNodeId ? [gf.latestNodeId] : []),
      ];
      const vp = computeBalancedAutoViewport({
        graph: dotRoamGraphRef.current,
        allNodeIds: allIds,
        targetPositions: targetPositionsRef.current,
        measuredSizes: measuredSizesRef.current,
        containerSize,
        safeInsets: safeInsetsRef.current,
        focusAnchorIds,
        exclusionRects: resolveExclusionRects(containerSize),
        minReadableZoom: AUTO_READABLE_MIN_ZOOM,
        maxZoom: 1.06,
      });
      if (vp) {
        const cur = getViewport();
        if (
          Math.abs(vp.x - cur.x) < 1 &&
          Math.abs(vp.y - cur.y) < 1 &&
          Math.abs(vp.zoom - cur.zoom) < 0.005
        ) {
          return;
        }
        void setViewport(vp, { duration });
      }
    },
    [canvasWrapRef, getViewport, setViewport, resolveExclusionRects],
  );

  const markManualCameraInteraction = useCallback(() => {
    pannedBatchIdRef.current = currentBatchIdRef.current;
    manualCameraInteractedRef.current = true;
    if (firstBloomTimerRef.current !== null) {
      window.clearTimeout(firstBloomTimerRef.current);
      firstBloomTimerRef.current = null;
    }
  }, []);

  const handleMoveStart = useCallback<OnMoveStart>((event) => {
    if (event) {
      markManualCameraInteraction();
      onViewportMoveStateChange?.(true);
      onTourUserPan?.();
    }
  }, [markManualCameraInteraction, onViewportMoveStateChange, onTourUserPan]);

  const handleMoveEnd = useCallback<OnMoveEnd>(() => {
    onViewportMoveStateChange?.(false);
  }, [onViewportMoveStateChange]);

  // 布局方向切换时立即刷新全部节点 Handle 锚点方位，消除切换首帧连线端点滞后折角
  useEffect(() => {
    const ids = flowNodesRef.current.map((n) => n.id);
    if (ids.length > 0) {
      updateNodeInternals(ids);
    }
  }, [layoutMode, updateNodeInternals]);

  // 全图概览适配：仅在显式点击「适配」、点击「整理」、切换纵向/横向/放射布局、回滚检查点或静态挂载初始图谱时触发，
  // 布局切换与一键整理直接基于目标终态 targetPositions 同步推进镜头（零 160ms 半途弹簧采样漂移）。
  useEffect(() => {
    const firstBloom = prevCountRef.current === 0 && nodeCount > 0;
    const modeChanged = prevModeRef.current !== layoutMode && nodeCount > 0;
    const explicitFit = prevNonceRef.current !== fitViewNonce && nodeCount > 0;
    const arranged = prevArrangeNonceRef.current !== arrangeNonce && nodeCount > 0;
    prevCountRef.current = nodeCount;
    prevModeRef.current = layoutMode;
    prevNonceRef.current = fitViewNonce;
    prevArrangeNonceRef.current = arrangeNonce;

    if (explicitFit || modeChanged || arranged) {
      pannedBatchIdRef.current = -1;
      manualCameraInteractedRef.current = false;
    }

    const staticFirstBloom =
      firstBloom &&
      (!generationFocusRef.current || !autoFocusRef.current || !isGeneratingRef.current);
    if (!staticFirstBloom && !modeChanged && !explicitFit && !arranged) return;

    if (modeChanged || arranged || explicitFit) {
      fitAllNodesToSafeViewport(reducedMotion ? 0 : 340);
      return;
    }

    const duration = reducedMotion ? 0 : 380;
    const timer = window.setTimeout(() => {
      firstBloomTimerRef.current = null;
      if (manualCameraInteractedRef.current) return;
      fitAllNodesToSafeViewport(duration);
    }, 48);
    firstBloomTimerRef.current = timer;
    return () => {
      window.clearTimeout(timer);
      if (firstBloomTimerRef.current === timer) {
        firstBloomTimerRef.current = null;
      }
    };
  }, [nodeCount, layoutMode, fitViewNonce, arrangeNonce, fitAllNodesToSafeViewport, reducedMotion]);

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
      manualCameraInteractedRef.current = false;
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
      if (!explicitNodeAction) {
        pendingSettleBatchRef.current = generationFocus.batchId;
      }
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

      if (!manualTriggered && !isGeneratingRef.current && !explicitNodeAction) {
        if (
          pendingSettleBatchRef.current !== -1 &&
          !tourActiveRef.current &&
          pinnedCountRef.current === 0 &&
          !manualCameraInteractedRef.current
        ) {
          pendingSettleBatchRef.current = -1;
          const allIds = flowNodesRef.current.map((n) => n.id);
          const visible = areNodesReadableInSafeViewport(
            allIds,
            latestTargets,
            latestMeasured,
            getViewport(),
            containerSize,
            insets,
            AUTO_READABLE_MIN_ZOOM,
            0,
            resolveExclusionRects(containerSize),
          );
          if (!visible) {
            autoFitBalancedViewport(reducedMotion ? 0 : 280, focusIds);
          }
        }
        return;
      }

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
            0.68,
            14,
            resolveExclusionRects(containerSize),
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
          minZoom: 0.12,
          maxZoom: 1.04,
          readableMinZoom: 0.68,
          exclusionRects: resolveExclusionRects(containerSize),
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
    resolveExclusionRects,
    autoFitBalancedViewport,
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

  // AI 全局导读镜头推进：总览站放宽至 minZoom 0.12 完整纳管超大图谱，重点站平滑聚焦该簇并保持可读缩放
  const prevTourNonceRef = useRef<number>(-1);
  useEffect(() => {
    if (!tourFocusRequest || tourFocusRequest.nonce === prevTourNonceRef.current) return;
    prevTourNonceRef.current = tourFocusRequest.nonce;
    const delay = reducedMotion ? 0 : 80;
    const timer = window.setTimeout(() => {
      const wrapEl = canvasWrapRef.current;
      const containerSize: NodeSize = {
        width: wrapEl?.clientWidth || 960,
        height: wrapEl?.clientHeight || 640,
      };
      const allIds = tourFocusRequest.isOverview
        ? flowNodesRef.current.map((n) => n.id)
        : tourFocusRequest.nodeIds;
      const vp = computeFocusViewport(
        allIds,
        targetPositionsRef.current,
        measuredSizesRef.current,
        containerSize,
        safeInsetsRef.current,
        {
          anchorNodeId: tourFocusRequest.primaryNodeId,
          latestNodeId: tourFocusRequest.primaryNodeId,
          minZoom: 0.12,
          maxZoom: tourFocusRequest.isOverview ? 1.02 : 1.08,
          readableMinZoom: tourFocusRequest.isOverview ? 0.12 : 0.6,
        },
      );
      if (vp) {
        void setViewport(vp, {
          duration: reducedMotion ? 0 : 560,
        });
      }
    }, delay);
    return () => window.clearTimeout(timer);
  }, [tourFocusRequest, canvasWrapRef, setViewport, reducedMotion]);

  // 流式推演结束（true -> false）后平滑收拢镜头：避免停留在流式期局部 101%/104% 放大视角导致兄弟卡被写作舱遮挡或裁出右侧视口
  useEffect(() => {
    const wasGenerating = wasGeneratingRef.current;
    wasGeneratingRef.current = isGenerating;
    if (isGenerating) return;
    const shouldSettle = shouldAutoSettleFitAfterGeneration({
      wasGenerating,
      isGenerating,
      autoFocusGeneration,
      nodeCount,
      pinnedCount,
      userPannedCurrentBatch: currentBatchIdRef.current === pannedBatchIdRef.current,
      explicitNodeAction: Boolean(generationFocusRef.current?.explicitNodeAction),
      tourActive,
    });
    if (!shouldSettle && pendingSettleBatchRef.current === -1) return;
    if (
      !shouldSettle &&
      (!autoFocusGeneration ||
        tourActive ||
        pinnedCount > 0 ||
        nodeCount === 0 ||
        currentBatchIdRef.current === pannedBatchIdRef.current ||
        Boolean(generationFocusRef.current?.explicitNodeAction))
    ) {
      pendingSettleBatchRef.current = -1;
      return;
    }
    const timer = window.setTimeout(() => {
      pendingSettleBatchRef.current = -1;
      const wrapEl = canvasWrapRef.current;
      const nodes = flowNodesRef.current;
      if (!wrapEl || nodes.length === 0 || isGeneratingRef.current || tourActiveRef.current) return;
      if (nodes.length > 24 || pinnedCountRef.current > 0 || !autoFocusRef.current) return;
      if (currentBatchIdRef.current === pannedBatchIdRef.current) return;
      const allIds = nodes.map((n) => n.id);
      const containerSize: NodeSize = {
        width: wrapEl.clientWidth || 960,
        height: wrapEl.clientHeight || 640,
      };
      const exclusionRects = resolveExclusionRects(containerSize);
      const visible = areNodesReadableInSafeViewport(
        allIds,
        targetPositionsRef.current,
        measuredSizesRef.current,
        getViewport(),
        containerSize,
        safeInsetsRef.current,
        AUTO_READABLE_MIN_ZOOM,
        0,
        exclusionRects,
      );
      if (visible) return;
      autoFitBalancedViewport(reducedMotion ? 0 : 320);
    }, reducedMotion ? 0 : 140);
    return () => window.clearTimeout(timer);
  }, [
    isGenerating,
    autoFocusGeneration,
    nodeCount,
    pinnedCount,
    tourActive,
    canvasWrapRef,
    getViewport,
    resolveExclusionRects,
    autoFitBalancedViewport,
    reducedMotion,
  ]);

  // 节点数量增减（如剪枝删卡、补全插卡）或全景雷达自动显隐后，若已有卡片溢出视口、被缩得过小或被雷达遮挡，均衡回正镜头
  const radarActive = radarNodes.length >= RADAR_MIN_NODES && !radarCollapsed;
  useEffect(() => {
    const prevCount = prevAutoRefitNodeCountRef.current;
    prevAutoRefitNodeCountRef.current = nodeCount;
    const prevRadar = prevRadarVisibleRef.current;
    prevRadarVisibleRef.current = radarActive;

    const countChangedAfterMount = prevCount > 0 && nodeCount > 0 && prevCount !== nodeCount;
    const radarJustShown = !prevRadar && radarActive && nodeCount > 0;
    if (!countChangedAfterMount && !radarJustShown) return;
    if (isGenerating || tourActive || !autoFocusGeneration || pinnedCount > 0) return;
    if (manualCameraInteractedRef.current || currentBatchIdRef.current === pannedBatchIdRef.current) return;

    const timer = window.setTimeout(() => {
      const wrapEl = canvasWrapRef.current;
      const nodes = flowNodesRef.current;
      if (!wrapEl || nodes.length === 0 || isGeneratingRef.current || tourActiveRef.current) return;
      if (pinnedCountRef.current > 0 || !autoFocusRef.current) return;
      if (manualCameraInteractedRef.current || currentBatchIdRef.current === pannedBatchIdRef.current) return;
      const containerSize: NodeSize = {
        width: wrapEl.clientWidth || 960,
        height: wrapEl.clientHeight || 640,
      };
      const exclusionRects = resolveExclusionRects(containerSize);
      const vp = getViewport();
      const allIds = nodes.map((n) => n.id);
      const gf = generationFocusRef.current;
      const checkIds =
        radarJustShown && gf?.explicitNodeAction && gf.focusNodeIds.length > 0
          ? gf.focusNodeIds.filter((id) => Boolean(targetPositionsRef.current[id]))
          : allIds;
      const targetCheckIds = checkIds.length > 0 ? checkIds : allIds;
      const visible = areNodesReadableInSafeViewport(
        targetCheckIds,
        targetPositionsRef.current,
        measuredSizesRef.current,
        vp,
        containerSize,
        safeInsetsRef.current,
        0.58,
        0,
        exclusionRects,
      );
      if (visible) return;
      autoFitBalancedViewport(reducedMotion ? 0 : 300, radarJustShown ? targetCheckIds : undefined);
    }, reducedMotion ? 0 : 160);
    return () => window.clearTimeout(timer);
  }, [
    nodeCount,
    radarActive,
    isGenerating,
    tourActive,
    autoFocusGeneration,
    pinnedCount,
    canvasWrapRef,
    getViewport,
    resolveExclusionRects,
    autoFitBalancedViewport,
    reducedMotion,
  ]);

  // 窗口或画布尺寸变化后（含悬浮写作舱随之改变安全区），若已有卡片被挤出未遮挡安全视口，
  // 自动重新适配；卡片仍完整可见时不动镜头，尊重用户手动平移缩放。生成中交给局部聚焦逻辑。
  useEffect(() => {
    const wrapEl = canvasWrapRef.current;
    if (!wrapEl || typeof ResizeObserver === 'undefined') return;
    let timer: number | null = null;
    let lastWidth = wrapEl.clientWidth;
    let lastHeight = wrapEl.clientHeight;
    const observer = new ResizeObserver(() => {
      const width = wrapEl.clientWidth;
      const height = wrapEl.clientHeight;
      if (Math.abs(width - lastWidth) < 8 && Math.abs(height - lastHeight) < 8) return;
      lastWidth = width;
      lastHeight = height;
      if (timer !== null) window.clearTimeout(timer);
      // 等悬浮写作舱按新窗口尺寸回报安全区后再判断
      timer = window.setTimeout(() => {
        timer = null;
        const nodes = flowNodesRef.current;
        if (
          nodes.length === 0 ||
          isGeneratingRef.current ||
          manualCameraInteractedRef.current ||
          currentBatchIdRef.current === pannedBatchIdRef.current
        ) {
          return;
        }
        const containerSize: NodeSize = { width: wrapEl.clientWidth, height: wrapEl.clientHeight };
        const visible = areNodesReadableInSafeViewport(
          nodes.map((n) => n.id),
          targetPositionsRef.current,
          measuredSizesRef.current,
          getViewport(),
          containerSize,
          safeInsetsRef.current,
          0.58,
          0,
          resolveExclusionRects(containerSize),
        );
        if (visible) return;
        autoFitBalancedViewport(reducedMotion ? 0 : 280);
      }, 240);
    });
    observer.observe(wrapEl);
    return () => {
      observer.disconnect();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [canvasWrapRef, getViewport, resolveExclusionRects, autoFitBalancedViewport, reducedMotion]);

  // 悬浮写作舱安全区变化（停靠切换、尺寸调整或时间轴展开）后，若非生成态且有卡片被遮挡则均衡回正
  useEffect(() => {
    if (!safeViewportInsets || !safeInsetsReady) return;
    const key = `${Math.round(safeViewportInsets.top)},${Math.round(safeViewportInsets.right)},${Math.round(safeViewportInsets.bottom)},${Math.round(safeViewportInsets.left)}`;
    if (lastSafeInsetsKeyRef.current === null) {
      lastSafeInsetsKeyRef.current = key;
      return;
    }
    if (lastSafeInsetsKeyRef.current === key) return;
    lastSafeInsetsKeyRef.current = key;
    const timer = window.setTimeout(() => {
      const wrapEl = canvasWrapRef.current;
      const nodes = flowNodesRef.current;
      if (
        !wrapEl ||
        nodes.length === 0 ||
        isGeneratingRef.current ||
        tourActiveRef.current ||
        pinnedCountRef.current > 0 ||
        manualCameraInteractedRef.current ||
        currentBatchIdRef.current === pannedBatchIdRef.current
      ) {
        return;
      }
      const containerSize: NodeSize = {
        width: wrapEl.clientWidth || 960,
        height: wrapEl.clientHeight || 640,
      };
      const visible = areNodesReadableInSafeViewport(
        nodes.map((n) => n.id),
        targetPositionsRef.current,
        measuredSizesRef.current,
        getViewport(),
        containerSize,
        safeInsetsRef.current,
        0.58,
        0,
        resolveExclusionRects(containerSize),
      );
      if (visible) return;
      autoFitBalancedViewport(reducedMotion ? 0 : 280);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [safeViewportInsets, safeInsetsReady, canvasWrapRef, getViewport, resolveExclusionRects, autoFitBalancedViewport, reducedMotion]);

  const initialFitOptions = useMemo(
    () => ({
      padding: toFlowPadding(safeViewportInsets),
      maxZoom: 1.05,
      minZoom: 0.12,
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
      onMoveEnd={handleMoveEnd}
      onPaneClick={onPaneClick}
      nodesDraggable
      nodesConnectable={false}
      elementsSelectable={false}
      disableKeyboardA11y
      panOnDrag={PAN_ON_DRAG_BUTTONS}
      panActivationKeyCode={null}
      deleteKeyCode={null}
      selectionKeyCode={null}
      panOnScroll
      zoomOnPinch
      zoomOnScroll
      zoomOnDoubleClick={false}
      minZoom={CANVAS_MIN_ZOOM}
      maxZoom={CANVAS_MAX_ZOOM}
      onlyRenderVisibleElements={flowNodes.length >= 80}
      fitViewOptions={initialFitOptions}
      proOptions={{ hideAttribution: true }}
    >
      <FlowZoomBridge
        bus={zoomBus}
        nodeCount={nodeCount}
        onRequestFitView={onRequestFitView}
        onManualZoom={markManualCameraInteraction}
        onTourUserPan={onTourUserPan}
        onLodChange={onLodChange}
        reducedMotion={reducedMotion}
      />
      {radarNodes.length >= RADAR_MIN_NODES ? (
        <CanvasRadarMinimap
          nodes={radarNodes}
          positions={targetPositions}
          measuredSizes={measuredSizes}
          selectedNodeId={selectedNodeId}
          highlightedIds={radarHighlightedIds}
          canvasWrapRef={canvasWrapRef}
          collapsed={radarCollapsed}
          onCollapsedChange={setRadarCollapsed}
        />
      ) : null}
      <Background
        variant={BackgroundVariant.Dots}
        gap={20}
        size={1}
        className="tg-canvas-dots"
      />
      {dotRoamActive && flowNodes.length > 0 ? (
        <DotRoamOverlay
          windowActive={windowActive}
          reducedMotion={reducedMotion}
          paused={dotRoamPaused}
          graph={dotRoamGraph}
          flowNodes={flowNodes}
          targetPositions={targetPositions}
          measuredSizes={measuredSizes}
          layoutMode={layoutMode}
          selectedNodeId={selectedNodeId}
          focusedNodeId={focusedNodeId}
          canvasWrapRef={canvasWrapRef}
          safeViewportInsets={safeViewportInsets}
          onArriveNode={onDotRoamArriveNode}
        />
      ) : null}
      {flowNodes.length > 1 ? (
        <EdgePortalOverlay
          graph={dotRoamGraph}
          flowNodes={flowNodes}
          targetPositions={targetPositions}
          measuredSizes={measuredSizes}
          edgeAnchorMap={edgeAnchorMap}
          layoutMode={layoutMode}
          activeNodeId={selectedNodeId ?? focusedNodeId}
          canvasWrapRef={canvasWrapRef}
          safeViewportInsets={safeViewportInsets}
          disabled={edgePortalDisabled}
          viewportMoving={viewportMoving}
          reducedMotion={reducedMotion}
          windowActive={windowActive}
          onJumpToNode={onPortalJumpToNode}
          onPeekNodeChange={onPeekNodeChange}
          hideEmojiIcons={hideEmojiIcons}
        />
      ) : null}
    </ReactFlow>
  );
}

export function ThinkingGraphPane({
  graph,
  rawText,
  telemetry,
  capabilities,
  layoutMode: controlledLayoutMode,
  onLayoutModeChange,
  pinnedPositions,
  onPinPosition,
  onUnlockPin,
  onResetAllPins,
  hoveredNodeId,
  onHoverNode,
  selectedNodeId = null,
  onClearSelection,
  onExitFocusNode,
  cursorMatchedNodeId,
  highlightedNodeIds,
  onSelectNode,
  onEditNode,
  onAcceptGhost,
  focusedNodeId = null,
  generationFocus = null,
  diverging = false,
  collapsedNodeIds,
  nodeReferences = [],
  onFocusDiverge,
  onQuickDiverge,
  onAttachReference,
  onAskNode,
  onStartTour,
  tourActive = false,
  tourFocusRequest = null,
  tourHighlightedNodeIds,
  onTourUserPan,
  tourHudSlot,
  onOpenReference,
  onNavigateBoardPortal,
  onToggleCollapse,
  onSetCollapsedNodes,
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
  headerExtraSlot,
  previewDimmedNodeIds,
  previewTargetNodeIds,
  branchDiffByNodeId,
  branchDiffHudSlot,
  collapsingNodes = [],
  sidecarHints = [],
  renderSidecarBadge,
  renderPluginFooterSlot,
  hideEmojiIcons = true,
  timelineSlot,
  hasTimeline = false,
  footerExtraSlot,
  onSaveCheckpoint,
  savingCheckpoint = false,
  onOpenProfileDrawer,
  onLoadSampleBoard,
  loadingSampleBoard = false,
  onOpenModelSettings,
  profileEnabled = false,
  contextKbCount = 0,
  onClose,
  fullScreenStage = false,
  safeViewportInsets,
  fitViewNonce = 0,
  hideTelemetryRow = false,
  externalFocusRequest = null,
  onEvaluateFormulaEquivalences,
  windowActive = true,
  reducedMotion: reducedMotionProp,
}: ThinkingGraphPaneProps) {
  const paneRef = useRef<HTMLElement>(null);
  const canvasWrapRef = useRef<HTMLDivElement>(null);
  const hoverOwnerRef = useRef<string | null>(hoveredNodeId);
  useEffect(() => {
    hoverOwnerRef.current = hoveredNodeId;
  }, [hoveredNodeId]);

  const handleHoverEnter = useCallback(
    (nodeId: string | null) => {
      hoverOwnerRef.current = nodeId;
      onHoverNode(nodeId);
    },
    [onHoverNode],
  );

  const handleHoverLeave = useCallback(
    (nodeId: string) => {
      if (!shouldClearHoveredNode(hoverOwnerRef.current, nodeId)) {
        return;
      }
      hoverOwnerRef.current = null;
      onHoverNode(null);
    },
    [onHoverNode],
  );
  const [measuredFullscreenInsets, setMeasuredFullscreenInsets] =
    useState<ViewportSafeInsets | null>(null);
  useLayoutEffect(() => {
    if (!fullScreenStage) return;
    const paneEl = paneRef.current;
    if (!paneEl) return;
    const measure = () => {
      const paneRect = paneEl.getBoundingClientRect();
      if (paneRect.height <= 0) return;
      const chromeEl = paneEl.querySelector<HTMLElement>('.tg-top-chrome');
      const dockEl = paneEl.querySelector<HTMLElement>('.tg-bottom-right-dock');
      const chromeRect = chromeEl?.getBoundingClientRect() ?? null;
      const dockRect = dockEl?.getBoundingClientRect() ?? null;
      const next = computeFullscreenSafeInsets({
        paneTop: paneRect.top,
        paneBottom: paneRect.bottom,
        chromeBottom: chromeRect ? chromeRect.bottom : null,
        chromeHeight: chromeRect ? chromeRect.height : 0,
        dockTop: dockRect ? dockRect.top : null,
        dockHeight: dockRect ? dockRect.height : 0,
      });
      setMeasuredFullscreenInsets((prev) =>
        prev &&
        prev.top === next.top &&
        prev.right === next.right &&
        prev.bottom === next.bottom &&
        prev.left === next.left
          ? prev
          : next,
      );
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(paneEl);
    const chromeEl = paneEl.querySelector<HTMLElement>('.tg-top-chrome');
    const dockEl = paneEl.querySelector<HTMLElement>('.tg-bottom-right-dock');
    if (chromeEl) ro.observe(chromeEl);
    if (dockEl) ro.observe(dockEl);
    window.addEventListener('resize', measure);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [fullScreenStage, graph.nodes.length, hasTimeline]);
  const safeInsetsReady = Boolean(!fullScreenStage || measuredFullscreenInsets !== null);
  const chromeSafeInsets = fullScreenStage
    ? (measuredFullscreenInsets ?? DEFAULT_FULLSCREEN_SAFE_INSETS)
    : undefined;
  const effectiveSafeInsets = useMemo<ViewportSafeInsets | undefined>(() => {
    if (!safeViewportInsets) return chromeSafeInsets;
    if (!chromeSafeInsets) return safeViewportInsets;
    return {
      top: Math.max(safeViewportInsets.top, chromeSafeInsets.top),
      right: Math.max(safeViewportInsets.right, chromeSafeInsets.right),
      bottom: Math.max(safeViewportInsets.bottom, chromeSafeInsets.bottom),
      left: Math.max(safeViewportInsets.left, chromeSafeInsets.left),
    };
  }, [safeViewportInsets, chromeSafeInsets]);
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

  const [internalLayoutMode, setInternalLayoutMode] = useState<LayoutMode>(readStoredLayoutMode);
  const layoutMode = controlledLayoutMode ?? internalLayoutMode;
  const layoutCapsule = useSlidingCapsule(layoutMode);
  const pinnedPositionsCountRef = useRef(0);
  pinnedPositionsCountRef.current = Object.keys(pinnedPositions).length;
  const setLayoutMode = useCallback(
    (next: LayoutMode) => {
      if (next === layoutMode) return;
      if (onLayoutModeChange) {
        onLayoutModeChange(next);
        return;
      }
      setInternalLayoutMode(next);
      writeStoredLayoutMode(next);
      // 非受控模式下外部 pinnedPositions 未按布局隔离，切换生长方向时主动清空旧坐标系锁定坐标
      if (pinnedPositionsCountRef.current > 0) {
        onResetAllPins?.();
      }
    },
    [layoutMode, onLayoutModeChange, onResetAllPins],
  );
  const [zoomMenuOpen, setZoomMenuOpen] = useState(false);
  const cardDomMapRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const pendingFocusDomIdRef = useRef<string | null>(null);
  const handleRegisterCardDom = useCallback((nodeId: string, el: HTMLDivElement | null) => {
    if (el) cardDomMapRef.current.set(nodeId, el);
    else cardDomMapRef.current.delete(nodeId);
  }, []);
  const focusCardDom = useCallback((nodeId: string) => {
    const el = cardDomMapRef.current.get(nodeId);
    if (el && el.isConnected) {
      el.focus({ preventScroll: true });
      return true;
    }
    return false;
  }, []);
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [viewportMoving, setViewportMoving] = useState(false);
  const [springsMoving, setSpringsMoving] = useState(false);
  const [measuredSizes, setMeasuredSizes] = useState<Record<string, NodeSize>>({});
  const prevNodeDataRef = useRef<Map<string, ThinkingCardNodeData>>(new Map());
  const prevFlowNodesRef = useRef<Map<string, ThinkingFlowNode>>(new Map());
  const prevFlowEdgesRef = useRef<Map<string, ThinkingFlowEdge>>(new Map());
  const [expandedNodeIds, setExpandedNodeIds] = useState<ReadonlySet<string>>(() => new Set());
  const [autoFocusGeneration, setAutoFocusGeneration] = useState(true);
  const [manualRefocusNonce, setManualRefocusNonce] = useState(0);
  const [localFitNonce, setLocalFitNonce] = useState(0);
  const [arrangeNonce, setArrangeNonce] = useState(0);
  const zoomBus = useMemo(
    () => createZoomControlBus(1.0, CANVAS_MIN_ZOOM, CANVAS_MAX_ZOOM),
    [],
  );
  const handleRequestFitView = useCallback(() => {
    setLocalFitNonce((v) => v + 1);
  }, []);

  useEffect(() => {
    if (externalFocusRequest && externalFocusRequest.nodeId) {
      setFocusNodeRequest(externalFocusRequest);
    }
  }, [externalFocusRequest]);
  const handleAutoArrange = useCallback(() => {
    if (graph.nodes.length === 0) return;
    playUiSound('pill');
    setDraggingId(null);
    onResetAllPins?.();
    setArrangeNonce((v) => v + 1);
  }, [graph.nodes.length, onResetAllPins]);
  const [focusNodeRequest, setFocusNodeRequest] = useState<{ nodeId: string; nonce: number } | null>(null);
  const [dotRoamActive, setDotRoamActive] = useState(false);
  const [spineFocusOn, setSpineFocusOn] = useState(false);
  const [showLabTelemetry, setShowLabTelemetryState] = useState<boolean>(readStoredTelemetryVisible);
  const toggleLabTelemetry = useCallback(() => {
    setShowLabTelemetryState((prev) => {
      const next = !prev;
      writeStoredTelemetryVisible(next);
      return next;
    });
  }, []);
  const [labMenuOpen, setLabMenuOpen] = useState(false);
  const [labMenuCoords, setLabMenuCoords] = useState<{ top: number; left: number; maxHeight: number } | null>(null);
  const labMenuWrapRef = useRef<HTMLDivElement>(null);
  const labMenuTriggerRef = useRef<HTMLButtonElement>(null);
  const labMenuRef = useRef<HTMLDivElement>(null);
  const wasLabMenuOpenRef = useRef(false);
  const restoreLabMenuFocusRef = useRef(false);
  const closeLabMenuWithFocusRestore = useCallback(() => {
    restoreLabMenuFocusRef.current = true;
    setLabMenuOpen(false);
  }, []);
  useEscapeLayer(labMenuOpen, closeLabMenuWithFocusRestore);

  const updateLabMenuPosition = useCallback(() => {
    const trigger = labMenuTriggerRef.current;
    if (!trigger || typeof window === 'undefined') return;
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth || 1024;
    const vh = window.innerHeight || 768;
    const menuWidth = Math.min(264, Math.max(220, vw - 24));
    const margin = 12;
    const left = Math.max(margin, Math.min(rect.right - menuWidth, vw - menuWidth - margin));
    const top = Math.max(margin, Math.min(rect.bottom + 6, vh - 160));
    const maxHeight = Math.max(160, vh - top - margin);
    setLabMenuCoords({ top, left, maxHeight });
  }, []);

  useLayoutEffect(() => {
    if (!labMenuOpen) {
      setLabMenuCoords(null);
      return;
    }
    updateLabMenuPosition();
    const onReposition = () => updateLabMenuPosition();
    window.addEventListener('resize', onReposition);
    window.addEventListener('scroll', onReposition, true);
    return () => {
      window.removeEventListener('resize', onReposition);
      window.removeEventListener('scroll', onReposition, true);
    };
  }, [labMenuOpen, updateLabMenuPosition]);

  useEffect(() => {
    if (!labMenuOpen) {
      if (wasLabMenuOpenRef.current) {
        wasLabMenuOpenRef.current = false;
        if (restoreLabMenuFocusRef.current) {
          restoreLabMenuFocusRef.current = false;
          labMenuTriggerRef.current?.focus({ preventScroll: true });
        }
      }
      return;
    }

    wasLabMenuOpenRef.current = true;
    const menu = labMenuRef.current;
    if (menu && !menu.contains(document.activeElement)) {
      const items = Array.from(
        menu.querySelectorAll<HTMLButtonElement>('button:not([disabled])'),
      );
      items[0]?.focus({ preventScroll: true });
    }

    const handlePointerDownOutside = (event: PointerEvent) => {
      const wrap = labMenuWrapRef.current;
      const target = event.target;
      if (
        target instanceof Node &&
        !wrap?.contains(target) &&
        !labMenuRef.current?.contains(target)
      ) {
        restoreLabMenuFocusRef.current = false;
        setLabMenuOpen(false);
      }
    };
    const handleMenuKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeLabMenuWithFocusRestore();
        return;
      }
      const activeMenu = labMenuRef.current;
      if (!activeMenu) return;
      const target = event.target as Node | null;
      const inMenuContext =
        (target !== null && activeMenu.contains(target)) ||
        activeMenu.contains(document.activeElement) ||
        document.activeElement === labMenuTriggerRef.current;
      if (!inMenuContext) return;
      if (
        event.key !== 'ArrowDown' &&
        event.key !== 'ArrowUp' &&
        event.key !== 'Home' &&
        event.key !== 'End'
      ) {
        return;
      }
      const items = Array.from(
        activeMenu.querySelectorAll<HTMLButtonElement>('button:not([disabled])'),
      );
      if (items.length === 0) return;
      event.preventDefault();
      event.stopPropagation();
      const currentIndex = items.indexOf(document.activeElement as HTMLButtonElement);
      let nextIndex = 0;
      if (event.key === 'ArrowDown') {
        nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % items.length;
      } else if (event.key === 'ArrowUp') {
        nextIndex = currentIndex <= 0 ? items.length - 1 : currentIndex - 1;
      } else if (event.key === 'Home') {
        nextIndex = 0;
      } else {
        nextIndex = items.length - 1;
      }
      items[nextIndex]?.focus({ preventScroll: true });
    };
    window.addEventListener('pointerdown', handlePointerDownOutside, true);
    window.addEventListener('keydown', handleMenuKeyDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDownOutside, true);
      window.removeEventListener('keydown', handleMenuKeyDown, true);
    };
  }, [labMenuOpen, closeLabMenuWithFocusRestore]);
  const [peekNodeId, setPeekNodeId] = useState<string | null>(null);
  const [wheelRequest, setWheelRequest] = useState<WheelOpenRequest | null>(null);
  const [wheelTargetId, setWheelTargetId] = useState<string | null>(null);
  const [wheelPreview, setWheelPreview] = useState<WheelPreviewSelection | null>(null);
  const [manualNodeDraft, setManualNodeDraft] = useState<ManualNodeDraft | null>(null);
  const [formulaEquivalenceMap, setFormulaEquivalenceMap] = useState<
    Record<string, FormulaEquivalenceStatus>
  >({});

  const formulaPairsKey = useMemo(
    () =>
      collectFormulaChildPairs(graph)
        .map((p) => `${p.childId}|${p.parentLatex}|${p.childLatex}`)
        .sort()
        .join('\n'),
    [graph],
  );

  useEffect(() => {
    if (!formulaPairsKey) {
      setFormulaEquivalenceMap((prev) => (Object.keys(prev).length === 0 ? prev : {}));
      return;
    }
    if (!onEvaluateFormulaEquivalences) {
      setFormulaEquivalenceMap(evaluateLightweightFormulaEquivalences(graph));
      return;
    }
    let cancelled = false;
    onEvaluateFormulaEquivalences(graph)
      .then((res) => {
        if (!cancelled) setFormulaEquivalenceMap(res);
      })
      .catch(() => {
        if (!cancelled) setFormulaEquivalenceMap({});
      });
    return () => {
      cancelled = true;
    };
  }, [formulaPairsKey, onEvaluateFormulaEquivalences]);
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

  // 子树端口折合收拢状态机（185ms）：新增折叠父节点时让被隐藏的子树物理滑入父卡片连接端口并淡出后再卸载
  const [prevCollapsedState, setPrevCollapsedState] = useState<ReadonlySet<string>>(effectiveCollapsed);
  const [foldingParentIds, setFoldingParentIds] = useState<ReadonlySet<string>>(() => new Set());
  if (prevCollapsedState !== effectiveCollapsed) {
    setPrevCollapsedState(effectiveCollapsed);
    if (reducedMotion || !windowActive) {
      if (foldingParentIds.size > 0) setFoldingParentIds(new Set());
    } else {
      const nextFolding = new Set<string>(foldingParentIds);
      let changed = false;
      for (const id of effectiveCollapsed) {
        if (!prevCollapsedState.has(id)) {
          nextFolding.add(id);
          changed = true;
        }
      }
      for (const id of Array.from(nextFolding)) {
        if (!effectiveCollapsed.has(id)) {
          nextFolding.delete(id);
          changed = true;
        }
      }
      if (changed) {
        setFoldingParentIds(nextFolding);
      }
    }
  }

  useEffect(() => {
    if (foldingParentIds.size === 0) return;
    const timer = window.setTimeout(() => {
      setFoldingParentIds(new Set());
    }, 185);
    return () => window.clearTimeout(timer);
  }, [foldingParentIds]);

  const filterCollapsedSet = useMemo<ReadonlySet<string>>(() => {
    if (foldingParentIds.size === 0) return effectiveCollapsed;
    const retained = new Set<string>();
    for (const id of effectiveCollapsed) {
      if (!foldingParentIds.has(id)) retained.add(id);
    }
    return retained;
  }, [effectiveCollapsed, foldingParentIds]);

  const postCollapseProjection = useMemo(
    () => filterVisibleGraph(graph, effectiveCollapsed),
    [graph, effectiveCollapsed],
  );
  const hiddenDescendantCount = postCollapseProjection.hiddenDescendantCount;

  const { graph: visibleGraph } = useMemo(
    () =>
      foldingParentIds.size === 0
        ? postCollapseProjection
        : filterVisibleGraph(graph, filterCollapsedSet),
    [foldingParentIds.size, postCollapseProjection, graph, filterCollapsedSet],
  );

  // 正在折合收拢进父节点端口的子孙节点映射（descendantId -> collapsedAncestorId）
  const foldingAncestorByNode = useMemo<ReadonlyMap<string, string>>(() => {
    const map = new Map<string, string>();
    if (foldingParentIds.size === 0) return map;
    const postVisibleSet = new Set(postCollapseProjection.graph.nodes.map((n) => n.id));
    const byId = new Map(graph.nodes.map((n) => [n.id, n]));
    for (const node of visibleGraph.nodes) {
      if (postVisibleSet.has(node.id)) continue;
      let cursor = node.parent_id;
      const guard = new Set<string>([node.id]);
      while (cursor && !guard.has(cursor)) {
        guard.add(cursor);
        if (effectiveCollapsed.has(cursor)) {
          map.set(node.id, cursor);
          break;
        }
        cursor = byId.get(cursor)?.parent_id ?? null;
      }
    }
    return map;
  }, [foldingParentIds.size, postCollapseProjection.graph.nodes, graph.nodes, visibleGraph.nodes, effectiveCollapsed]);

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

  // 自动森林排版仅依赖拓扑、方向、同级排序策略与尺寸，彻底与 pinnedPositions 解耦（单卡拖拽期间零 d3-hierarchy 重排）
  const siblingOrder = telemetry.siblingOrder ?? 'semantic_kind';
  const autoForest = useMemo(
    () =>
      computeAutoForestLayout(
        postCollapseProjection.graph,
        layoutMode,
        measuredSizes,
        siblingOrder,
      ),
    [postCollapseProjection.graph, layoutMode, measuredSizes, siblingOrder],
  );

  const postCollapseTargets = useMemo(
    () =>
      applyPinnedPositions(
        postCollapseProjection.graph.nodes,
        autoForest,
        pinnedPositions,
        measuredSizes,
        layoutMode,
      ),
    [postCollapseProjection.graph.nodes, autoForest, pinnedPositions, measuredSizes, layoutMode],
  );

  const targetPositions = useMemo<Record<string, Point2D>>(() => {
    if (foldingAncestorByNode.size === 0) return postCollapseTargets;
    const merged: Record<string, Point2D> = { ...postCollapseTargets };
    for (const [descId, ancId] of foldingAncestorByNode.entries()) {
      const ancTarget = postCollapseTargets[ancId] ?? ZERO_POINT;
      merged[descId] = computeOutgoingPortCollapseTarget(
        ancTarget,
        layoutMode,
        measuredSizes[ancId],
      );
    }
    return merged;
  }, [foldingAncestorByNode, postCollapseTargets, layoutMode, measuredSizes]);

  const springPinnedIdSet = useMemo<ReadonlySet<string>>(() => {
    const keys = Object.keys(pinnedPositions);
    if (foldingAncestorByNode.size === 0) return new Set(keys);
    return new Set(keys.filter((id) => !foldingAncestorByNode.has(id)));
  }, [pinnedPositions, foldingAncestorByNode]);

  const springPositions = useSpringPositions({
    nodes: visibleGraph.nodes,
    targets: targetPositions,
    measuredSizes,
    layoutMode,
    pinnedIds: springPinnedIdSet,
    draggingId,
    reducedMotion,
    active: windowActive,
    onMovingChange: setSpringsMoving,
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
        if (elapsed > 140 && holdRingRef.current && holdRingBarRef.current) {
          const ratio = Math.min(1, (elapsed - 140) / 280);
          holdRingRef.current.style.opacity = '1';
          holdRingBarRef.current.style.strokeDashoffset = (94.2 * (1 - ratio)).toFixed(1);
        }
        if (elapsed >= 420) {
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

  const [lodLevel, setLodLevel] = useState<SemanticZoomLod>('detail');
  const [navOpen, setNavOpen] = useState(false);
  const [navQuery, setNavQuery] = useState('');
  const [navPreset, setNavPreset] = useState<CanvasFilterPreset>('all');
  const [navMatchIdx, setNavMatchIdx] = useState(0);
  const [lineageSpotlightOn, setLineageSpotlightOn] = useState(false);

  const navHasFilter = Boolean(navQuery.trim()) || navPreset !== 'all';
  const navMatches = useMemo(
    () => (navHasFilter ? filterAndSearchGraphNodes(graph, navQuery, navPreset) : []),
    [graph, navQuery, navPreset, navHasFilter],
  );
  const clampedNavMatchIdx = navMatches.length > 0 ? Math.min(navMatchIdx, navMatches.length - 1) : 0;

  const lineageSpotlight = useMemo(
    () =>
      lineageSpotlightOn
        ? computeLineageSpotlight(graph, selectedNodeId ?? focusedNodeId ?? null)
        : null,
    [lineageSpotlightOn, graph, selectedNodeId, focusedNodeId],
  );

  const clearAndCloseNav = useCallback(() => {
    setNavOpen(false);
    setNavQuery('');
    setNavPreset('all');
    setNavMatchIdx(0);
  }, []);

  const canvasMask = useMemo(
    () =>
      computeCanvasMaskState({
        graph,
        previewDimmedNodeIds,
        previewTargetNodeIds,
        navHasFilter,
        navMatches,
        lineageNodeIds: lineageSpotlight?.nodeIds ?? null,
      }),
    [
      graph,
      previewDimmedNodeIds,
      previewTargetNodeIds,
      navHasFilter,
      navMatches,
      lineageSpotlight,
    ],
  );
  const prevVerifiedSetRef = useRef<ReadonlySet<string>>(new Set());
  const prevSeededGhostSetRef = useRef<ReadonlySet<string>>(new Set());

  const verifiedNodeIds = useMemo<ReadonlySet<string>>(() => {
    if (!rawText || graph.nodes.length === 0) {
      if (prevVerifiedSetRef.current.size === 0) return prevVerifiedSetRef.current;
      const empty = new Set<string>();
      prevVerifiedSetRef.current = empty;
      return empty;
    }
    const chars = Array.from(rawText);
    const verified = new Set<string>();
    for (const node of graph.nodes) {
      if (verifyCodePointEvidenceFromPoints(chars, node.evidence)) {
        verified.add(node.id);
      }
    }
    const prev = prevVerifiedSetRef.current;
    if (prev.size === verified.size) {
      let same = true;
      for (const id of verified) {
        if (!prev.has(id)) {
          same = false;
          break;
        }
      }
      if (same) return prev;
    }
    prevVerifiedSetRef.current = verified;
    return verified;
  }, [graph.nodes, rawText]);

  const seededGhostNodeIds = useMemo<ReadonlySet<string>>(() => {
    if (!rawText || graph.nodes.length === 0) {
      if (prevSeededGhostSetRef.current.size === 0) return prevSeededGhostSetRef.current;
      const empty = new Set<string>();
      prevSeededGhostSetRef.current = empty;
      return empty;
    }
    const seeded = new Set<string>();
    for (const node of graph.nodes) {
      if (node.kind === 'ghost_question' && resolveGhostPromptInBody(rawText, node).seeded) {
        seeded.add(node.id);
      }
    }
    const prev = prevSeededGhostSetRef.current;
    if (prev.size === seeded.size) {
      let same = true;
      for (const id of seeded) {
        if (!prev.has(id)) {
          same = false;
          break;
        }
      }
      if (same) return prev;
    }
    prevSeededGhostSetRef.current = seeded;
    return seeded;
  }, [graph.nodes, rawText]);

  const handleQuickAddChildAtPort = useCallback(
    (parentNode: ThinkingNode, anchorPt: Point2D) => {
      if (!onAddManualNode) return;
      cancelWheelHold();
      const rect = paneRef.current?.getBoundingClientRect();
      const anchorX = rect ? anchorPt.x - rect.left : anchorPt.x;
      const anchorY = rect ? anchorPt.y - rect.top : anchorPt.y;
      const addConfig = resolveWheelAddNodePresets(parentNode.kind);
      setManualNodeDraft({
        parentNode,
        anchorX,
        anchorY,
        initialKind: addConfig.defaultKind,
      });
    },
    [onAddManualNode, cancelWheelHold],
  );

  const handleOpenRootManualDraft = useCallback(
    (clientPt?: Point2D) => {
      if (!onAddManualNode) return;
      cancelWheelHold();
      const rect = paneRef.current?.getBoundingClientRect();
      const anchorX =
        clientPt && rect
          ? clientPt.x - rect.left
          : rect
            ? Math.round(rect.width * 0.5)
            : 360;
      const anchorY =
        clientPt && rect
          ? clientPt.y - rect.top
          : rect
            ? Math.round(rect.height * 0.42)
            : 220;
      setManualNodeDraft({
        parentNode: null,
        anchorX,
        anchorY,
        initialKind: 'issue',
      });
    },
    [onAddManualNode, cancelWheelHold],
  );

  const handleCanvasDoubleClick = useCallback(
    (event: React.MouseEvent<HTMLDivElement>) => {
      if (!onAddManualNode) return;
      const target = event.target;
      if (!(target instanceof HTMLElement)) return;
      if (target.closest('button, a, input, textarea, select, [role="dialog"]')) {
        return;
      }
      const isBlankArea =
        target === canvasWrapRef.current ||
        target.classList.contains('tg-canvas-wrap') ||
        target.classList.contains('react-flow__pane') ||
        Boolean(target.closest('.tg-empty-state'));
      if (isBlankArea) {
        event.preventDefault();
        handleOpenRootManualDraft({ x: event.clientX, y: event.clientY });
      }
    },
    [onAddManualNode, handleOpenRootManualDraft],
  );

  const collapseFocusStateRef = useRef({
    effectiveCollapsed,
    nodes: graph.nodes,
    selectedNodeId,
    focusedNodeId,
  });
  collapseFocusStateRef.current = {
    effectiveCollapsed,
    nodes: graph.nodes,
    selectedNodeId,
    focusedNodeId,
  };

  const handleToggleCollapseWithFocus = useCallback(
    (nodeId: string) => {
      if (!onToggleCollapse) return;
      const snap = collapseFocusStateRef.current;
      const willCollapse = !snap.effectiveCollapsed.has(nodeId);
      if (willCollapse) {
        const nodeById = new Map(snap.nodes.map((n) => [n.id, n]));
        const isDescendant = (candId: string | null | undefined): boolean => {
          if (!candId || candId === nodeId) return false;
          const visited = new Set<string>();
          let cur = nodeById.get(candId)?.parent_id ?? null;
          while (cur && !visited.has(cur)) {
            if (cur === nodeId) return true;
            visited.add(cur);
            cur = nodeById.get(cur)?.parent_id ?? null;
          }
          return false;
        };
        if (
          snap.selectedNodeId === nodeId ||
          isDescendant(snap.selectedNodeId) ||
          isDescendant(snap.focusedNodeId)
        ) {
          pendingFocusDomIdRef.current = nodeId;
          requestAnimationFrame(() => {
            focusCardDom(nodeId);
          });
        }
      }
      onToggleCollapse(nodeId);
    },
    [onToggleCollapse, focusCardDom],
  );

  const radialOrientationByNode = useMemo<ReadonlyMap<string, OutgoingPortSide>>(() => {
    const map = new Map<string, OutgoingPortSide>();
    if (layoutMode !== 'radial') return map;
    for (const node of visibleGraph.nodes) {
      if (!node.parent_id) {
        map.set(node.id, 'right');
        continue;
      }
      const curPos = targetPositions[node.id];
      const parPos = targetPositions[node.parent_id];
      if (!curPos || !parPos) {
        map.set(node.id, 'bottom');
        continue;
      }
      const dx = curPos.x - parPos.x;
      const dy = curPos.y - parPos.y;
      if (Math.abs(dx) > Math.abs(dy)) {
        map.set(node.id, dx >= 0 ? 'right' : 'left');
      } else {
        map.set(node.id, dy < 0 ? 'top' : 'bottom');
      }
    }
    return map;
  }, [layoutMode, visibleGraph.nodes, targetPositions]);

  const deleteFocusStateRef = useRef({
    graph,
    postCollapseGraph: postCollapseProjection.graph,
    targetPositions,
    layoutMode,
    measuredSizes,
    selectedNodeId,
  });
  deleteFocusStateRef.current = {
    graph,
    postCollapseGraph: postCollapseProjection.graph,
    targetPositions,
    layoutMode,
    measuredSizes,
    selectedNodeId,
  };

  const handleDeleteNodeWithFocus = useCallback(
    (nodeId: string, options?: { cascade?: boolean; fromWheel?: boolean }) => {
      if (!onDeleteNode) return;
      const snap = deleteFocusStateRef.current;
      const cascade = Boolean(options?.cascade);
      const impact = computeDeleteNodeImpact(snap.graph, nodeId, cascade);
      const selectionRemoved = Boolean(
        snap.selectedNodeId && impact.removedIds.has(snap.selectedNodeId),
      );
      let nextNode: ThinkingNode | null = null;
      if (selectionRemoved) {
        const nextSelectedId = resolveSelectionAfterDelete(
          snap.postCollapseGraph,
          snap.targetPositions,
          nodeId,
          snap.layoutMode,
          cascade,
          snap.measuredSizes,
        );
        if (nextSelectedId && !impact.removedIds.has(nextSelectedId)) {
          nextNode =
            snap.postCollapseGraph.nodes.find((n) => n.id === nextSelectedId) ?? null;
        }
      }
      onDeleteNode(nodeId, options);
      if (nextNode) {
        pendingFocusDomIdRef.current = nextNode.id;
        onSelectNode(nextNode);
        requestAnimationFrame(() => {
          focusCardDom(nextNode.id);
        });
      }
    },
    [onDeleteNode, onSelectNode, focusCardDom],
  );

  useEffect(() => {
    if (graph.nodes.length === 0 && dotRoamActive) {
      setDotRoamActive(false);
    }
  }, [graph.nodes.length, dotRoamActive]);

  const handleToggleDotRoam = useCallback(() => {
    const visibleNodes = postCollapseProjection.graph.nodes;
    if (visibleNodes.length === 0) return;
    playUiSound('pill');
    setDotRoamActive((prev) => {
      const next = !prev;
      if (next) {
        onTourUserPan?.();
        const activeId = selectedNodeId ?? focusedNodeId;
        const anchorNode =
          (activeId ? visibleNodes.find((n) => n.id === activeId) : undefined) ??
          visibleNodes.find((n) => !n.parent_id) ??
          visibleNodes[0];
        if (anchorNode) {
          if (selectedNodeId !== anchorNode.id) {
            onSelectNode(anchorNode);
          }
          handleHoverEnter(anchorNode.id);
          pendingFocusDomIdRef.current = anchorNode.id;
          requestAnimationFrame(() => {
            if (!focusCardDom(anchorNode.id)) {
              const activeEl = document.activeElement;
              if (activeEl instanceof HTMLElement && activeEl !== document.body) {
                activeEl.blur();
              }
            }
          });
        }
      }
      return next;
    });
  }, [
    postCollapseProjection.graph.nodes,
    onTourUserPan,
    selectedNodeId,
    focusedNodeId,
    onSelectNode,
    handleHoverEnter,
    focusCardDom,
  ]);

  const handleDotRoamArriveNode = useCallback(
    (nodeId: string) => {
      const targetNode = postCollapseProjection.graph.nodes.find((n) => n.id === nodeId);
      if (!targetNode) return;
      onSelectNode(targetNode);
      handleHoverEnter(targetNode.id);
      focusCardDom(targetNode.id);
    },
    [postCollapseProjection.graph.nodes, onSelectNode, handleHoverEnter, focusCardDom],
  );

  const handlePortalJumpToNode = useCallback(
    (targetNode: ThinkingNode) => {
      onTourUserPan?.();
      onSelectNode(targetNode);
      handleHoverEnter(targetNode.id);
      pendingFocusDomIdRef.current = targetNode.id;
      requestAnimationFrame(() => {
        focusCardDom(targetNode.id);
      });
    },
    [onTourUserPan, onSelectNode, handleHoverEnter, focusCardDom],
  );

  // 思维导图空间键盘流向导航：方向键按布局方向游走、Tab 新建子卡、⌘/Ctrl+Enter 新建同级、Shift+Enter 快发散、Enter 深挖/采纳、Space 折叠/展开
  useEffect(() => {
    const visibleNodes = postCollapseProjection.graph.nodes;
    if (visibleNodes.length === 0 || wheelTargetId || manualNodeDraft) return;

    const findCardDomRect = (nodeId: string): DOMRect | null => {
      const cached = cardDomMapRef.current.get(nodeId);
      if (cached && cached.isConnected) {
        return cached.getBoundingClientRect();
      }
      const wrap = canvasWrapRef.current;
      if (!wrap) return null;
      const shells = wrap.querySelectorAll<HTMLElement>('.tg-card-shell[data-node-id]');
      for (const shell of shells) {
        if (shell.dataset.nodeId === nodeId) {
          return shell.getBoundingClientRect();
        }
      }
      return null;
    };

    const ensureCardVisible = (nodeId: string) => {
      const wrap = canvasWrapRef.current;
      const cardRect = findCardDomRect(nodeId);
      if (!wrap || !cardRect) {
        setFocusNodeRequest((prev) => ({ nodeId, nonce: (prev?.nonce ?? 0) + 1 }));
        return;
      }
      const wrapRect = wrap.getBoundingClientRect();
      const margin = 28;
      const clipped =
        cardRect.left < wrapRect.left + margin ||
        cardRect.right > wrapRect.right - margin ||
        cardRect.top < wrapRect.top + margin ||
        cardRect.bottom > wrapRect.bottom - margin;
      if (clipped) {
        setFocusNodeRequest((prev) => ({ nodeId, nonce: (prev?.nonce ?? 0) + 1 }));
      }
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isImeKeyEvent(event)) return;
      if (document.querySelector('dialog[open], [role="dialog"]')) return;

      // ⌘/Ctrl + Shift + E：即使光标在写作输入框内也可一键启停光点漫游（避免与顶部知识谱系 ⌘/Ctrl+Shift+G 冲突）
      if (
        !event.repeat &&
        isPrimaryModifierKey(event) &&
        event.shiftKey &&
        event.key.toLowerCase() === 'e'
      ) {
        event.preventDefault();
        handleToggleDotRoam();
        return;
      }

      const target = event.target;
      if (target instanceof HTMLElement) {
        const tag = target.tagName;
        if (
          tag === 'INPUT' ||
          tag === 'TEXTAREA' ||
          tag === 'SELECT' ||
          tag === 'MATH-FIELD' ||
          target.isContentEditable ||
          Boolean(target.closest('math-field, .tg-ref-reader-drawer, .tg-qa-panel, .tg-tour-hud'))
        ) {
          return;
        }
      }
      const activeSel = window.getSelection();
      if (
        activeSel &&
        !activeSel.isCollapsed &&
        activeSel.anchorNode &&
        (activeSel.anchorNode instanceof Element
          ? activeSel.anchorNode
          : activeSel.anchorNode.parentElement
        )?.closest('.tg-ref-reader-drawer')
      ) {
        return;
      }

      if (
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey &&
        !event.shiftKey &&
        event.key.toLowerCase() === 'g'
      ) {
        event.preventDefault();
        handleToggleDotRoam();
        return;
      }

      if (
        isPrimaryModifierKey(event) &&
        !event.shiftKey &&
        event.key.toLowerCase() === 'f' &&
        graph.nodes.length > 0
      ) {
        event.preventDefault();
        setNavOpen(true);
        requestAnimationFrame(() => {
          paneRef.current
            ?.querySelector<HTMLInputElement>('[data-testid="tg-cognitive-nav"] input')
            ?.focus();
        });
        return;
      }

      if (
        isPrimaryModifierKey(event) &&
        event.shiftKey &&
        event.key.toLowerCase() === 'l' &&
        onResetAllPins
      ) {
        event.preventDefault();
        handleAutoArrange();
        return;
      }

      if (event.key === 'Escape' && !event.metaKey && !event.ctrlKey && !event.altKey) {
        if (hasActiveEscapeLayer() || document.querySelector('.tg-ref-reader-drawer')) return;
        if (dotRoamActive) {
          event.preventDefault();
          playUiSound('pill');
          setDotRoamActive(false);
          return;
        }
        if (navOpen) {
          event.preventDefault();
          clearAndCloseNav();
          return;
        }
        if (focusedNodeId && onExitFocusNode) {
          event.preventDefault();
          onExitFocusNode();
          return;
        }
        if (selectedNodeId && onClearSelection) {
          event.preventDefault();
          onClearSelection();
          return;
        }
      }

      const activeId = selectedNodeId ?? focusedNodeId;
      const activeNode = activeId
        ? visibleNodes.find((n) => n.id === activeId) ?? null
        : null;

      if (!activeNode) {
        if (
          !dotRoamActive &&
          isArrowDirectionKey(event.key) &&
          !event.metaKey &&
          !event.ctrlKey &&
          !event.altKey &&
          !event.shiftKey &&
          (document.activeElement === document.body ||
            paneRef.current?.contains(document.activeElement))
        ) {
          const firstRoot = visibleNodes.find((n) => !n.parent_id) ?? visibleNodes[0];
          if (firstRoot) {
            event.preventDefault();
            onSelectNode(firstRoot);
            focusCardDom(firstRoot.id);
            ensureCardVisible(firstRoot.id);
          }
        }
        return;
      }

      const activePortSide: OutgoingPortSide =
        radialOrientationByNode.get(activeNode.id) ??
        (layoutMode === 'horizontal' ? 'right' : 'bottom');

      // 0) Alt + 逆流方向键（按当前节点出流端口的反向键，覆盖横向/纵向/放射四扇区）：快速折叠当前子树，若自身无展开子树则回退并收拢父节点
      if (
        !dotRoamActive &&
        event.altKey &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.shiftKey &&
        Boolean(onToggleCollapse) &&
        event.key === inflowArrowForPort(activePortSide)
      ) {
        if (
          (childrenCountByNode.get(activeNode.id) ?? 0) > 0 &&
          !effectiveCollapsed.has(activeNode.id)
        ) {
          event.preventDefault();
          handleToggleCollapseWithFocus(activeNode.id);
          return;
        }
        if (activeNode.parent_id) {
          const parentNode = visibleNodes.find((n) => n.id === activeNode.parent_id);
          if (parentNode) {
            event.preventDefault();
            onSelectNode(parentNode);
            focusCardDom(parentNode.id);
            ensureCardVisible(parentNode.id);
            if (!effectiveCollapsed.has(parentNode.id)) {
              handleToggleCollapseWithFocus(parentNode.id);
            }
            return;
          }
        }
      }

      // 1) 方向键：按当前布局方向（横向左→右 / 纵向上→下 / 放射扇区）游走，折叠节点沿出流方向先展开子树（光点漫游开启时交由 DotRoamOverlay 连续操控）
      if (
        !dotRoamActive &&
        isArrowDirectionKey(event.key) &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey &&
        !event.shiftKey
      ) {
        const isOutflowExpand =
          event.key === outflowArrowForPort(activePortSide) &&
          effectiveCollapsed.has(activeNode.id) &&
          (childrenCountByNode.get(activeNode.id) ?? 0) > 0 &&
          Boolean(onToggleCollapse);
        if (isOutflowExpand) {
          event.preventDefault();
          handleToggleCollapseWithFocus(activeNode.id);
          return;
        }
        const nextId = resolveSpatialNeighbor(
          postCollapseProjection.graph,
          targetPositions,
          activeNode.id,
          event.key,
          layoutMode,
          measuredSizes,
        );
        if (nextId) {
          const nextNode = visibleNodes.find((n) => n.id === nextId);
          if (nextNode) {
            event.preventDefault();
            onSelectNode(nextNode);
            focusCardDom(nextNode.id);
            ensureCardVisible(nextNode.id);
          }
        }
        return;
      }

      const onInteractiveChrome =
        target instanceof HTMLElement &&
        Boolean(
          target.closest(
            'button, a, summary, .tg-top-chrome, .floating-editor-pod, .floating-judgment-dock',
          ),
        );

      // 2) Tab（仅在显式选中画布节点且焦点不在按钮/工具栏时拦截）：直接从出流端口新建子节点
      if (
        event.key === 'Tab' &&
        !event.shiftKey &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey &&
        selectedNodeId === activeNode.id &&
        !onInteractiveChrome &&
        activeNode.kind !== 'ghost_question' &&
        activeNode.stage !== 'candidate' &&
        onAddManualNode
      ) {
        event.preventDefault();
        const cardRect = findCardDomRect(activeNode.id);
        const paneRect = paneRef.current?.getBoundingClientRect();
        const portSide: OutgoingPortSide =
          layoutMode === 'horizontal'
            ? 'right'
            : layoutMode === 'radial'
              ? (() => {
                  if (!activeNode.parent_id) return 'right';
                  const curPos = targetPositions[activeNode.id];
                  const parPos = targetPositions[activeNode.parent_id];
                  if (!curPos || !parPos) return 'bottom';
                  const dx = curPos.x - parPos.x;
                  const dy = curPos.y - parPos.y;
                  if (Math.abs(dx) > Math.abs(dy)) return dx >= 0 ? 'right' : 'left';
                  return dy < 0 ? 'top' : 'bottom';
                })()
              : 'bottom';
        const anchorPt: Point2D = cardRect
          ? portSide === 'right'
            ? { x: cardRect.right + 8, y: cardRect.top + cardRect.height / 2 }
            : portSide === 'left'
              ? { x: cardRect.left - 8, y: cardRect.top + cardRect.height / 2 }
              : portSide === 'top'
                ? { x: cardRect.left + cardRect.width / 2, y: cardRect.top - 8 }
                : { x: cardRect.left + cardRect.width / 2, y: cardRect.bottom + 8 }
          : {
              x: (paneRect?.left ?? 0) + (paneRect?.width ?? 720) * 0.5,
              y: (paneRect?.top ?? 0) + (paneRect?.height ?? 480) * 0.45,
            };
        handleQuickAddChildAtPort(activeNode, anchorPt);
        return;
      }

      // 3) ⌘/Ctrl + Enter：新建同级兄弟节点（根节点则新建并列核心议题）
      if (
        event.key === 'Enter' &&
        (event.metaKey || event.ctrlKey) &&
        !event.shiftKey &&
        !event.altKey &&
        activeNode.kind !== 'ghost_question' &&
        activeNode.stage !== 'candidate' &&
        onAddManualNode
      ) {
        event.preventDefault();
        cancelWheelHold();
        const parentNode = activeNode.parent_id
          ? graph.nodes.find((n) => n.id === activeNode.parent_id) ?? null
          : null;
        const cardRect = findCardDomRect(activeNode.id);
        const paneRect = paneRef.current?.getBoundingClientRect();
        const anchorX =
          cardRect && paneRect
            ? (layoutMode === 'horizontal'
                ? cardRect.left + cardRect.width / 2
                : cardRect.right + 12) - paneRect.left
            : (paneRect?.width ?? 720) * 0.5;
        const anchorY =
          cardRect && paneRect
            ? (layoutMode === 'horizontal'
                ? cardRect.bottom + 12
                : cardRect.top + cardRect.height / 2) - paneRect.top
            : (paneRect?.height ?? 480) * 0.45;
        setManualNodeDraft({
          parentNode,
          anchorX,
          anchorY,
          initialKind: parentNode ? activeNode.kind : 'issue',
        });
        return;
      }

      // 4) Shift + Enter：对当前选中节点一键触发 AI 快发散
      if (
        event.key === 'Enter' &&
        event.shiftKey &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey &&
        activeNode.kind !== 'ghost_question' &&
        activeNode.stage !== 'candidate' &&
        onQuickDiverge
      ) {
        event.preventDefault();
        const defaultMode: DivergeMode =
          activeNode.kind === 'option'
            ? 'challenge'
            : activeNode.kind === 'action'
              ? 'actionize'
              : 'drill_down';
        onQuickDiverge(activeNode, defaultMode);
        return;
      }

      if (onInteractiveChrome) return;

      // 5) Enter：进入节点局部聚焦发散 / 采纳候选卡 / 飞入虚线追问卡
      if (
        event.key === 'Enter' &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.shiftKey &&
        !event.altKey
      ) {
        event.preventDefault();
        if (activeNode.kind === 'ghost_question') {
          const rect =
            findCardDomRect(activeNode.id) ??
            new DOMRect(window.innerWidth * 0.5, window.innerHeight * 0.4, 240, 80);
          onAcceptGhost(activeNode, rect);
          return;
        }
        if (activeNode.stage === 'candidate') {
          onAdoptCandidate?.(activeNode, false);
          return;
        }
        onFocusDiverge?.(activeNode);
        return;
      }

      // 6) Space：有子节点时切换折叠/展开子树，叶子节点切换完整/缩略全文
      if (
        event.key === ' ' &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.shiftKey &&
        !event.altKey
      ) {
        event.preventDefault();
        if ((childrenCountByNode.get(activeNode.id) ?? 0) > 0 && onToggleCollapse) {
          handleToggleCollapseWithFocus(activeNode.id);
        } else {
          handleToggleExpandNode(activeNode.id);
        }
        return;
      }

      // 7) Delete / Backspace：移除当前显式选中的节点或忽略候选卡，并平滑把选中焦点移交相邻兄弟或父节点
      if (
        (event.key === 'Backspace' || event.key === 'Delete') &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.shiftKey &&
        !event.altKey &&
        selectedNodeId === activeNode.id
      ) {
        event.preventDefault();
        if (activeNode.stage === 'candidate') {
          const nextSelectedId = resolveSelectionAfterDelete(
            postCollapseProjection.graph,
            targetPositions,
            activeNode.id,
            layoutMode,
            false,
            measuredSizes,
          );
          const nextNode = nextSelectedId
            ? visibleNodes.find((n) => n.id === nextSelectedId) ?? null
            : null;
          onDismissCandidate?.(activeNode.id);
          if (nextNode) {
            pendingFocusDomIdRef.current = nextNode.id;
            onSelectNode(nextNode);
            ensureCardVisible(nextNode.id);
          }
        } else if (onDeleteNode) {
          handleDeleteNodeWithFocus(activeNode.id, { cascade: false, fromWheel: false });
        }
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    postCollapseProjection.graph,
    wheelTargetId,
    manualNodeDraft,
    focusedNodeId,
    selectedNodeId,
    onExitFocusNode,
    onClearSelection,
    clearAndCloseNav,
    onSelectNode,
    layoutMode,
    radialOrientationByNode,
    effectiveCollapsed,
    childrenCountByNode,
    onToggleCollapse,
    handleToggleCollapseWithFocus,
    targetPositions,
    measuredSizes,
    onAddManualNode,
    handleQuickAddChildAtPort,
    graph.nodes,
    cancelWheelHold,
    onQuickDiverge,
    onAcceptGhost,
    onAdoptCandidate,
    onFocusDiverge,
    handleToggleExpandNode,
    onDismissCandidate,
    onDeleteNode,
    handleDeleteNodeWithFocus,
    focusCardDom,
    onResetAllPins,
    handleAutoArrange,
    dotRoamActive,
    handleToggleDotRoam,
  ]);

  const judgmentBranchProj = useMemo(
    () => computeJudgmentBranchProjection(visibleGraph, weighedOptionNodeIds),
    [visibleGraph, weighedOptionNodeIds],
  );

  const spineFocusProj = useMemo(
    () => (spineFocusOn ? computeSpineFocusProjection(visibleGraph) : null),
    [spineFocusOn, visibleGraph],
  );

  // Stage 1：构建节点业务载荷字典（与 springPositions / targetPositions / measuredSizes 完全隔离，逐节点浅比较复用引用）
  const nodeDataMap = useMemo<ReadonlyMap<string, ThinkingCardNodeData>>(() => {
    const prevMap = prevNodeDataRef.current;
    const nextMap = new Map<string, ThinkingCardNodeData>();
    const quickAddHandler = onAddManualNode ? handleQuickAddChildAtPort : undefined;
    const collapseHandler = onToggleCollapse ? handleToggleCollapseWithFocus : undefined;
    const deleteHandler = onDeleteNode ? handleDeleteNodeWithFocus : undefined;

    for (const node of visibleGraph.nodes) {
      const portSide: OutgoingPortSide =
        radialOrientationByNode.get(node.id) ??
        (layoutMode === 'horizontal' ? 'right' : 'bottom');
      const candidateData: ThinkingCardNodeData = {
        node,
        layoutMode,
        lodLevel,
        isPinned: Boolean(pinnedPositions[node.id]),
        isHovered: hoveredNodeId === node.id,
        isSelected: selectedNodeId === node.id,
        isFocused: focusedNodeId === node.id,
        portSide,
        isExpanded: expandedNodeIds.has(node.id),
        isFoldingOut: foldingAncestorByNode.has(node.id),
        isGeneratingTarget: activeGeneratingNodeId === node.id,
        isWheelTarget: wheelTargetId === node.id,
        isCursorLinked:
          cursorMatchedNodeId === node.id || Boolean(highlightedNodeIds?.has(node.id)),
        isPreviewDimmed: Boolean(canvasMask.archiveDimmedIds.has(node.id)),
        isPreviewTarget: Boolean(canvasMask.archiveTargetIds.has(node.id)),
        isFilterDimmed: Boolean(canvasMask.filterDimmedIds.has(node.id)),
        isFilterTarget: Boolean(canvasMask.filterTargetIds.has(node.id)),
        isDeletePreview: deletePreviewIds.has(node.id),
        isDeleteBranchPreview: deleteBranchPreviewIds.has(node.id),
        isPromotePreview: promotePreviewIds.has(node.id),
        isWeighedSelected: Boolean(weighedOptionNodeIds?.has(node.id)),
        isWeighedUnselected: judgmentBranchProj.unselectedBranchNodeIds.has(node.id),
        isUnselectedOptionRoot: judgmentBranchProj.unselectedOptionRootIds.has(node.id),
        weighableOptionCount: judgmentBranchProj.weighableIssueOptionCounts.get(node.id) ?? 0,
        isIssueDecided: judgmentBranchProj.decidedIssueIds.has(node.id),
        hasBodyConclusion: judgmentBranchProj.concludedIssueIds.has(node.id),
        isSpineCard: isJudgmentSpineKind(node.kind),
        isSpineSupportMuted: Boolean(spineFocusProj?.supportMutedNodeIds.has(node.id)),
        isExternalReference: isExternalReferenceNode(node),
        isGhostSeeded: seededGhostNodeIds.has(node.id),
        isTourFocus: Boolean(tourHighlightedNodeIds?.has(node.id)),
        isPeekTarget: peekNodeId === node.id,
        branchDiff: branchDiffByNodeId?.get(node.id),
        hasVerifiedEvidence: verifiedNodeIds.has(node.id),
        formulaEquivalence: formulaEquivalenceMap[node.id],
        hasChildren: (childrenCountByNode.get(node.id) ?? 0) > 0,
        isCollapsed: effectiveCollapsed.has(node.id),
        hiddenChildCount: hiddenDescendantCount[node.id] ?? 0,
        attachedRefs: refsByNode.get(node.id) ?? EMPTY_NODE_REFS,
        reducedMotion,
        active: windowActive,
        sidecarHints: hintsByNode.get(node.id) ?? EMPTY_RAG_HINTS,
        onHoverNode: handleHoverEnter,
        onHoverLeaveNode: handleHoverLeave,
        onSelectNode,
        onEditNode,
        onUnlockPin,
        onAcceptGhost,
        onFocusDiverge,
        onOpenReference,
        onNavigateBoardPortal,
        onToggleCollapse: collapseHandler,
        onQuickAddChild: quickAddHandler,
        onOpenActionWheel: handleOpenActionWheel,
        onStartWheelHold: handleStartWheelHold,
        onAdoptCandidate,
        onCandidateAction,
        onWeighIssue,
        canPreferOption: Boolean(onPreferOption),
        canInsertToBody: Boolean(onInsertNodeToBody),
        onDismissCandidate,
        onDeleteNode: deleteHandler,
        onToggleExpand: handleToggleExpandNode,
        onRegisterCardDom: handleRegisterCardDom,
        renderSidecarBadge,
        renderPluginFooterSlot,
        hideEmojiIcons,
      };
      const prev = prevMap.get(node.id);
      if (prev && shallowEqualRecord(prev, candidateData)) {
        nextMap.set(node.id, prev);
      } else {
        nextMap.set(node.id, candidateData);
      }
    }
    prevNodeDataRef.current = nextMap;
    return nextMap;
  }, [
    visibleGraph.nodes,
    layoutMode,
    lodLevel,
    pinnedPositions,
    hoveredNodeId,
    selectedNodeId,
    focusedNodeId,
    expandedNodeIds,
    foldingAncestorByNode,
    activeGeneratingNodeId,
    wheelTargetId,
    cursorMatchedNodeId,
    highlightedNodeIds,
    canvasMask,
    deletePreviewIds,
    deleteBranchPreviewIds,
    promotePreviewIds,
    weighedOptionNodeIds,
    seededGhostNodeIds,
    verifiedNodeIds,
    formulaEquivalenceMap,
    childrenCountByNode,
    effectiveCollapsed,
    hiddenDescendantCount,
    refsByNode,
    reducedMotion,
    windowActive,
    hintsByNode,
    handleHoverEnter,
    handleHoverLeave,
    onSelectNode,
    onEditNode,
    onUnlockPin,
    onAcceptGhost,
    onFocusDiverge,
    tourHighlightedNodeIds,
    peekNodeId,
    branchDiffByNodeId,
    onOpenReference,
    onNavigateBoardPortal,
    onToggleCollapse,
    handleToggleCollapseWithFocus,
    onAddManualNode,
    handleQuickAddChildAtPort,
    handleOpenActionWheel,
    handleStartWheelHold,
    onAdoptCandidate,
    onCandidateAction,
    onWeighIssue,
    onPreferOption,
    judgmentBranchProj,
    spineFocusProj,
    onInsertNodeToBody,
    onDismissCandidate,
    onDeleteNode,
    handleDeleteNodeWithFocus,
    handleToggleExpandNode,
    handleRegisterCardDom,
    radialOrientationByNode,
    renderSidecarBadge,
    renderPluginFooterSlot,
    hideEmojiIcons,
  ]);

  // Stage 2：轻量组合坐标与节点对象，对静止且 data 未变的卡片直接复用上一帧 ThinkingFlowNode 引用（命中 React.memo 100%）
  const flowNodes = useMemo<ThinkingFlowNode[]>(() => {
    const prevNodes = prevFlowNodesRef.current;
    const nextNodes = new Map<string, ThinkingFlowNode>();
    const list = visibleGraph.nodes.map((node) => {
      const isFolding = foldingAncestorByNode.has(node.id);
      const pos =
        (!isFolding ? pinnedPositions[node.id] : undefined) ??
        springPositions[node.id] ??
        targetPositions[node.id] ??
        ZERO_POINT;
      const measured = measuredSizes[node.id] ?? DEFAULT_MEASURED_SIZE;
      const data = nodeDataMap.get(node.id)!;
      const prev = prevNodes.get(node.id);
      if (
        prev &&
        prev.data === data &&
        prev.measured === measured &&
        prev.selected === data.isSelected &&
        prev.position.x === pos.x &&
        prev.position.y === pos.y
      ) {
        nextNodes.set(node.id, prev);
        return prev;
      }
      const created: ThinkingFlowNode = {
        id: node.id,
        type: 'thinkingCard',
        position: pos,
        initialWidth: CARD_WIDTH,
        measured,
        selected: data.isSelected,
        draggable: !isFolding,
        data,
      };
      nextNodes.set(node.id, created);
      return created;
    });
    prevFlowNodesRef.current = nextNodes;
    return list;
  }, [
    visibleGraph.nodes,
    nodeDataMap,
    foldingAncestorByNode,
    pinnedPositions,
    springPositions,
    targetPositions,
    measuredSizes,
  ]);

  const edgeAnchorMap = useMemo(
    () =>
      computeDistributedEdgeAnchors(
        postCollapseProjection.graph.nodes,
        postCollapseProjection.graph.edges,
        targetPositions,
        measuredSizes,
        layoutMode,
      ),
    [
      postCollapseProjection.graph.nodes,
      postCollapseProjection.graph.edges,
      targetPositions,
      measuredSizes,
      layoutMode,
    ],
  );

  const flowEdges = useMemo<ThinkingFlowEdge[]>(() => {
    const prevEdges = prevFlowEdgesRef.current;
    const nextEdges = new Map<string, ThinkingFlowEdge>();
    const nodeById = new Map(visibleGraph.nodes.map((n) => [n.id, n]));
    const list = visibleGraph.edges
      .filter((edge) => {
        const targetNode = nodeById.get(edge.to);
        if (!nodeById.has(edge.from) || !targetNode) return false;
        if (
          edge.edge_kind !== 'reference_link' &&
          edge.from !== targetNode.parent_id
        ) {
          return false;
        }
        return true;
      })
      .map((edge) => {
        const sourceNode = nodeById.get(edge.from);
        const targetNode = nodeById.get(edge.to);
        const targetKind = targetNode?.kind ?? 'issue';
        const isSpineEdge =
          edge.edge_kind !== 'reference_link' &&
          Boolean(sourceNode && isJudgmentSpineKind(sourceNode.kind)) &&
          isJudgmentSpineKind(targetKind);
        const isFoldingOut =
          foldingAncestorByNode.has(edge.from) || foldingAncestorByNode.has(edge.to);
        const distributed = isFoldingOut ? undefined : edgeAnchorMap.get(edge.id);
        const candidateEdgeData: ThinkingEdgeData = {
          relation: edge.relation,
          isGhost: targetKind === 'ghost_question',
          isCandidate: targetNode?.stage === 'candidate',
          edgeKind: edge.edge_kind,
          isSpineEdge,
          isChosenPath: judgmentBranchProj.selectedPathEdgeIds.has(edge.id),
          isUnselectedBranch: judgmentBranchProj.unselectedBranchEdgeIds.has(edge.id),
          isSupportMuted: Boolean(spineFocusProj?.supportMutedEdgeIds.has(edge.id)),
          targetKind,
          layoutMode,
          sourceOffsetX: distributed?.source.offsetX,
          sourceOffsetY: distributed?.source.offsetY,
          targetOffsetX: distributed?.target.offsetX,
          targetOffsetY: distributed?.target.offsetY,
          sourceSide: distributed?.source.side,
          targetSide: distributed?.target.side,
          bowApex: distributed?.bowApex,
          isHighlighted:
            Boolean(lineageSpotlight?.edgeIds.has(edge.id)) ||
            hoveredNodeId === edge.from ||
            hoveredNodeId === edge.to ||
            selectedNodeId === edge.from ||
            selectedNodeId === edge.to ||
            focusedNodeId === edge.from ||
            focusedNodeId === edge.to ||
            cursorMatchedNodeId === edge.to || Boolean(highlightedNodeIds?.has(edge.to)),
          isStreamingTarget: Boolean(
            activeGeneratingNodeId &&
              (activeGeneratingNodeId === edge.from || activeGeneratingNodeId === edge.to),
          ),
          isPreviewDimmed: Boolean(
            canvasMask.archiveDimmedIds.has(edge.from) ||
              canvasMask.archiveDimmedIds.has(edge.to),
          ),
          isFilterDimmed: Boolean(
            canvasMask.filterDimmedIds.has(edge.from) ||
              canvasMask.filterDimmedIds.has(edge.to),
          ),
          isFoldingOut,
          bornAt: edge.bornAt,
          reducedMotion,
          active: windowActive,
        };
        const prev = prevEdges.get(edge.id);
        if (
          prev &&
          prev.source === edge.from &&
          prev.target === edge.to &&
          prev.data &&
          shallowEqualRecord(prev.data, candidateEdgeData)
        ) {
          nextEdges.set(edge.id, prev);
          return prev;
        }
        const created: ThinkingFlowEdge = {
          id: edge.id,
          source: edge.from,
          target: edge.to,
          type: 'thinkingEdge',
          data: candidateEdgeData,
        };
        nextEdges.set(edge.id, created);
        return created;
      });
    prevFlowEdgesRef.current = nextEdges;
    return list;
  }, [
    visibleGraph.edges,
    visibleGraph.nodes,
    foldingAncestorByNode,
    edgeAnchorMap,
    layoutMode,
    hoveredNodeId,
    selectedNodeId,
    focusedNodeId,
    activeGeneratingNodeId,
    cursorMatchedNodeId,
    highlightedNodeIds,
    lineageSpotlight,
    canvasMask,
    judgmentBranchProj,
    spineFocusProj,
    reducedMotion,
    windowActive,
  ]);

  useEffect(() => {
    if (manualNodeDraft) return;
    const targetId = pendingFocusDomIdRef.current;
    if (!targetId) return;
    if (focusCardDom(targetId)) {
      pendingFocusDomIdRef.current = null;
      return;
    }
    const raf = requestAnimationFrame(() => {
      if (pendingFocusDomIdRef.current === targetId && focusCardDom(targetId)) {
        pendingFocusDomIdRef.current = null;
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [flowNodes, manualNodeDraft, selectedNodeId, focusCardDom]);

  const handleNodesChange = useCallback<OnNodesChange<ThinkingFlowNode>>(
    (changes) => {
      let hasDimChange = false;
      for (const change of changes) {
        if (change.type === 'dimensions') {
          hasDimChange = true;
        } else if (change.type === 'position' && change.position && change.dragging) {
          onPinPosition(change.id, change.position);
        }
      }
      if (hasDimChange) {
        setMeasuredSizes((prev) => {
          let changed = false;
          const merged = { ...prev };
          for (const change of changes) {
            if (
              change.type === 'dimensions' &&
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

  const handleNodeDrag = useCallback<OnNodeDrag<ThinkingFlowNode>>(() => {
    // 拖拽中实时坐标已由 handleNodesChange 统一写入，此处不再每像素二次触发状态更新
  }, []);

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
    handleHoverEnter(firstNodeId);
    setFocusNodeRequest((prev) => ({
      nodeId: firstNodeId,
      nonce: (prev?.nonce ?? 0) + 1,
    }));
  }, [hintsByNode, handleHoverEnter]);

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
          effectDesc: '解除手动坐标锁定，让当前卡片恢复随图谱自动重排',
          icon: '○',
          colorVar: '--tg-action',
        }
      : {
          id: 'inspect_pin',
          label: '锁定位置',
          shortHint: '锁定',
          effectDesc: '将当前卡片锚定在此坐标，后续新增节点重排时保持不动',
          icon: '◉',
          colorVar: '--tg-action',
        };
    const collapseSub: WheelSubActionDescriptor | null = canToggleKids
      ? isCollapsed
        ? {
            id: 'inspect_collapse',
            label: '展开子树',
            shortHint: '展开',
            effectDesc: '展开当前卡片下已折叠隐藏的全部子孙分支',
            icon: '▸',
            colorVar: '--tg-action',
          }
        : {
            id: 'inspect_collapse',
            label: '折叠子树',
            shortHint: '折叠',
            effectDesc: '暂时收起下游子孙卡片，在当前卡右上角保留折叠计数徽标',
            icon: '▾',
            colorVar: '--tg-action',
          }
      : null;
    const openRefSub: WheelSubActionDescriptor | null = canOpenRef
      ? {
          id: 'inspect_open_ref',
          label: '查看原文',
          shortHint: '原文',
          effectDesc: '打开侧边文献原文阅读器，定位到高亮出处并可划词深挖',
          icon: '§',
          colorVar: '--tg-source',
        }
      : null;
    const insertBodySub: WheelSubActionDescriptor | null =
      target?.kind === 'action' && onInsertNodeToBody
        ? {
            id: 'inspect_insert_body',
            label: '写入正文',
            shortHint: '入正文',
            effectDesc: '将此行动卡片按待办项格式插入正文草稿（支持一键撤销）',
            icon: '✎',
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
            effectDesc: isTargetOptionPreferred
              ? '取消此方案在当前议题中的主选倾向标记'
              : '将此方案标为当前议题的主选倾向，同步进入方案权衡对比',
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
            effectDesc: '打开四档软概率拍板条，记录你对该议题各备选方案的倾向把握度',
            icon: '≡',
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
        effectDesc: insertBodySub.effectDesc,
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
        effectDesc: preferOptionSub.effectDesc,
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
        effectDesc: weighIssueSub.effectDesc,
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
        effectDesc: '打开侧边文献原文阅读器，定位到高亮出处并可划词深挖',
        icon: '§',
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
            effectDesc: '展开当前卡片下已折叠隐藏的全部子孙分支',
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
            effectDesc: '暂时收起下游子孙卡片，在当前卡右上角保留折叠计数徽标',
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
            effectDesc: '解除手动坐标锁定，让当前卡片恢复随图谱自动重排',
            icon: '○',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          }
        : {
            id: 'inspect',
            label: '锁定位置',
            shortHint: '锁定',
            effectDesc: '将当前卡片锚定在此坐标，后续新增节点重排时保持不动',
            icon: '◉',
            angleDeg: -162,
            colorVar: '--tg-action',
            innerBehavior: inspectChildren ? 'default_or_sub' : 'direct',
            children: inspectChildren,
          };
    }

    const divergeChildren: WheelSubActionDescriptor[] | undefined =
      onQuickDiverge || onFocusDiverge || onAskNode
        ? [
            ...(onQuickDiverge || onFocusDiverge
              ? resolveWheelDivergePresets(target?.kind).map((preset) => ({
                  id: preset.id,
                  label: preset.label,
                  shortHint: preset.shortHint,
                  effectDesc: preset.effectDesc,
                  icon: preset.icon,
                  colorVar: preset.colorVar,
                  disabled: !onQuickDiverge && !onFocusDiverge,
                }))
              : []),
            ...(onAskNode
              ? [
                  {
                    id: 'diverge_ask' as const,
                    label: '卡片提问',
                    shortHint: '提问',
                    effectDesc: '打开纯对话面板，结合全文脉络围绕此卡向 AI 提问（不改任何卡片）',
                    icon: '?',
                    colorVar: '--tg-fact',
                  },
                ]
              : []),
          ]
        : undefined;

    const referenceChildren: WheelSubActionDescriptor[] | undefined =
      onAttachReference && canOpenRef
        ? [
            {
              id: 'ref_attach',
              label: '新增挂载',
              shortHint: '挂载',
              effectDesc: '为当前卡片额外关联一份本地文件、文本摘录或资料库文档',
              icon: '+',
              colorVar: '--tg-source',
            },
            {
              id: 'ref_open',
              label: '阅读文献',
              shortHint: '阅读',
              effectDesc: '打开侧边文献原文阅读器，查看高亮出处并可划词新建子源节点',
              icon: '§',
              colorVar: '--tg-action',
            },
          ]
        : undefined;

    const addChildren: WheelSubActionDescriptor[] | undefined = onAddManualNode
      ? resolveWheelAddNodePresets(target?.kind).presets.map((preset) => ({
          id: preset.id,
          label: preset.label,
          shortHint: preset.shortHint,
          effectDesc: preset.effectDesc,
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
              effectDesc: `仅移除当前卡片，其下游 ${solidDescCount} 张子卡自动上移衔接至原父节点（可撤销）`,
              icon: '↑',
              colorVar: '--tg-con',
            },
            {
              id: 'delete_branch',
              label: '删整分支',
              caption: `含 ${solidDescCount} 子`,
              shortHint: `删含${solidDescCount}子`,
              effectDesc: `连同当前卡片与下游全部 ${solidDescCount} 张子卡整支删除（支持底部一键撤销）`,
              icon: '✕',
              colorVar: '--tg-danger',
            },
          ]
        : undefined;

    const rawSlices: WheelActionDescriptor[] = [
      {
        id: 'diverge',
        label: 'AI 发散',
        shortHint: '发散',
        effectDesc: '打开局部聚焦舱输入追问并生成候选子卡；向外滑选可直接一键发散或提问',
        icon: '↗',
        angleDeg: -90,
        colorVar: '--tg-issue',
        disabled: !onFocusDiverge && !onQuickDiverge && !onAskNode,
        innerBehavior: divergeChildren ? 'default_or_sub' : 'direct',
        children: divergeChildren,
      },
      {
        id: 'reference',
        label: '挂载文献',
        shortHint: '文献',
        effectDesc: canOpenRef
          ? '为当前卡片挂载新文献；向外滑选可直接阅读已挂载原文'
          : '上传本地文档、粘贴文本或关联资料库文件，作为当前分支开卷深挖依据',
        icon: '§',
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
        effectDesc: '在当前卡片下方手动新建一张子卡片；向外滑选可预设具体卡片类型',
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
        effectDesc:
          solidDescCount > 0
            ? `该节点下有 ${solidDescCount} 张子卡，请向外滑选「仅删此卡」或「删整分支」防误删`
            : '删除当前卡片，不改动原文正文（支持底部横幅一键撤销）',
        icon: '×',
        angleDeg: 126,
        colorVar: '--tg-danger',
        disabled: !onDeleteNode,
        innerBehavior: solidDescCount > 0 ? 'require_sub' : 'direct',
        children: deleteChildren,
      },
      inspectSlice,
    ];
    if (!hideEmojiIcons) {
      return rawSlices;
    }
    return rawSlices.map((slice) => ({
      ...slice,
      icon: stripEmojiText(slice.icon),
      ...(slice.children
        ? {
            children: slice.children.map((sub) => ({
              ...sub,
              icon: stripEmojiText(sub.icon),
            })),
          }
        : {}),
    }));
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
    onAskNode,
    onAttachReference,
    onAddManualNode,
    onPreferOption,
    onWeighIssue,
    onInsertNodeToBody,
    onDeleteNode,
    onOpenReference,
    onNavigateBoardPortal,
    onToggleCollapse,
    hideEmojiIcons,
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
        if (subActionId === 'diverge_ask' && onAskNode) {
          onAskNode(latestNode);
          return;
        }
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
        if (onFocusDiverge) {
          onFocusDiverge(latestNode);
        } else {
          onAskNode?.(latestNode);
        }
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
          handleDeleteNodeWithFocus(latestNode.id, { cascade: true, fromWheel: true });
        } else {
          handleDeleteNodeWithFocus(latestNode.id, { cascade: false, fromWheel: true });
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
          handleToggleCollapseWithFocus(latestNode.id);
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
          handleToggleCollapseWithFocus(latestNode.id);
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
      onAskNode,
      onAttachReference,
      onPreferOption,
      onWeighIssue,
      onInsertNodeToBody,
      onDeleteNode,
      handleDeleteNodeWithFocus,
      onOpenReference,
      onToggleCollapse,
      handleToggleCollapseWithFocus,
      onUnlockPin,
      onPinPosition,
    ],
  );

  const handleWheelStateChange = useCallback((open: boolean, targetId: string | null) => {
    setWheelTargetId(open ? targetId : null);
    if (!open) setWheelPreview(null);
  }, []);

  const pinnedCount = Object.keys(pinnedPositions).length;
  const solidCount = graph.nodes.filter((n) => n.kind !== 'ghost_question').length;
  const ghostCount = graph.nodes.length - solidCount;
  const hasNodes = graph.nodes.length > 0;
  const isFlowActive = telemetry.phase === 'gating' || telemetry.phase === 'streaming';

  const sceneLabel = telemetry.topology
    ? TOPOLOGY_LABELS[telemetry.topology]
    : ENTRY_MODE_LABELS[telemetry.entryMode];
  const statusText = resolveGraphStatusText(telemetry, graph.nodes.length);

  const paneStyle = useMemo<CSSProperties | undefined>(() => {
    if (!fullScreenStage || !effectiveSafeInsets) return undefined;
    return {
      '--tg-safe-top': `${Math.max(16, Math.round(effectiveSafeInsets.top))}px`,
      '--tg-safe-right': `${Math.max(16, Math.round(effectiveSafeInsets.right))}px`,
      '--tg-safe-bottom': `${Math.max(16, Math.round(effectiveSafeInsets.bottom))}px`,
      '--tg-safe-left': `${Math.max(16, Math.round(effectiveSafeInsets.left))}px`,
    } as CSSProperties;
  }, [fullScreenStage, effectiveSafeInsets]);

  const gateMode = capabilities?.gate_mode ?? 'sglang_decisions';
  const runtimeMode = capabilities?.runtime_mode ?? 'local_sglang';
  const isHeuristicGate = gateMode === 'heuristic_only';
  const isCloudApiMode = runtimeMode === 'cloud_api';

  const isCanvasInteracting = viewportMoving || draggingId !== null || springsMoving;
  const showTelemetryRow =
    showLabTelemetry &&
    !hideTelemetryRow &&
    (hasNodes ||
      telemetry.phase !== 'idle' ||
      telemetry.gateMs !== null ||
      telemetry.tokPerSec !== null ||
      telemetry.cacheHit ||
      telemetry.profileActive ||
      telemetry.activeKb.length > 0);
  const labHasActiveFeature =
    showLabTelemetry ||
    dotRoamActive ||
    tourActive ||
    profileEnabled ||
    contextKbCount > 0;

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
        data-dot-roam={dotRoamActive ? 'true' : 'false'}
        data-interacting={isCanvasInteracting ? 'true' : 'false'}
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
              {hasNodes ? (
                <button
                  type="button"
                  className={`tg-icon-btn tg-spine-focus-btn${spineFocusOn ? ' is-active' : ''}`}
                  data-testid="tg-spine-focus-btn"
                  aria-pressed={spineFocusOn}
                  title={
                    spineFocusOn
                      ? '已聚焦判断主干（议题 → 分支 → 结论）：点击恢复显示全部支撑卡片'
                      : '只看判断主干：突出议题 → 分支 → 结论思维链，弱化周边背景事实卡'
                  }
                  onClick={() => {
                    playUiSound('pill');
                    setSpineFocusOn((prev) => !prev);
                  }}
                >
                  <span>{hideEmojiIcons ? '判断主干' : '⚖️ 判断主干'}</span>
                </button>
              ) : null}

              <div
                ref={layoutCapsule.trackRef}
                className="tg-layout-switch"
                role="group"
                aria-label="图谱生长方向"
                data-slider-ready={layoutCapsule.ready ? 'true' : 'false'}
              >
                <SlidingCapsuleThumb
                  geometry={layoutCapsule.geometry}
                  animate={layoutCapsule.animate}
                  reducedMotion={reducedMotion}
                  className="tg-layout-pill"
                />
                {LAYOUT_PILL_OPTIONS.map((opt) => {
                  const active = layoutMode === opt.key;
                  return (
                    <button
                      key={opt.key}
                      ref={(el) => layoutCapsule.setItemRef(opt.key, el)}
                      type="button"
                      className={active ? 'active' : ''}
                      aria-pressed={active}
                      title={opt.title}
                      onClick={(e) => {
                        if (!active) playUiSound('pill');
                        setLayoutMode(opt.key);
                        if (e.detail > 0 && selectedNodeId) {
                          focusCardDom(selectedNodeId);
                        }
                      }}
                    >
                      <span className="tg-layout-text">{opt.label}</span>
                    </button>
                  );
                })}
              </div>

              {headerExtraSlot}

              {hasNodes && onResetAllPins ? (
                <button
                  type="button"
                  className={`tg-icon-btn tg-arrange-btn${pinnedCount > 0 ? ' is-configured' : ''}`}
                  title={
                    pinnedCount > 0
                      ? `解除 ${pinnedCount} 张手动锚定卡片并自动整理排版（⌘/Ctrl+Shift+L）`
                      : '按当前拓扑重新对齐全部卡片并适配视野（⌘/Ctrl+Shift+L）'
                  }
                  aria-label="自动整理卡片排列顺序"
                  onClick={(e) => {
                    handleAutoArrange();
                    if (e.detail > 0 && selectedNodeId) {
                      focusCardDom(selectedNodeId);
                    }
                  }}
                >
                  <span>整理</span>
                  {pinnedCount > 0 ? (
                    <span className="tg-profile-count">{pinnedCount}</span>
                  ) : null}
                </button>
              ) : null}

              {hasNodes ? (
                <button
                  type="button"
                  className={`tg-icon-btn${navOpen || navHasFilter || lineageSpotlightOn ? ' is-configured' : ''}`}
                  data-testid="tg-open-cognitive-nav-btn"
                  title="打开图谱检索、语义筛选、因果聚光与批量收放台（⌘/Ctrl+F）"
                  aria-label="图谱检索与聚焦"
                  aria-expanded={navOpen}
                  onClick={() => setNavOpen((prev) => !prev)}
                >
                  <span>⌕ 寻卡</span>
                </button>
              ) : null}

              {hasNodes ? (
                <button
                  type="button"
                  className="tg-icon-btn"
                  title="适配全部卡片视野"
                  aria-label="适配全部卡片视野"
                  onClick={(e) => {
                    setLocalFitNonce((v) => v + 1);
                    if (e.detail > 0 && selectedNodeId) {
                      focusCardDom(selectedNodeId);
                    }
                  }}
                >
                  适配
                </button>
              ) : null}

              {dotRoamActive && !labMenuOpen ? (
                <button
                  type="button"
                  className="tg-icon-btn tg-dot-roam-btn is-active"
                  title="退出光点漫游模式（Esc）"
                  aria-label="退出光点漫游模式"
                  onClick={handleToggleDotRoam}
                >
                  <span className="tg-dot-roam-btn-orb" aria-hidden="true" />
                  <span>漫游中</span>
                </button>
              ) : null}

              <div ref={labMenuWrapRef} className="tg-lab-menu-wrap">
                <button
                  ref={labMenuTriggerRef}
                  type="button"
                  className={`tg-icon-btn tg-lab-menu-btn${labMenuOpen ? ' is-active' : labHasActiveFeature ? ' is-configured' : ''}`}
                  data-testid="tg-lab-menu-btn"
                  aria-label="打开视图与实验菜单"
                  aria-haspopup="menu"
                  aria-expanded={labMenuOpen}
                  title="视图与实验选项（实时遥测、画像知识库、汇编正文、光点漫游、AI 导读）"
                  onClick={() => {
                    restoreLabMenuFocusRef.current = false;
                    setLabMenuOpen((prev) => !prev);
                  }}
                >
                  <span>视图与实验</span>
                  {contextKbCount > 0 ? (
                    <span className="tg-profile-count">{contextKbCount}</span>
                  ) : showLabTelemetry || dotRoamActive || tourActive ? (
                    <span className="tg-lab-active-dot" aria-hidden="true" />
                  ) : null}
                </button>

                {labMenuOpen && typeof document !== 'undefined'
                  ? createPortal(
                      <div
                        ref={labMenuRef}
                        className="tg-lab-menu is-portaled"
                        role="menu"
                        aria-label="视图与实验选项"
                        style={{
                          position: 'fixed',
                          left: labMenuCoords ? `${labMenuCoords.left}px` : undefined,
                          right: labMenuCoords ? undefined : 12,
                          top: labMenuCoords ? `${labMenuCoords.top}px` : 56,
                          maxHeight: labMenuCoords ? `${labMenuCoords.maxHeight}px` : 'calc(100dvh - 80px)',
                        }}
                      >
                    {!hideTelemetryRow ? (
                      <button
                        type="button"
                        className={`tg-lab-menu-item${showLabTelemetry ? ' is-active' : ''}`}
                        aria-label="切换实时遥测条"
                        aria-pressed={showLabTelemetry}
                        onClick={() => {
                          playUiSound('pill');
                          toggleLabTelemetry();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>{hideEmojiIcons ? 'SGLang 实时遥测' : '⚡ SGLang 实时遥测'}</span>
                          <small>显示 0.6B 门控耗时与 tok/s</small>
                        </span>
                        <span className="tg-lab-menu-state">
                          {showLabTelemetry ? '开启' : '收起'}
                        </span>
                      </button>
                    ) : null}

                    {hasNodes ? (
                      <button
                        type="button"
                        className={`tg-lab-menu-item${autoFocusGeneration ? ' is-active' : ''}`}
                        aria-pressed={autoFocusGeneration}
                        aria-label="聚焦正在生成的节点"
                        onClick={() => {
                          setAutoFocusGeneration((prev) => {
                            const next = !prev;
                            if (next) setManualRefocusNonce((n) => n + 1);
                            return next;
                          });
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>◎ 聚焦生成跟随</span>
                          <small>自动跟随新长出的推演节点</small>
                        </span>
                        <span className="tg-lab-menu-state">
                          {autoFocusGeneration ? '开启' : '暂停'}
                        </span>
                      </button>
                    ) : null}

                    {onOpenProfileDrawer ? (
                      <button
                        type="button"
                        className={`tg-lab-menu-item${profileEnabled || contextKbCount > 0 ? ' is-active' : ''}`}
                        aria-label="打开个人画像与知识库配置"
                        onClick={() => {
                          setLabMenuOpen(false);
                          onOpenProfileDrawer();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>{hideEmojiIcons ? '画像·知识库' : '🗂 画像·知识库'}</span>
                          <small>配置私人术语与背景知识</small>
                        </span>
                        {contextKbCount > 0 ? (
                          <span className="tg-profile-count">{contextKbCount}</span>
                        ) : null}
                      </button>
                    ) : null}

                    {onSynthesizeToDiary && solidCount > 0 ? (
                      <button
                        type="button"
                        className="tg-lab-menu-item"
                        disabled={synthesizing}
                        aria-label="汇编已确认节点为正文"
                        onClick={() => {
                          setLabMenuOpen(false);
                          onSynthesizeToDiary();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>
                            {hideEmojiIcons
                              ? synthesizing
                                ? '汇编中…'
                                : '汇编正文'
                              : `📝 ${synthesizing ? '汇编中…' : '汇编正文'}`}
                          </span>
                          <small>将个人判断节点按拓扑汇入草稿</small>
                        </span>
                      </button>
                    ) : null}

                    {onSaveCheckpoint && !hasTimeline && hasNodes ? (
                      <button
                        type="button"
                        className="tg-lab-menu-item"
                        disabled={savingCheckpoint}
                        aria-label="保存思考检查点"
                        onClick={() => {
                          setLabMenuOpen(false);
                          onSaveCheckpoint();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>+ 保存检查点</span>
                          <small>⌘/Ctrl+Shift+S 打里程碑点</small>
                        </span>
                      </button>
                    ) : null}

                    {hasNodes ? (
                      <button
                        type="button"
                        className={`tg-lab-menu-item tg-dot-roam-btn${dotRoamActive ? ' is-active' : ''}`}
                        aria-pressed={dotRoamActive}
                        aria-label="切换光点漫游模式"
                        onClick={() => {
                          setLabMenuOpen(false);
                          handleToggleDotRoam();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>
                            <span className="tg-dot-roam-btn-orb" aria-hidden="true" /> 光点漫游
                          </span>
                          <small>方向键滑索穿梭（G / ⌘/Ctrl+Shift+E）</small>
                        </span>
                        <span className="tg-lab-menu-state">
                          {dotRoamActive ? '运行中' : ''}
                        </span>
                      </button>
                    ) : null}

                    {hasNodes && onStartTour ? (
                      <button
                        type="button"
                        className={`tg-lab-menu-item tg-tour-launch-btn${tourActive ? ' is-active' : ''}`}
                        aria-pressed={tourActive}
                        aria-label="启动 AI 全局导读"
                        onClick={() => {
                          setLabMenuOpen(false);
                          if (dotRoamActive) setDotRoamActive(false);
                          onStartTour();
                        }}
                      >
                        <span className="tg-lab-menu-item-main">
                          <span>{hideEmojiIcons ? 'AI 导读' : '🧭 AI 导读'}</span>
                          <small>逐站推进镜头讲解全局脉络</small>
                        </span>
                        <span className="tg-lab-menu-state">
                          {tourActive ? '讲解中' : ''}
                        </span>
                      </button>
                    ) : null}
                      </div>,
                      document.body,
                    )
                  : null}
              </div>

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

          {showTelemetryRow ? (
          <div className="tg-telemetry-row">
            <div
              className="tg-effort-track"
              title={`当前推理档位：${EFFORT_LABELS[telemetry.effort]}`}
              aria-label={`当前思考档位：${EFFORT_LABELS[telemetry.effort]}`}
            >
              <span className="tg-effort-item is-selected">
                <span className="tg-effort-pill" />
                <span className="tg-effort-text">
                  {EFFORT_SHORT_LABELS[telemetry.effort]}
                </span>
              </span>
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
                  {hideEmojiIcons ? '缓存' : '⚡ 缓存'}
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
          ) : null}

          {telemetry.errorMessage ? (
            <p className="tg-error-strip" role="alert">
              <span>{telemetry.errorMessage}</span>
              {onOpenModelSettings ? (
                <button
                  type="button"
                  className="tg-error-action-btn"
                  data-testid="tg-error-model-settings-btn"
                  onClick={onOpenModelSettings}
                >
                  配置推理模型…
                </button>
              ) : null}
            </p>
          ) : null}

          {isFlowActive && !reducedMotion && windowActive ? (
            <span className="tg-header-stream-bar" aria-hidden="true" />
          ) : null}
        </header>

        {hasNodes ? (
          <CanvasCognitiveNavigator
            open={navOpen}
            query={navQuery}
            preset={navPreset}
            matchCount={navMatches.length}
            activeMatchIndex={clampedNavMatchIdx}
            hasFilter={navHasFilter}
            lineageActive={lineageSpotlightOn}
            hasSelectedNode={Boolean(selectedNodeId || focusedNodeId)}
            hasCollapsibleBranches={Boolean((onSetCollapsedNodes || onToggleCollapse) && childrenCountByNode.size > 1)}
            hasAnyCollapsed={effectiveCollapsed.size > 0}
            onQueryChange={(q) => {
              setNavQuery(q);
              setNavMatchIdx(0);
            }}
            onPresetChange={(p) => {
              setNavPreset(p);
              setNavMatchIdx(0);
            }}
            onStepMatch={(delta) => {
              if (navMatches.length === 0) return;
              const nextIdx = (clampedNavMatchIdx + delta + navMatches.length) % navMatches.length;
              setNavMatchIdx(nextIdx);
              const target = navMatches[nextIdx];
              if (!target) return;
              const unfold = collectCollapsedAncestorsToUnfold(graph, target.id, effectiveCollapsed);
              if (unfold.length > 0) {
                if (onSetCollapsedNodes) {
                  const nextCol = new Set(effectiveCollapsed);
                  for (const id of unfold) nextCol.delete(id);
                  onSetCollapsedNodes(nextCol);
                } else if (onToggleCollapse) {
                  for (const id of unfold) onToggleCollapse(id);
                }
              }
              onSelectNode(target);
              setFocusNodeRequest((prev) => ({ nodeId: target.id, nonce: (prev?.nonce ?? 0) + 1 }));
            }}
            onToggleLineage={() => setLineageSpotlightOn((prev) => !prev)}
            onCollapseToDepth={(maxDepth) => {
              const nextCol = computeCollapsedIdsForMaxDepth(graph, maxDepth);
              if (onSetCollapsedNodes) {
                onSetCollapsedNodes(nextCol);
              } else if (onToggleCollapse) {
                for (const id of nextCol) {
                  if (!effectiveCollapsed.has(id)) onToggleCollapse(id);
                }
              }
            }}
            onSoloSelectedBranch={() => {
              const anchorId = selectedNodeId ?? focusedNodeId;
              if (!anchorId) return;
              const nextCol = computeSoloBranchCollapsedIds(graph, anchorId);
              if (onSetCollapsedNodes) {
                onSetCollapsedNodes(nextCol);
              }
            }}
            onExpandAll={() => {
              if (onSetCollapsedNodes) {
                onSetCollapsedNodes(new Set());
              } else if (onToggleCollapse) {
                for (const id of effectiveCollapsed) onToggleCollapse(id);
              }
            }}
            onClose={clearAndCloseNav}
          />
        ) : null}

        {timelineSlot}
        {branchDiffHudSlot}
        </div>

        <div
          ref={canvasWrapRef}
          className="tg-canvas-wrap"
          onDoubleClick={handleCanvasDoubleClick}
        >
          {graph.nodes.length === 0 ? (
            <div className="tg-empty-state">
              <div className="tg-empty-mark" aria-hidden="true">
                <BrandMark size={38} />
              </div>
              <strong>
                {telemetry.phase === 'gating'
                  ? isHeuristicGate
                    ? '正在整理当前写作语境…'
                    : '正在通过 0.6B 门控判断思考动作…'
                  : telemetry.phase === 'streaming'
                    ? '正在推演首批思考卡片…'
                    : '边写边长出你的思考脉络'}
              </strong>
              <p className="tg-empty-hint">
                {telemetry.phase === 'gating' || telemetry.phase === 'streaming' ? (
                  <>
                    {`当前场景：${sceneLabel} · ${EFFORT_LABELS[telemetry.effort]}`}
                    <br />
                    首批卡片就绪后将自动淡入画布。
                  </>
                ) : (
                  <>
                    在悬浮写作舱自由输入，停笔即长出卡片；
                    <br />
                    也可直接双击空白画布创建核心议题节点。
                  </>
                )}
              </p>
              {telemetry.phase !== 'gating' &&
              telemetry.phase !== 'streaming' &&
              (onAddManualNode || onAttachReference || onLoadSampleBoard || onOpenModelSettings) ? (
                <div className="tg-empty-actions">
                  {onLoadSampleBoard ? (
                    <button
                      type="button"
                      className="tg-empty-sample-cta"
                      data-testid="tg-empty-seed-demo-btn"
                      disabled={loadingSampleBoard}
                      title="免配置模型直接体验双检查点 IBIS 思考画板、公式符号恒等与原文切片双向溯源"
                      onClick={() => void onLoadSampleBoard()}
                    >
                      {loadingSampleBoard ? '正在载入示例…' : '载入示例推演画板'}
                    </button>
                  ) : null}
                  {onAddManualNode ? (
                    <button
                      type="button"
                      className="tg-empty-primary-cta"
                      onClick={(e) =>
                        handleOpenRootManualDraft({ x: e.clientX, y: e.clientY })
                      }
                    >
                      + 直接新建核心议题
                    </button>
                  ) : null}
                  {onAttachReference ? (
                    <button
                      type="button"
                      className="tg-empty-ref-cta"
                      onClick={() => onAttachReference(null)}
                    >
                      挂载参考文献起步
                    </button>
                  ) : null}
                  {onOpenModelSettings ? (
                    <button
                      type="button"
                      className="tg-empty-model-cta"
                      data-testid="tg-empty-model-settings-btn"
                      title="选择本地 SGLang 双模型或 15 家本地/云端模型预设（密钥经系统安全加密保存）"
                      onClick={onOpenModelSettings}
                    >
                      配置推理模型
                    </button>
                  ) : null}
                </div>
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
                onPaneClick={onClearSelection}
                onViewportMoveStateChange={setViewportMoving}
                fitViewNonce={fitViewNonce + localFitNonce}
                arrangeNonce={arrangeNonce}
                nodeCount={postCollapseProjection.graph.nodes.length}
                pinnedCount={pinnedCount}
                focusNodeRequest={focusNodeRequest}
                generationFocus={generationFocus}
                autoFocusGeneration={autoFocusGeneration}
                manualRefocusNonce={manualRefocusNonce}
                isGenerating={isGenerating}
                focusedNodeId={focusedNodeId}
                layoutMode={layoutMode}
                safeViewportInsets={effectiveSafeInsets}
                safeInsetsReady={safeInsetsReady}
                reducedMotion={reducedMotion}
                windowActive={windowActive}
                tourActive={tourActive}
                tourFocusRequest={tourFocusRequest}
                onTourUserPan={onTourUserPan}
                dotRoamActive={dotRoamActive}
                dotRoamPaused={Boolean(wheelTargetId || manualNodeDraft || peekNodeId)}
                dotRoamGraph={postCollapseProjection.graph}
                edgeAnchorMap={edgeAnchorMap}
                edgePortalDisabled={Boolean(tourActive || wheelTargetId || manualNodeDraft)}
                viewportMoving={viewportMoving}
                selectedNodeId={selectedNodeId}
                onDotRoamArriveNode={handleDotRoamArriveNode}
                onPortalJumpToNode={handlePortalJumpToNode}
                onPeekNodeChange={setPeekNodeId}
                zoomBus={zoomBus}
                onRequestFitView={handleRequestFitView}
                onLodChange={setLodLevel}
                radarNodes={postCollapseProjection.graph.nodes}
                radarHighlightedIds={canvasMask.radarHighlightedIds}
                hideEmojiIcons={hideEmojiIcons}
              />
            </ReactFlowProvider>
          )}

          {!fullScreenStage && hasNodes ? (
            <ZoomControlBar
              bus={zoomBus}
              minZoom={CANVAS_MIN_ZOOM}
              maxZoom={CANVAS_MAX_ZOOM}
              className="tg-zoom-control--embedded"
            />
          ) : null}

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
                    {!hideEmojiIcons ? <span>{getCardDisplayMeta(item).icon}</span> : null}
                    <span>{item.label.slice(0, 22)}</span>
                  </motion.div>
                ))}
              </div>
            ) : null}
          </AnimatePresence>
        </div>

        {hasNodes || sidecarHints.length > 0 || Boolean(footerExtraSlot) ? (
          fullScreenStage ? (
            <div className={`tg-bottom-right-dock${zoomMenuOpen ? ' is-zoom-open' : ''}`}>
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
                {footerExtraSlot ??
                  (dotRoamActive ? (
                    <div className="tg-footer-refs">
                      <span className="tg-footer-hint tg-footer-hint--roam" role="status">
                        ● 光点漫游：方向键卡内移动（Shift 加速）· 触碰边框连线端口自动穿梭 · Enter 操作卡片 · Esc 退出
                      </span>
                    </div>
                  ) : sidecarHints.length > 0 ? (
                    <div className="tg-footer-refs">
                      <button
                        type="button"
                        className="tg-ref-counter"
                        title="定位到挂载过往参考的卡片"
                        onClick={handleFocusFirstHintNode}
                      >
                        {!hideEmojiIcons ? '📎 ' : ''}{sidecarHints.length} 条过往参考
                      </button>
                    </div>
                  ) : selectedNodeId ? (
                    <div className="tg-footer-refs">
                      <span className="tg-footer-hint">
                        方向键游走 · Tab 建子卡 · ⌘↵ 同级 · 双击深挖
                      </span>
                    </div>
                  ) : null)}
              </footer>
              {hasNodes ? (
                <ZoomControlBar
                  bus={zoomBus}
                  minZoom={CANVAS_MIN_ZOOM}
                  maxZoom={CANVAS_MAX_ZOOM}
                  onMenuOpenChange={setZoomMenuOpen}
                />
              ) : null}
            </div>
          ) : (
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
              {footerExtraSlot ??
                (dotRoamActive ? (
                  <div className="tg-footer-refs">
                    <span className="tg-footer-hint tg-footer-hint--roam" role="status">
                      ● 光点漫游：方向键卡内移动（Shift 加速）· 触碰边框连线端口自动穿梭 · Enter 操作卡片 · Esc 退出
                    </span>
                  </div>
                ) : sidecarHints.length > 0 ? (
                  <div className="tg-footer-refs">
                    <button
                      type="button"
                      className="tg-ref-counter"
                      title="定位到挂载过往参考的卡片"
                      onClick={handleFocusFirstHintNode}
                    >
                      {!hideEmojiIcons ? '📎 ' : ''}{sidecarHints.length} 条过往参考
                    </button>
                  </div>
                ) : selectedNodeId ? (
                  <div className="tg-footer-refs">
                    <span className="tg-footer-hint">
                      方向键游走 · Tab 建子卡 · ⌘↵ 同级 · 双击深挖
                    </span>
                  </div>
                ) : null)}
            </footer>
          )
        ) : null}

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

        {tourHudSlot}

        <ManualNodePopover
          containerRef={paneRef}
          draft={manualNodeDraft}
          hideEmojiIcons={hideEmojiIcons}
          onClose={() => {
            setManualNodeDraft(null);
            const restoreId = selectedNodeId ?? focusedNodeId;
            if (restoreId) {
              pendingFocusDomIdRef.current = restoreId;
              requestAnimationFrame(() => {
                focusCardDom(restoreId);
              });
            }
          }}
          onSubmit={async (input, options) => {
            const res = await onAddManualNode?.(input);
            if (!options?.keepOpen && typeof res === 'string' && res) {
              pendingFocusDomIdRef.current = res;
            }
          }}
        />
      </section>
    </MotionConfig>
  );
}
