import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { isApiAvailable } from '../../api/base';
import {
  adoptThinkingNodes,
  attachNodeReference,
  captureRoutingCase,
  fetchCheckpointDetail,
  fetchCheckpoints,
  fetchNodeReferences,
  fetchRoutingCases,
  fetchThinkingCapabilities,
  patchRoutingCase,
  pinSidecarReference,
  retractNoisePrune,
  rollbackCheckpoint,
  saveManualCheckpoint,
  streamNodeDivergence,
  streamThinkingGraph,
  synthesizeThinkingGraph,
  type AttachReferenceParams,
} from './api';
import {
  computeArchiveSnapshotSignature,
  shouldArchiveBeforeReset,
} from './checkpointBranches';
import {
  computeThinkingDebounceMs,
  shouldDeferCloudIncrementalSync,
} from './debounce';
import { applyGraphDeletionUndo, diffGraphDeletion, type GraphDeletionPatch } from './deleteUndo';
import { resolveStreamDoneSyncAction } from './streamDoneGuard';
import { playUiSound } from '../../ui/sound';
import {
  buildCellNodeIndex,
  computeCellSpans,
  pruneCellOwnerMapForNodes,
  pruneGraphForCellChange,
  readStoredCellOwnerMap,
  resolveSingleEditedCellId,
  shiftGraphEvidenceForCellEdit,
  writeStoredCellOwnerMap,
  type ThinkingCell,
  type ThinkingCellSpan,
} from '../writing/thinkingCells';
import {
  clearPinsInLayout,
  clearStoredPinnedPositionsByLayout,
  createEmptyPinnedPositionsByLayout,
  extractRemovedPinsByLayout,
  getPinnedPositionsForLayout,
  mergePinnedPositionsByLayout,
  prunePinnedPositionsByLayout,
  readStoredPinLayoutScope,
  readStoredPinnedPositionsByLayout,
  replacePinsInLayout,
  restorePinnedPositionsByLayout,
  setPinnedPositionInLayout,
  unlockPinInLayout,
  writeStoredPinLayoutScope,
  writeStoredPinnedPositionsByLayout,
  type PinnedPositionsByLayout,
} from './layout';
import {
  capturePrunedTombstones,
  detectTextDeletion,
  hasMatchingPrunedTombstone,
  needsWhitespaceReanchorPersist,
  nonWhitespaceLength,
  pruneGraphForText,
  reanchorGraphEvidenceForText,
  reanchorGraphEvidenceForTextEdit,
  restoreGraphFromTombstones,
  type PrunedNodeTombstone,
} from './prune';
import {
  buildCompactGraphSummary,
  extractRationaleNoteFromGraph,
  findWeighableIssueContext,
  hydrateWeighedIssueSelections,
  isNoisePruneEligibleNode,
  isPersonalEligibleNode,
  pruneWeighedIssueSelections,
  resolveBodyEvidenceForQuote,
  resolveRootIssueId,
  type WeighedIssueSelection,
} from './routingSampling';
import {
  applyGraphOpClient,
  DEFAULT_TREE_RELATION_BY_KIND,
  EMPTY_GRAPH,
  extractPinnedPositions,
  serializeGraphForWire,
  TOPOLOGY_TO_SIBLING_ORDER,
  resolveTopologyFromEntryMode,
  updateNodeFieldsClient,
  type CardKind,
  type CheckpointRecord,
  type DivergeMetaPayload,
  type DivergeMode,
  type EngineTier,
  type GenerationFocusState,
  type LayoutMode,
  type NodeReferenceItem,
  type PinnedPositionMap,
  type Point2D,
  type PreferenceTier,
  type PruneRetractAction,
  type RagHintItem,
  type RagRelation,
  type RoutingCaseItem,
  type SynthesizeResponse,
  type ThinkingCapabilities,
  type ThinkingGraphState,
  type ThinkingTelemetry,
} from './types';

export interface UseThinkingSessionParams {
  diaryId: string;
  diaryDate: string;
  text: string;
  enabled: boolean;
  ready: boolean;
  composing: boolean;
  windowActive: boolean;
  mood?: string | null;
  energy?: string | null;
  manualMode?: boolean;
  layoutMode?: LayoutMode;
  activeCellId?: string | null;
  cells?: readonly ThinkingCell[];
  onRestoreBody?: (body: string) => void;
  onBoardTitleSuggested?: (title: string) => void;
}

const NOISE_PRUNE_CONFIRM_DELAY_MS = 3000;
const NOISE_PRUNE_RETRACT_WINDOW_MS = 30_000;

export { computeThinkingDebounceMs };

interface GatePredictionSnapshot extends Record<string, unknown> {
  should_update: boolean;
  complexity: number;
  thinking_move: string;
  need_rag: boolean;
  label_mass: number;
  effort: string;
  fallback: boolean;
}

interface PendingNoisePrune {
  key: string;
  timerId: number;
  nodeId: string;
  parentNodeId: string | null;
  issueNodeId: string | null;
  quote: string;
  deletedAt: number;
}

interface RecentCapturedPrune {
  nodeId: string;
  parentNodeId: string | null;
  issueNodeId: string | null;
  quote: string;
  capturedAt: number;
}

export type { WeighedIssueSelection };

const INITIAL_TELEMETRY: ThinkingTelemetry = {
  phase: 'idle',
  gateMs: null,
  effort: 'off',
  thinkingMove: 'framing',
  entryMode: 'reflection',
  topology: 'free_reflection',
  topologySource: 'structural_heuristic',
  siblingOrder: 'semantic_kind',
  tokPerSec: null,
  cacheHit: false,
  fallback: false,
  gatePulseKey: 0,
  errorMessage: null,
  profileActive: false,
  activeKb: [],
};

function resetTelemetryToIdle(prev: ThinkingTelemetry): ThinkingTelemetry {
  return {
    ...INITIAL_TELEMETRY,
    gatePulseKey: prev.gatePulseKey,
    profileActive: prev.profileActive,
    activeKb: prev.activeKb,
  };
}

export function useThinkingSession({
  diaryId,
  diaryDate,
  text,
  enabled,
  ready,
  composing,
  windowActive: _windowActive,
  mood = null,
  energy = null,
  manualMode = false,
  layoutMode = 'vertical',
  activeCellId = null,
  cells,
  onRestoreBody,
  onBoardTitleSuggested,
}: UseThinkingSessionParams) {
  const [graph, setGraph] = useState<ThinkingGraphState>(EMPTY_GRAPH);
  const [pinnedByLayout, setPinnedByLayout] = useState<PinnedPositionsByLayout>(
    createEmptyPinnedPositionsByLayout,
  );
  const pinnedPositions = useMemo(
    () => getPinnedPositionsForLayout(pinnedByLayout, layoutMode),
    [pinnedByLayout, layoutMode],
  );
  const [checkpoints, setCheckpoints] = useState<CheckpointRecord[]>([]);
  const [activeCkptId, setActiveCkptId] = useState<string | null>(null);
  const [sidecarHints, setSidecarHints] = useState<RagHintItem[]>([]);
  const [dismissedHintIds, setDismissedHintIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [telemetry, setTelemetry] = useState<ThinkingTelemetry>(INITIAL_TELEMETRY);
  const [savingCheckpoint, setSavingCheckpoint] = useState(false);
  const [rollingBack, setRollingBack] = useState(false);
  const [fitViewNonce, setFitViewNonce] = useState(0);
  const [capabilities, setCapabilities] = useState<ThinkingCapabilities>({
    deep_api_configured: false,
    deep_model: null,
    embedding_available: false,
    embedding_model_id: 'none',
    mock_mode: false,
    runtime_mode: 'local_sglang',
    gate_mode: 'sglang_decisions',
    primary_is_local: true,
    recommended_debounce_ms: 420,
  });
  const [nodeReferences, setNodeReferences] = useState<NodeReferenceItem[]>([]);
  const [collapsedNodeIds, setCollapsedNodeIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [focusedNodeId, setFocusedNodeId] = useState<string | null>(null);
  const [diverging, setDiverging] = useState(false);
  const [lastDivergeMeta, setLastDivergeMeta] = useState<DivergeMetaPayload | null>(null);
  const [generationFocus, setGenerationFocus] = useState<GenerationFocusState | null>(null);
  const [routingCasesVersion, setRoutingCasesVersion] = useState(0);
  const [weighedIssueSelections, setWeighedIssueSelections] = useState<
    Record<string, WeighedIssueSelection>
  >({});
  const [syncedBody, setSyncedBody] = useState('');
  const [runningCellId, setRunningCellId] = useState<string | null>(null);
  const [cellOwnerMap, setCellOwnerMap] = useState<ReadonlyMap<string, string>>(
    () => readStoredCellOwnerMap(diaryId),
  );

  const latestSeqRef = useRef(0);
  const generationBatchRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const lastStreamedBodyRef = useRef('');
  const lastSyncedBodyRef = useRef('');
  const textRef = useRef(text);
  const readyRef = useRef(ready);
  const graphRef = useRef<ThinkingGraphState>(graph);
  const layoutModeRef = useRef<LayoutMode>(layoutMode);
  const pinnedByLayoutRef = useRef<PinnedPositionsByLayout>(pinnedByLayout);
  const pinnedRef = useRef<PinnedPositionMap>(pinnedPositions);
  const collapsedRef = useRef<ReadonlySet<string>>(collapsedNodeIds);
  const capabilitiesRef = useRef<ThinkingCapabilities>(capabilities);
  capabilitiesRef.current = capabilities;
  const checkpointsRef = useRef<CheckpointRecord[]>(checkpoints);
  const activeCkptRef = useRef<string | null>(activeCkptId);
  const moodRef = useRef<string | null>(mood);
  const energyRef = useRef<string | null>(energy);
  const manualModeRef = useRef<boolean>(manualMode);
  const activeCellIdRef = useRef<string | null>(activeCellId);
  const cellsRef = useRef<readonly ThinkingCell[] | undefined>(cells);
  const activeRunCellIdRef = useRef<string | null>(null);
  const activeRunSingleCellRef = useRef<boolean>(true);
  const cellOwnerMapRef = useRef<Map<string, string>>(new Map());
  const pendingInitCkptRef = useRef<{
    diaryId: string;
    active: CheckpointRecord;
  } | null>(null);
  const appliedInitCkptDiaryRef = useRef<string | null>(null);
  const lastClearedCkptIdRef = useRef<string | null>(null);
  const lastClearArchiveSigRef = useRef<string>('');
  const skipNextAutoTriggerRef = useRef(false);
  const skipPreemptForBodyRef = useRef<string | null>(null);
  const diaryIdRef = useRef(diaryId);
  const onBoardTitleSuggestedRef = useRef(onBoardTitleSuggested);
  onBoardTitleSuggestedRef.current = onBoardTitleSuggested;
  const lastGatePredictionRef = useRef<GatePredictionSnapshot | null>(null);
  const nodeGatePredictionRef = useRef<Map<string, GatePredictionSnapshot>>(new Map());
  const generatorModelRef = useRef<string | null>(null);
  const pendingPrunesRef = useRef<PendingNoisePrune[]>([]);
  const recentCapturedPrunesRef = useRef<RecentCapturedPrune[]>([]);
  const touchedWeighedIssuesRef = useRef<Set<string>>(new Set());
  /** 最近一次删卡的反向差异：供「撤销删除」使用，只保留最新一次。 */
  const lastDeletionRef = useRef<{
    token: number;
    patch: GraphDeletionPatch;
    pinsByLayout: Partial<PinnedPositionsByLayout>;
    saved: Promise<void> | null;
  } | null>(null);
  const deletionTokenRef = useRef(0);
  const [deletionUndo, setDeletionUndo] = useState<{ token: number; label: string; count: number } | null>(null);
  const tombstonesRef = useRef<PrunedNodeTombstone[]>([]);
  const prunePersistChainRef = useRef<Promise<void>>(Promise.resolve());
  const pendingPrunePersistKeyRef = useRef<string | null>(null);

  textRef.current = text;
  readyRef.current = ready;
  graphRef.current = graph;
  layoutModeRef.current = layoutMode;
  pinnedByLayoutRef.current = pinnedByLayout;
  pinnedRef.current = pinnedPositions;
  collapsedRef.current = collapsedNodeIds;
  checkpointsRef.current = checkpoints;
  activeCkptRef.current = activeCkptId;
  moodRef.current = mood;
  energyRef.current = energy;
  manualModeRef.current = manualMode;
  activeCellIdRef.current = activeCellId;
  cellsRef.current = cells;
  diaryIdRef.current = diaryId;

  const commitPinnedByLayout = useCallback((next: PinnedPositionsByLayout) => {
    pinnedByLayoutRef.current = next;
    setPinnedByLayout(next);
    pinnedRef.current = getPinnedPositionsForLayout(next, layoutModeRef.current);
  }, []);

  const persistPinnedByLayout = useCallback(
    (next: PinnedPositionsByLayout, targetDiaryId?: string) => {
      commitPinnedByLayout(next);
      writeStoredPinnedPositionsByLayout(targetDiaryId ?? diaryIdRef.current, next);
    },
    [commitPinnedByLayout],
  );

  const commitPinsForCurrentLayout = useCallback(
    (nextPins: PinnedPositionMap) => {
      persistPinnedByLayout(
        replacePinsInLayout(pinnedByLayoutRef.current, layoutModeRef.current, nextPins),
      );
    },
    [persistPinnedByLayout],
  );

  const restorePinnedFromLoadedGraph = useCallback(
    (loadedGraph: ThinkingGraphState, targetDiaryId: string) => {
      const ownerLayout = readStoredPinLayoutScope(targetDiaryId) ?? 'vertical';
      const stored = readStoredPinnedPositionsByLayout(targetDiaryId);
      const restored = restorePinnedPositionsByLayout(
        loadedGraph,
        extractPinnedPositions(loadedGraph),
        stored,
        ownerLayout,
      );
      commitPinnedByLayout(restored);
      if (stored !== null && restored !== stored) {
        writeStoredPinnedPositionsByLayout(targetDiaryId, restored);
      }
    },
    [commitPinnedByLayout],
  );

  const commitCellOwnerMap = useCallback((nextMap: Map<string, string>, targetDiaryId?: string) => {
    const scope = targetDiaryId ?? diaryIdRef.current;
    cellOwnerMapRef.current = nextMap;
    setCellOwnerMap(new Map(nextMap));
    writeStoredCellOwnerMap(scope, nextMap);
  }, []);

  const clearCellOwnerMap = useCallback((targetDiaryId?: string) => {
    const scope = targetDiaryId ?? diaryIdRef.current;
    writeStoredCellOwnerMap(scope, new Map());
    if (cellOwnerMapRef.current.size === 0) return;
    cellOwnerMapRef.current = new Map();
    setCellOwnerMap(new Map());
  }, []);

  const bumpRoutingCasesVersion = useCallback(() => {
    setRoutingCasesVersion((prev) => prev + 1);
  }, []);

  const pruneWeighedSelectionsForAlive = useCallback(
    (aliveIds: ReadonlySet<string>, survivingGraph?: ThinkingGraphState) => {
      setWeighedIssueSelections((prev) =>
        pruneWeighedIssueSelections(prev, aliveIds, survivingGraph),
      );
    },
    [],
  );

  /** 串行持久化轻量剪枝或偏移重锚检查点，防止连续清格→删格或归档竞态覆盖较新快照。 */
  const persistPrunedCheckpoint = useCallback(
    (targetBody: string, targetGraph: ThinkingGraphState, afterPromise?: Promise<void>) => {
      if (!isApiAvailable() || !diaryId || targetGraph.nodes.length === 0) return;
      const targetDiaryId = diaryId;
      const nodeSig = targetGraph.nodes.map((n) => n.id).join(',');
      const persistKey = `${targetDiaryId}\0${targetBody}\0${nodeSig}`;
      if (pendingPrunePersistKeyRef.current === persistKey) return;
      pendingPrunePersistKeyRef.current = persistKey;
      const wire = serializeGraphForWire(targetGraph, pinnedRef.current);
      const runSave = async () => {
        if (afterPromise) {
          await afterPromise;
        }
        if (diaryIdRef.current !== targetDiaryId) return;
        const parentCkptId = activeCkptRef.current;
        try {
          const created = await saveManualCheckpoint({
            diary_id: targetDiaryId,
            parent_ckpt_id: parentCkptId,
            diary_body_snapshot: targetBody,
            graph: wire,
            metrics: {
              effort: 'off',
              thinking_move: 'weighing',
              cache_hit: Boolean(parentCkptId),
              ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
            },
          });
          if (diaryIdRef.current !== targetDiaryId) return;
          activeCkptRef.current = created.ckpt_id;
          setActiveCkptId(created.ckpt_id);
          setCheckpoints((prev) => {
            const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
            return [...filtered, created];
          });
          if (textRef.current === targetBody) {
            lastStreamedBodyRef.current = targetBody;
            lastSyncedBodyRef.current = targetBody;
            setSyncedBody(targetBody);
          }
        } catch {
          // 轻量剪枝/重锚落库失败不阻断本地编辑交互
        } finally {
          if (pendingPrunePersistKeyRef.current === persistKey) {
            pendingPrunePersistKeyRef.current = null;
          }
        }
      };
      prunePersistChainRef.current = prunePersistChainRef.current.then(runSave, runSave);
    },
    [diaryId],
  );

  const clearPendingPrunes = useCallback(() => {
    for (const item of pendingPrunesRef.current) {
      window.clearTimeout(item.timerId);
    }
    pendingPrunesRef.current = [];
  }, []);

  /** 30s 删废卡交互自抵消：先秒取消 3s 缓冲期内的本地待发定时，再按需通知后端撤销已落盘草稿。 */
  const retractMatchingNoisePrunes = useCallback(
    (
      triggerAction: PruneRetractAction,
      matcher: {
        quote?: string | null;
        nodeId?: string | null;
        parentNodeId?: string | null;
        issueNodeId?: string | null;
        matchDiaryWindow?: boolean;
        notifyServer?: boolean;
      },
    ) => {
      const now = Date.now();
      const targetIds = new Set<string>(
        [matcher.nodeId, matcher.parentNodeId, matcher.issueNodeId].filter(
          (v): v is string => typeof v === 'string' && v.trim().length > 0,
        ),
      );
      const cleanQuote = matcher.quote?.replace(/\s+/g, ' ').trim() ?? '';

      const matchesItem = (item: {
        nodeId: string;
        parentNodeId: string | null;
        issueNodeId: string | null;
        quote: string;
      }): boolean => {
        if (matcher.matchDiaryWindow) return true;
        if (cleanQuote.length >= 4 && item.quote.length >= 4) {
          if (cleanQuote.includes(item.quote) || item.quote.includes(cleanQuote)) {
            return true;
          }
        }
        if (targetIds.size > 0) {
          const candidates = [item.nodeId, item.parentNodeId, item.issueNodeId];
          for (const cid of candidates) {
            if (cid && targetIds.has(cid)) return true;
          }
        }
        return false;
      };

      // 1) 取消仍在 3s 正文保留确认窗口内的本地定时（尚未落库，直接零成本抵消）
      if (pendingPrunesRef.current.length > 0) {
        const kept: PendingNoisePrune[] = [];
        for (const item of pendingPrunesRef.current) {
          if (matchesItem(item)) {
            window.clearTimeout(item.timerId);
          } else {
            kept.push(item);
          }
        }
        pendingPrunesRef.current = kept;
      }

      // 2) 清理已过期 >30s 的记录，并对 30s 内已落盘的匹配删废卡发后端自抵消
      recentCapturedPrunesRef.current = recentCapturedPrunesRef.current.filter(
        (item) => now - item.capturedAt <= NOISE_PRUNE_RETRACT_WINDOW_MS,
      );
      const hadLocalCaptured = recentCapturedPrunesRef.current.some((item) => matchesItem(item));
      if (hadLocalCaptured) {
        recentCapturedPrunesRef.current = recentCapturedPrunesRef.current.filter(
          (item) => !matchesItem(item),
        );
      }

      if ((matcher.notifyServer || hadLocalCaptured) && isApiAvailable() && diaryIdRef.current) {
        void retractNoisePrune({
          diary_id: diaryIdRef.current,
          trigger_action: triggerAction,
          quote: cleanQuote || null,
          node_id: matcher.nodeId ?? null,
          parent_node_id: matcher.parentNodeId ?? null,
          issue_node_id: matcher.issueNodeId ?? null,
          match_diary_window: Boolean(matcher.matchDiaryWindow),
        })
          .then((res) => {
            if (res.retracted) {
              bumpRoutingCasesVersion();
            }
          })
          .catch(() => {
            // 伴随采样自抵消失败不阻塞主画布交互
          });
      }
    },
    [bumpRoutingCasesVersion],
  );

  const reconcileInitialCheckpoint = useCallback(
    (targetDiaryId: string, active: CheckpointRecord) => {
      if (diaryIdRef.current !== targetDiaryId) return;
      if (appliedInitCkptDiaryRef.current === targetDiaryId) return;
      if (!readyRef.current) return;
      appliedInitCkptDiaryRef.current = targetDiaryId;
      pendingInitCkptRef.current = null;
      if (active.metrics.generator_model) {
        generatorModelRef.current = active.metrics.generator_model;
      }
      if (graphRef.current.nodes.length > 0) {
        return;
      }
      const liveText = textRef.current;
      // 启动时若当前已加载正文为空：严禁复活旧正文卡；若全部都是正文卡则同步断开 activeCkptId 开新根分支
      if (liveText.trim().length === 0) {
        const reconciledEmpty = pruneGraphForText(active.graph, '');
        if (reconciledEmpty.graph.nodes.length === 0) {
          activeCkptRef.current = null;
          setActiveCkptId(null);
          lastStreamedBodyRef.current = '';
          lastSyncedBodyRef.current = '';
          setSyncedBody('');
          clearStoredPinnedPositionsByLayout(targetDiaryId);
          commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
          clearCellOwnerMap(targetDiaryId);
          pruneWeighedSelectionsForAlive(new Set());
          return;
        }
        const emptyAliveIds = new Set(reconciledEmpty.graph.nodes.map((n) => n.id));
        const prunedEmptyOwners = pruneCellOwnerMapForNodes(cellOwnerMapRef.current, emptyAliveIds);
        if (prunedEmptyOwners) {
          commitCellOwnerMap(prunedEmptyOwners, targetDiaryId);
        }
        pruneWeighedSelectionsForAlive(emptyAliveIds, reconciledEmpty.graph);
        graphRef.current = reconciledEmpty.graph;
        setGraph(reconciledEmpty.graph);
        restorePinnedFromLoadedGraph(reconciledEmpty.graph, targetDiaryId);
        const restoredCollapsed = new Set(
          reconciledEmpty.graph.nodes.filter((n) => n.collapsed).map((n) => n.id),
        );
        collapsedRef.current = restoredCollapsed;
        setCollapsedNodeIds(restoredCollapsed);
        lastStreamedBodyRef.current = '';
        lastSyncedBodyRef.current = '';
        setSyncedBody('');
        if (reconciledEmpty.changed || active.diary_body_snapshot.trim().length > 0) {
          persistPrunedCheckpoint('', reconciledEmpty.graph);
        }
        setTelemetry((prev) => ({
          ...prev,
          phase: 'ready',
          gateMs: active.metrics.gate_ms ?? prev.gateMs,
          effort: active.metrics.effort ?? prev.effort,
          thinkingMove: active.metrics.thinking_move ?? prev.thinkingMove,
          entryMode: active.metrics.entry_mode ?? prev.entryMode,
          topology:
            active.metrics.topology ??
            (active.metrics.entry_mode
              ? resolveTopologyFromEntryMode(active.metrics.entry_mode)
              : prev.topology),
          topologySource: active.metrics.topology_source ?? prev.topologySource,
          siblingOrder:
            active.metrics.sibling_order ??
            (active.metrics.topology
              ? TOPOLOGY_TO_SIBLING_ORDER[active.metrics.topology]
              : active.metrics.entry_mode
                ? TOPOLOGY_TO_SIBLING_ORDER[resolveTopologyFromEntryMode(active.metrics.entry_mode)]
                : prev.siblingOrder),
          tokPerSec: active.metrics.tok_per_sec ?? prev.tokPerSec,
          cacheHit: Boolean(active.metrics.cache_hit),
        }));
        setFitViewNonce((v) => v + 1);
        return;
      }

      if (active.graph.nodes.length === 0) {
        return;
      }

      // 若当前已加载正文相对最新 Checkpoint 已发生删减，启动恢复时同步按正文剪枝防刷新复活
      let restoredGraph = active.graph;
      if (liveText !== active.diary_body_snapshot) {
        const reconciled = pruneGraphForText(active.graph, liveText);
        if (reconciled.changed) {
          restoredGraph = reconciled.graph;
        }
        if (restoredGraph.nodes.length === 0) {
          activeCkptRef.current = null;
          setActiveCkptId(null);
          lastStreamedBodyRef.current = '';
          lastSyncedBodyRef.current = '';
          setSyncedBody('');
          clearStoredPinnedPositionsByLayout(targetDiaryId);
          commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
          clearCellOwnerMap(targetDiaryId);
          pruneWeighedSelectionsForAlive(new Set());
          return;
        }
      }
      const restoredAliveIds = new Set(restoredGraph.nodes.map((n) => n.id));
      const prunedRestoredOwners = pruneCellOwnerMapForNodes(
        cellOwnerMapRef.current,
        restoredAliveIds,
      );
      if (prunedRestoredOwners) {
        commitCellOwnerMap(prunedRestoredOwners, targetDiaryId);
      }
      setWeighedIssueSelections((prev) => {
        const prunedSel = pruneWeighedIssueSelections(prev, restoredAliveIds);
        let patched = false;
        const next: Record<string, WeighedIssueSelection> = {};
        for (const [k, sel] of Object.entries(prunedSel)) {
          if (!sel.rationaleNote) {
            const note = extractRationaleNoteFromGraph(restoredGraph, sel.selectedOptionId);
            if (note) {
              next[k] = { ...sel, rationaleNote: note };
              patched = true;
              continue;
            }
          }
          next[k] = sel;
        }
        return patched ? next : prunedSel;
      });
      graphRef.current = restoredGraph;
      setGraph(restoredGraph);
      restorePinnedFromLoadedGraph(restoredGraph, targetDiaryId);
      const restoredCollapsed = new Set(
        restoredGraph.nodes.filter((n) => n.collapsed).map((n) => n.id),
      );
      collapsedRef.current = restoredCollapsed;
      setCollapsedNodeIds(restoredCollapsed);
      lastStreamedBodyRef.current = active.diary_body_snapshot;
      lastSyncedBodyRef.current = active.diary_body_snapshot;
      setSyncedBody(active.diary_body_snapshot);
      setTelemetry((prev) => ({
        ...prev,
        phase: 'ready',
        gateMs: active.metrics.gate_ms ?? prev.gateMs,
        effort: active.metrics.effort ?? prev.effort,
        thinkingMove: active.metrics.thinking_move ?? prev.thinkingMove,
        entryMode: active.metrics.entry_mode ?? prev.entryMode,
        topology:
          active.metrics.topology ??
          (active.metrics.entry_mode
            ? resolveTopologyFromEntryMode(active.metrics.entry_mode)
            : prev.topology),
        topologySource: active.metrics.topology_source ?? prev.topologySource,
        siblingOrder:
          active.metrics.sibling_order ??
          (active.metrics.topology
            ? TOPOLOGY_TO_SIBLING_ORDER[active.metrics.topology]
            : active.metrics.entry_mode
              ? TOPOLOGY_TO_SIBLING_ORDER[resolveTopologyFromEntryMode(active.metrics.entry_mode)]
              : prev.siblingOrder),
        tokPerSec: active.metrics.tok_per_sec ?? prev.tokPerSec,
        cacheHit: Boolean(active.metrics.cache_hit),
      }));
      setFitViewNonce((v) => v + 1);
    },
    [
      restorePinnedFromLoadedGraph,
      commitPinnedByLayout,
      clearCellOwnerMap,
      commitCellOwnerMap,
      pruneWeighedSelectionsForAlive,
      persistPrunedCheckpoint,
    ],
  );

  // 切换日记时加载已有 Checkpoint 分支历史、节点文献绑定与引擎能力状态
  useEffect(() => {
    commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
    clearPendingPrunes();
    recentCapturedPrunesRef.current = [];
    tombstonesRef.current = [];
    lastDeletionRef.current = null;
    setDeletionUndo(null);
    lastGatePredictionRef.current = null;
    nodeGatePredictionRef.current.clear();
    generatorModelRef.current = null;
    pendingInitCkptRef.current = null;
    appliedInitCkptDiaryRef.current = null;
    lastClearedCkptIdRef.current = null;
    lastClearArchiveSigRef.current = '';
    activeRunCellIdRef.current = null;
    setRunningCellId(null);
    setSyncedBody('');
    const restoredOwners = readStoredCellOwnerMap(diaryId);
    cellOwnerMapRef.current = restoredOwners;
    setCellOwnerMap(new Map(restoredOwners));
    touchedWeighedIssuesRef.current.clear();
    setWeighedIssueSelections({});
    if (!diaryId || !isApiAvailable()) return;
    const controller = new AbortController();
    void fetchThinkingCapabilities(controller.signal)
      .then((cap) => {
        if (!controller.signal.aborted) {
          capabilitiesRef.current = cap;
          setCapabilities(cap);
        }
      })
      .catch(() => {});
    const onModelConfigChanged = () => {
      void fetchThinkingCapabilities(controller.signal)
        .then((cap) => {
          if (!controller.signal.aborted) {
            capabilitiesRef.current = cap;
            setCapabilities(cap);
          }
        })
        .catch(() => {});
    };
    window.addEventListener('pensieve:model-config-changed', onModelConfigChanged);
    void fetchNodeReferences(diaryId, controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setNodeReferences(res.references);
      })
      .catch(() => {});
    void fetchRoutingCases({ diaryId, workflow: 'graph_choice' }, controller.signal)
      .then((res) => {
        if (controller.signal.aborted || diaryIdRef.current !== diaryId) return;
        const hydrated = hydrateWeighedIssueSelections(res.cases, {
          graph: graphRef.current,
        });
        if (Object.keys(hydrated).length === 0) return;
        setWeighedIssueSelections((prev) => {
          const merged: Record<string, WeighedIssueSelection> = { ...hydrated };
          for (const key of touchedWeighedIssuesRef.current) {
            if (Object.hasOwn(prev, key)) {
              merged[key] = prev[key]!;
            } else {
              delete merged[key];
            }
          }
          for (const [key, sel] of Object.entries(prev)) {
            merged[key] = sel;
          }
          if (appliedInitCkptDiaryRef.current === diaryId) {
            return pruneWeighedIssueSelections(
              merged,
              new Set(graphRef.current.nodes.map((n) => n.id)),
            );
          }
          return merged;
        });
      })
      .catch(() => {});
    void fetchCheckpoints(diaryId, controller.signal, { summaryOnly: true })
      .then((res) => {
        if (controller.signal.aborted) return;
        setCheckpoints(res.checkpoints);
        setActiveCkptId(res.active_ckpt_id);
        activeCkptRef.current = res.active_ckpt_id;
        const active = res.checkpoints.find(
          (item) => item.ckpt_id === res.active_ckpt_id,
        );
        if (!active) {
          if (
            res.checkpoints.length === 0 &&
            !res.active_ckpt_id &&
            readyRef.current &&
            graphRef.current.nodes.length === 0 &&
            !abortRef.current
          ) {
            appliedInitCkptDiaryRef.current = diaryId;
            clearCellOwnerMap(diaryId);
            pruneWeighedSelectionsForAlive(new Set());
          }
          return;
        }
        if (readyRef.current) {
          reconcileInitialCheckpoint(diaryId, active);
        } else {
          pendingInitCkptRef.current = { diaryId, active };
        }
      })
      .catch(() => {
        // 读取失败不阻断离线写作
      });
    return () => {
      window.removeEventListener('pensieve:model-config-changed', onModelConfigChanged);
      controller.abort();
      clearPendingPrunes();
    };
  }, [
    diaryId,
    clearPendingPrunes,
    clearCellOwnerMap,
    pruneWeighedSelectionsForAlive,
    reconcileInitialCheckpoint,
    commitPinnedByLayout,
  ]);

  // 等草稿读取 ready=true 后再对齐初始 Checkpoint，彻底消除空框先返回后复活旧卡的竞态
  useEffect(() => {
    if (!ready) return;
    const pending = pendingInitCkptRef.current;
    if (pending && pending.diaryId === diaryId) {
      reconcileInitialCheckpoint(diaryId, pending.active);
    }
  }, [ready, diaryId, reconcileInitialCheckpoint]);

  // 续写即让路（Graceful Preemption）：输入新字符或进入 IME 组合时立刻 abort 在飞流，保留已完整上屏卡片
  const preemptInFlight = useCallback(() => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    if (activeRunCellIdRef.current !== null) {
      activeRunCellIdRef.current = null;
      setRunningCellId(null);
    }
    latestSeqRef.current += 1;
  }, []);

  const emitGenerationFocus = useCallback(
    (payload: {
      batchId: number;
      anchorNodeId: string | null;
      latestNodeId: string | null;
      focusNodeIds: string[];
      explicitNodeAction: boolean;
      onlyIfOutsideOrZoomedOut?: boolean;
    }) => {
      const deduped = Array.from(new Set(payload.focusNodeIds.filter(Boolean)));
      if (deduped.length === 0) return;
      setGenerationFocus((prev) => ({
        nonce: (prev?.nonce ?? 0) + 1,
        batchId: payload.batchId,
        anchorNodeId: payload.anchorNodeId,
        latestNodeId: payload.latestNodeId,
        focusNodeIds: deduped,
        explicitNodeAction: payload.explicitNodeAction,
        onlyIfOutsideOrZoomedOut: payload.onlyIfOutsideOrZoomedOut,
      }));
    },
    [],
  );

  const requestNodeFocus = useCallback(
    (nodeId: string, extraNodeIds: string[] = [], onlyIfOutsideOrZoomedOut = false) => {
      const batchId = (generationBatchRef.current += 1);
      emitGenerationFocus({
        batchId,
        anchorNodeId: nodeId,
        latestNodeId: extraNodeIds[extraNodeIds.length - 1] ?? nodeId,
        focusNodeIds: [nodeId, ...extraNodeIds],
        explicitNodeAction: true,
        onlyIfOutsideOrZoomedOut,
      });
    },
    [emitGenerationFocus],
  );

  /** 清空或整篇重写前，若画布或正文相对当前检查点仍有未落库变动，静默补存一份归档检查点（带去重防刷屏）。 */
  const archiveSnapshotSilently = useCallback(
    (
      snapshotBody: string,
      snapshotGraph: ThinkingGraphState,
      snapshotPinned: PinnedPositionMap,
    ): Promise<void> => {
      if (!isApiAvailable() || !diaryId || snapshotGraph.nodes.length === 0) {
        return Promise.resolve();
      }
      const sig = computeArchiveSnapshotSignature(snapshotBody, snapshotGraph);
      const activeCkpt = checkpointsRef.current.find((c) => c.ckpt_id === activeCkptRef.current);
      if (
        !shouldArchiveBeforeReset({
          body: snapshotBody,
          graph: snapshotGraph,
          activeCheckpoint: activeCkpt,
          lastArchivedSignature: lastClearArchiveSigRef.current,
        })
      ) {
        lastClearArchiveSigRef.current = sig;
        return Promise.resolve();
      }
      lastClearArchiveSigRef.current = sig;
      const targetDiaryId = diaryId;
      const parentCkptId = activeCkptRef.current;
      const wire = serializeGraphForWire(snapshotGraph, snapshotPinned);
      return saveManualCheckpoint({
        diary_id: targetDiaryId,
        parent_ckpt_id: parentCkptId,
        diary_body_snapshot: snapshotBody,
        graph: wire,
        metrics: {
          effort: 'off',
          thinking_move: 'framing',
          cache_hit: Boolean(parentCkptId),
          ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
        },
      })
        .then((created) => {
          if (diaryIdRef.current !== targetDiaryId) return;
          setCheckpoints((prev) => {
            const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
            return [...filtered, created];
          });
        })
        .catch(() => {
          // 后台静默归档失败不阻断前端清空
        });
    },
    [diaryId],
  );

  /** 按已移除节点集合同步清理固定坐标、折叠态、旁路提示与思考格归属映射。 */
  const cleanupMetadataForRemovedNodes = useCallback(
    (
      removedIds: readonly string[],
      _prevPinned: PinnedPositionMap,
      prevCollapsed: ReadonlySet<string>,
    ): { nextPinned: PinnedPositionMap; nextCollapsed: Set<string> } => {
      const removedSet = new Set(removedIds);
      const aliveIds = new Set(
        graphRef.current.nodes.filter((n) => !removedSet.has(n.id)).map((n) => n.id),
      );
      const nextByLayout = prunePinnedPositionsByLayout(pinnedByLayoutRef.current, aliveIds);
      if (nextByLayout !== pinnedByLayoutRef.current) {
        if (readStoredPinnedPositionsByLayout(diaryIdRef.current) !== null) {
          persistPinnedByLayout(nextByLayout);
        } else {
          commitPinnedByLayout(nextByLayout);
        }
      }
      const nextPinned = getPinnedPositionsForLayout(nextByLayout, layoutModeRef.current);

      const nextCollapsed = new Set<string>();
      let collapsedChanged = false;
      for (const id of prevCollapsed) {
        if (removedSet.has(id)) collapsedChanged = true;
        else nextCollapsed.add(id);
      }
      if (collapsedChanged) {
        collapsedRef.current = nextCollapsed;
        setCollapsedNodeIds(nextCollapsed);
      }

      if (removedSet.size > 0) {
        const survivingNodes = graphRef.current.nodes.filter((n) => !removedSet.has(n.id));
        const survivingGraph: ThinkingGraphState = {
          nodes: survivingNodes,
          edges: graphRef.current.edges.filter((e) => aliveIds.has(e.from) && aliveIds.has(e.to)),
        };
        pruneWeighedSelectionsForAlive(aliveIds, survivingGraph);
        setSidecarHints((prev) =>
          prev.filter((h) => !h.target_node_id || !removedSet.has(h.target_node_id)),
        );
        if (cellOwnerMapRef.current.size > 0) {
          const nextOwners = new Map(cellOwnerMapRef.current);
          let ownerChanged = false;
          for (const rid of removedSet) {
            if (nextOwners.delete(rid)) ownerChanged = true;
          }
          if (ownerChanged) commitCellOwnerMap(nextOwners);
        }
      }
      return {
        nextPinned,
        nextCollapsed: collapsedChanged ? nextCollapsed : new Set(prevCollapsed),
      };
    },
    [commitCellOwnerMap, commitPinnedByLayout, pruneWeighedSelectionsForAlive],
  );

  /** 草稿归零 0ms 当帧同步剪枝：立即移除正文卡、归档未存变动、断开旧检查点链并写入严格 clearAllBatch 墓碑。 */
  const clearBodyNodesImmediately = useCallback(
    (preClearBody: string) => {
      const prePruneGraph = graphRef.current;
      const prePrunePinned = pinnedRef.current;
      const prePruneCollapsed = collapsedRef.current;
      const preClearCkptId = activeCkptRef.current;
      if (prePruneGraph.nodes.length === 0 && prePruneGraph.edges.length === 0) {
        if (preClearCkptId !== null) {
          lastClearedCkptIdRef.current = preClearCkptId;
          activeCkptRef.current = null;
          setActiveCkptId(null);
        }
        lastStreamedBodyRef.current = '';
        lastSyncedBodyRef.current = '';
        setSyncedBody('');
        clearCellOwnerMap();
        setTelemetry((prev) => resetTelemetryToIdle(prev));
        return;
      }

      const preActiveCkpt = checkpointsRef.current.find((c) => c.ckpt_id === preClearCkptId);
      const archivePromise = preClearBody.trim()
        ? archiveSnapshotSilently(preClearBody, prePruneGraph, prePrunePinned)
        : Promise.resolve();
      const pruned = pruneGraphForText(prePruneGraph, '');
      if (pruned.changed) {
        if (pruned.removedNodeIds.length > 0) {
          tombstonesRef.current = capturePrunedTombstones({
            existing: tombstonesRef.current,
            prevGraph: prePruneGraph,
            prevPinned: prePrunePinned,
            prevCollapsed: prePruneCollapsed,
            removedNodeIds: pruned.removedNodeIds,
            prevBody: preClearBody,
            postBody: '',
            clearAllBatch: true,
          });
        }
        graphRef.current = pruned.graph;
        setGraph(pruned.graph);
        if (pruned.graph.nodes.length === 0) {
          commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
          collapsedRef.current = new Set();
          setCollapsedNodeIds(new Set());
          setSidecarHints([]);
          pruneWeighedSelectionsForAlive(new Set());
          clearCellOwnerMap();
          // 整张画布清空后立即断开旧检查点祖先链，下次输入新内容从干净根分支出发（历史检查点仍保留可回退）
          lastClearedCkptIdRef.current = preClearCkptId;
          activeCkptRef.current = null;
          setActiveCkptId(null);
        } else {
          if (pruned.removedNodeIds.length > 0) {
            cleanupMetadataForRemovedNodes(pruned.removedNodeIds, prePrunePinned, prePruneCollapsed);
          }
          persistPrunedCheckpoint('', pruned.graph, archivePromise);
        }
      } else if (
        pruned.graph.nodes.length > 0 &&
        preActiveCkpt &&
        preActiveCkpt.diary_body_snapshot.trim().length > 0
      ) {
        persistPrunedCheckpoint('', pruned.graph, archivePromise);
      }
      lastStreamedBodyRef.current = '';
      lastSyncedBodyRef.current = '';
      setSyncedBody('');
      setTelemetry((prev) =>
        graphRef.current.nodes.length > 0
          ? { ...prev, phase: 'ready', errorMessage: null }
          : resetTelemetryToIdle(prev),
      );
    },
    [
      archiveSnapshotSilently,
      cleanupMetadataForRemovedNodes,
      clearCellOwnerMap,
      commitPinnedByLayout,
      persistPrunedCheckpoint,
      pruneWeighedSelectionsForAlive,
    ],
  );

  /** 核心同步执行器：既供自动伴写防抖调用，也供 Jupyter 手动运行 / Shift+Enter / Cmd+Enter 立即触发。 */
  const executeStreamSync = useCallback(
    (options: {
      bodyText: string;
      requestSeq: number;
      targetCellId?: string | null;
      explicitTargetCell?: boolean;
      prunedLocallyHint?: boolean;
      bypassIncompleteSkip?: boolean;
    }) => {
      const syncText = options.bodyText;
      const trimmed = syncText.trim();
      const baselineBody = lastSyncedBodyRef.current || lastStreamedBodyRef.current;
      const deletionDiff =
        trimmed.length === 0
          ? detectTextDeletion(baselineBody, '')
          : baselineBody.length > 0
            ? detectTextDeletion(baselineBody, syncText)
            : {
                hasRemovalOrEdit: false,
                hasSubstantialRemoval: false,
                pureDeletion: false,
                netRemovedChars: 0,
                removedChars: 0,
                addedChars: nonWhitespaceLength(syncText),
              };
      const bodyHasRemovalOrEdit = trimmed.length === 0 || deletionDiff.hasRemovalOrEdit;

      if (trimmed.length === 0) {
        clearBodyNodesImmediately(baselineBody || lastStreamedBodyRef.current);
        return;
      }

      let workingGraph = graphRef.current;
      let workingPinned = pinnedRef.current;
      let workingCollapsed = collapsedRef.current;
      let prunedLocally = Boolean(options.prunedLocallyHint);
      let resetCkptChainForRewrite = false;

      // 阶段 A：尝试从 20 秒内存墓碑原位复活（覆盖 Cmd+Z 撤销与单句挪段）
      if (tombstonesRef.current.length > 0) {
        const restored = restoreGraphFromTombstones({
          graph: workingGraph,
          pinnedPositions: workingPinned,
          collapsedNodeIds: workingCollapsed,
          rawText: syncText,
          tombstones: tombstonesRef.current,
        });
        tombstonesRef.current = restored.remainingTombstones;
        if (restored.changed) {
          workingGraph = restored.graph;
          workingPinned = restored.pinnedPositions;
          workingCollapsed = restored.collapsedNodeIds;
          graphRef.current = workingGraph;
          collapsedRef.current = workingCollapsed;
          setGraph(workingGraph);
          commitPinsForCurrentLayout(workingPinned);
          setCollapsedNodeIds(workingCollapsed);
          if (restored.fullyCovered) {
            if (activeCkptRef.current === null && lastClearedCkptIdRef.current) {
              activeCkptRef.current = lastClearedCkptIdRef.current;
              setActiveCkptId(lastClearedCkptIdRef.current);
              lastClearedCkptIdRef.current = null;
            }
            lastStreamedBodyRef.current = syncText;
            lastSyncedBodyRef.current = syncText;
            setSyncedBody(syncText);
            setTelemetry((prev) => ({
              ...prev,
              phase: workingGraph.nodes.length > 0 ? 'ready' : 'idle',
              errorMessage: null,
            }));
            const activeCkpt = checkpointsRef.current.find(
              (c) => c.ckpt_id === activeCkptRef.current,
            );
            const activeIds = new Set(activeCkpt?.graph.nodes.map((n) => n.id) ?? []);
            const restoredIdsDiffers =
              Boolean(activeCkpt) &&
              (activeIds.size !== workingGraph.nodes.length ||
                workingGraph.nodes.some((n) => !activeIds.has(n.id)));
            if (isApiAvailable() && diaryId && restoredIdsDiffers && workingGraph.nodes.length > 0) {
              const wire = serializeGraphForWire(workingGraph, workingPinned);
              void saveManualCheckpoint({
                diary_id: diaryId,
                parent_ckpt_id: activeCkptRef.current,
                diary_body_snapshot: syncText,
                graph: wire,
                metrics: {
                  effort: 'off',
                  thinking_move: 'framing',
                  cache_hit: Boolean(activeCkptRef.current),
                  ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
                },
              })
                .then((created) => {
                  if (diaryIdRef.current !== diaryId) return;
                  setActiveCkptId(created.ckpt_id);
                  activeCkptRef.current = created.ckpt_id;
                  setCheckpoints((prev) => {
                    const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
                    return [...filtered, created];
                  });
                })
                .catch(() => {});
            }
            return;
          }
        }
      }

      // 阶段 B：前端零延迟 Diff 剪枝（整篇 100% 覆盖重写时也立即剪净旧正文卡并自动断链开新分支）
      if (bodyHasRemovalOrEdit && workingGraph.nodes.length > 0) {
        const prePruneGraph = workingGraph;
        const prePrunePinned = workingPinned;
        const prePruneCollapsed = workingCollapsed;
        const pruned = pruneGraphForText(workingGraph, syncText);
        if (pruned.changed) {
          if (pruned.removedNodeIds.length > 0 && pruned.graph.nodes.length === 0) {
            archiveSnapshotSilently(
              baselineBody || lastStreamedBodyRef.current,
              prePruneGraph,
              prePrunePinned,
            );
            resetCkptChainForRewrite = true;
          }
          workingGraph = pruned.graph;
          graphRef.current = workingGraph;
          setGraph(workingGraph);
          if (pruned.removedNodeIds.length > 0) {
            prunedLocally = true;
            tombstonesRef.current = capturePrunedTombstones({
              existing: tombstonesRef.current,
              prevGraph: prePruneGraph,
              prevPinned: prePrunePinned,
              prevCollapsed: prePruneCollapsed,
              removedNodeIds: pruned.removedNodeIds,
              prevBody: baselineBody || lastStreamedBodyRef.current,
              postBody: syncText,
              clearAllBatch: false,
            });
            const cleaned = cleanupMetadataForRemovedNodes(
              pruned.removedNodeIds,
              workingPinned,
              workingCollapsed,
            );
            workingPinned = cleaned.nextPinned;
            workingCollapsed = cleaned.nextCollapsed;
          }
        }
      } else if (workingGraph.nodes.length > 0) {
        // 纯句中插入同样需重锚或清除失配 evidence，防止旧偏移继续发往后端并落盘
        const realigned = reanchorGraphEvidenceForText(workingGraph, syncText);
        if (realigned.changed) {
          const liveCells = cellsRef.current;
          if (liveCells && liveCells.length > 0) {
            const { cellIdByNodeId } = buildCellNodeIndex(
              workingGraph,
              computeCellSpans(liveCells),
              cellOwnerMapRef.current,
            );
            const nextOwners = new Map(cellOwnerMapRef.current);
            let ownerChanged = false;
            const prevById = new Map(workingGraph.nodes.map((n) => [n.id, n]));
            for (const nextNode of realigned.graph.nodes) {
              const prevNode = prevById.get(nextNode.id);
              const prevCid = cellIdByNodeId.get(nextNode.id);
              if (
                prevNode?.evidence &&
                prevNode.evidence.source_type !== 'inbox_doc' &&
                !nextNode.evidence &&
                prevCid &&
                nextOwners.get(nextNode.id) !== prevCid
              ) {
                nextOwners.set(nextNode.id, prevCid);
                ownerChanged = true;
              }
            }
            if (ownerChanged) {
              commitCellOwnerMap(nextOwners);
            }
          }
          workingGraph = realigned.graph;
          graphRef.current = workingGraph;
          setGraph(workingGraph);
          prunedLocally = true;
        }
      }

      if (resetCkptChainForRewrite) {
        lastClearedCkptIdRef.current = activeCkptRef.current;
        activeCkptRef.current = null;
        setActiveCkptId(null);
        clearCellOwnerMap();
      }

      // 若删到不足 6 字且画布已被本地清空，无需再调用后端模型
      if (trimmed.length < 6 && workingGraph.nodes.length === 0 && !options.bypassIncompleteSkip) {
        lastStreamedBodyRef.current = syncText;
        lastSyncedBodyRef.current = syncText;
        setSyncedBody(syncText);
        setTelemetry((prev) => ({
          ...prev,
          phase: 'idle',
          errorMessage: null,
        }));
        return;
      }

      if (!isApiAvailable()) {
        return;
      }

      const controller = new AbortController();
      abortRef.current = controller;
      const wireGraph = serializeGraphForWire(workingGraph, workingPinned);
      const prevBodyForSync = resetCkptChainForRewrite
        ? ''
        : lastSyncedBodyRef.current || lastStreamedBodyRef.current;
      const fallbackCellId = options.targetCellId ?? activeCellIdRef.current ?? null;
      const liveCells = cellsRef.current;
      const singleEditedCellId =
        !options.explicitTargetCell && liveCells && liveCells.length > 0
          ? resolveSingleEditedCellId(prevBodyForSync, syncText, computeCellSpans(liveCells))
          : null;
      const runCellId = options.explicitTargetCell
        ? fallbackCellId
        : singleEditedCellId ?? fallbackCellId;
      activeRunCellIdRef.current = runCellId;
      activeRunSingleCellRef.current = options.explicitTargetCell
        ? Boolean(runCellId)
        : liveCells && liveCells.length > 1
          ? singleEditedCellId !== null
          : Boolean(runCellId);
      setRunningCellId(runCellId);

      setTelemetry((prev) => ({
        ...prev,
        phase: 'gating',
        errorMessage: null,
      }));
      const streamBatchId = (generationBatchRef.current += 1);
      const batchNodeIds: string[] = [];
      const batchParentIds = new Set<string>();
      const preStreamSyncedBody = lastSyncedBodyRef.current;
      let sawStreamError = false;

      void streamThinkingGraph(
        {
          diary_id: diaryId,
          diary_date: diaryDate,
          parent_ckpt_id: resetCkptChainForRewrite ? null : activeCkptRef.current,
          body: syncText,
          prev_body: prevBodyForSync,
          current_graph: wireGraph,
          seq: options.requestSeq,
          auto_checkpoint: true,
          pruned_locally: prunedLocally,
          mood: moodRef.current,
          energy: energyRef.current,
        },
        {
          onGate: (gate) => {
            if (gate.seq !== latestSeqRef.current || controller.signal.aborted) return;
            lastGatePredictionRef.current = {
              should_update: gate.should_update,
              complexity: gate.complexity,
              thinking_move: gate.thinking_move,
              need_rag: gate.need_rag,
              label_mass: gate.label_mass,
              effort: gate.effort,
              fallback: gate.fallback,
            };
            setTelemetry((prev) => ({
              ...prev,
              phase: gate.should_update ? 'streaming' : 'ready',
              gateMs: gate.gate_ms,
              effort: gate.effort,
              thinkingMove: gate.thinking_move,
              entryMode: gate.entry_mode ?? prev.entryMode,
              topology:
                gate.topology ??
                (gate.entry_mode
                  ? resolveTopologyFromEntryMode(gate.entry_mode)
                  : prev.topology),
              topologySource: gate.topology_source ?? prev.topologySource,
              siblingOrder:
                gate.sibling_order ??
                (gate.topology
                  ? TOPOLOGY_TO_SIBLING_ORDER[gate.topology]
                  : gate.entry_mode
                    ? TOPOLOGY_TO_SIBLING_ORDER[resolveTopologyFromEntryMode(gate.entry_mode)]
                    : prev.siblingOrder),
              fallback: gate.fallback,
              gatePulseKey: prev.gatePulseKey + 1,
              errorMessage: null,
            }));
          },
          onContext: (ctx) => {
            if (ctx.seq !== latestSeqRef.current || controller.signal.aborted) return;
            setTelemetry((prev) => ({
              ...prev,
              profileActive: ctx.profile_active,
              activeKb: ctx.active_kb,
            }));
          },
          onGraphOp: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            lastSyncedBodyRef.current = syncText;
            const prevGraphSnapshot = graphRef.current;
            const existedNode =
              evt.op.op === 'upsert_node'
                ? prevGraphSnapshot.nodes.find((n) => n.id === evt.op.id)
                : undefined;
            const existedBefore = Boolean(existedNode);
            const nextGraph = applyGraphOpClient(prevGraphSnapshot, evt.op);
            graphRef.current = nextGraph;
            setGraph(nextGraph);
            if (evt.op.op === 'remove_node') {
              pruneWeighedSelectionsForAlive(new Set(nextGraph.nodes.map((n) => n.id)), nextGraph);
            }
            if (evt.op.op === 'upsert_node') {
              if (!existedBefore) {
                playUiSound('card_spawn', { passive: true });
              }
              const ownerCellId = activeRunCellIdRef.current;
              const opHasQuote = Boolean(evt.op.evidence?.quote?.trim());
              if (
                existedNode?.evidence &&
                existedNode.evidence.source_type !== 'inbox_doc' &&
                !opHasQuote &&
                (!evt.op.origin || evt.op.origin === 'body') &&
                evt.op.kind !== 'source'
              ) {
                const liveCells = cellsRef.current;
                if (liveCells && liveCells.length > 0) {
                  const prevCid = buildCellNodeIndex(
                    prevGraphSnapshot,
                    computeCellSpans(liveCells),
                    cellOwnerMapRef.current,
                  ).cellIdByNodeId.get(evt.op.id);
                  if (prevCid && cellOwnerMapRef.current.get(evt.op.id) !== prevCid) {
                    const nextOwners = new Map(cellOwnerMapRef.current);
                    nextOwners.set(evt.op.id, prevCid);
                    commitCellOwnerMap(nextOwners);
                  }
                }
              } else if (
                ownerCellId &&
                !existedBefore &&
                activeRunSingleCellRef.current &&
                (!evt.op.origin || evt.op.origin === 'body') &&
                evt.op.kind !== 'source' &&
                !opHasQuote
              ) {
                const nextOwners = new Map(cellOwnerMapRef.current);
                if (nextOwners.get(evt.op.id) !== ownerCellId) {
                  nextOwners.set(evt.op.id, ownerCellId);
                  commitCellOwnerMap(nextOwners);
                }
              }
              if (lastGatePredictionRef.current) {
                nodeGatePredictionRef.current.set(evt.op.id, lastGatePredictionRef.current);
              }
              if (pendingPrunesRef.current.length > 0) {
                retractMatchingNoisePrunes('regenerate', {
                  quote: evt.op.evidence?.quote ?? null,
                  nodeId: evt.op.id,
                  parentNodeId: evt.op.parent_id,
                  issueNodeId: evt.op.kind === 'issue' ? evt.op.id : evt.op.parent_id,
                  notifyServer: false,
                });
              }
              if (!batchNodeIds.includes(evt.op.id)) {
                batchNodeIds.push(evt.op.id);
              }
              if (evt.op.parent_id) {
                batchParentIds.add(evt.op.parent_id);
              }
              emitGenerationFocus({
                batchId: streamBatchId,
                anchorNodeId: evt.op.parent_id,
                latestNodeId: evt.op.id,
                focusNodeIds: [...Array.from(batchParentIds), ...batchNodeIds],
                explicitNodeAction: false,
              });
            }
            if (evt.op.op === 'remove_node') {
              const aliveIds = new Set(nextGraph.nodes.map((n) => n.id));
              const nextByLayout = prunePinnedPositionsByLayout(pinnedByLayoutRef.current, aliveIds);
              if (nextByLayout !== pinnedByLayoutRef.current) {
                if (readStoredPinnedPositionsByLayout(diaryIdRef.current) !== null) {
                  persistPinnedByLayout(nextByLayout);
                } else {
                  commitPinnedByLayout(nextByLayout);
                }
              }
              if (cellOwnerMapRef.current.size > 0) {
                const nextOwners = new Map(cellOwnerMapRef.current);
                let ownerChanged = false;
                for (const id of Array.from(nextOwners.keys())) {
                  if (!aliveIds.has(id)) {
                    nextOwners.delete(id);
                    ownerChanged = true;
                  }
                }
                if (ownerChanged) commitCellOwnerMap(nextOwners);
              }
              setSidecarHints((prev) =>
                prev.filter((h) => !h.target_node_id || aliveIds.has(h.target_node_id)),
              );
            }
            setTelemetry((prev) => ({
              ...prev,
              phase: 'streaming',
              tokPerSec: evt.tok_per_sec,
            }));
          },
          onRagHint: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            setSidecarHints((prev) => {
              if (prev.some((h) => h.ref_id === evt.hint.ref_id)) return prev;
              return [...prev, evt.hint];
            });
          },
          onCheckpoint: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            const ckpt = evt.checkpoint;
            activeCkptRef.current = ckpt.ckpt_id;
            setActiveCkptId(ckpt.ckpt_id);
            setCheckpoints((prev) => {
              const filtered = prev
                .filter((item) => item.ckpt_id !== ckpt.ckpt_id)
                .map((item) =>
                  ckpt.parent_ckpt_id === null && item.status === 'active'
                    ? {
                        ...item,
                        status: 'archived' as const,
                        archive_note: item.archive_note ?? '重置或重写前自动归档',
                      }
                    : item,
                );
              return [...filtered, ckpt];
            });
            setTelemetry((prev) => ({
              ...prev,
              cacheHit: Boolean(ckpt.metrics.cache_hit),
            }));
          },
          onError: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            sawStreamError = true;
            lastSyncedBodyRef.current = preStreamSyncedBody;
            setTelemetry((prev) => ({
              ...prev,
              phase: 'error',
              errorMessage: evt.message,
            }));
          },
          onDone: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            const syncAction = resolveStreamDoneSyncAction(evt, sawStreamError);
            if (syncAction.commitStreamed) {
              lastStreamedBodyRef.current = syncText;
            }
            if (syncAction.commitSynced) {
              lastSyncedBodyRef.current = syncText;
              setSyncedBody(syncText);
            }
            if (!syncAction.isFailed && evt.ckpt_id) {
              activeCkptRef.current = evt.ckpt_id;
              setActiveCkptId(evt.ckpt_id);
            }
            if (typeof evt.generator_model === 'string' && evt.generator_model.trim()) {
              generatorModelRef.current = evt.generator_model.trim();
            }
            if (
              !syncAction.isFailed &&
              typeof evt.board_title === 'string' &&
              evt.board_title.trim()
            ) {
              onBoardTitleSuggestedRef.current?.(evt.board_title.trim());
            }
            if (
              !syncAction.isFailed &&
              !evt.skipped &&
              evt.ops_count > 0 &&
              recentCapturedPrunesRef.current.length > 0
            ) {
              bumpRoutingCasesVersion();
            }
            activeRunCellIdRef.current = null;
            setRunningCellId(null);
            setTelemetry((prev) => ({
              ...prev,
              phase: syncAction.isFailed || prev.phase === 'error' ? 'error' : 'ready',
              tokPerSec:
                typeof evt.tok_per_sec === 'number' && evt.tok_per_sec > 0
                  ? evt.tok_per_sec
                  : prev.tokPerSec,
            }));
            if (abortRef.current === controller) {
              abortRef.current = null;
            }
          },
        },
        controller.signal,
      ).catch((error: unknown) => {
        if (controller.signal.aborted || options.requestSeq !== latestSeqRef.current) return;
        activeRunCellIdRef.current = null;
        setRunningCellId(null);
        const msg =
          error instanceof Error ? error.message : '实时思考图谱连接中断';
        setTelemetry((prev) => ({
          ...prev,
          phase: 'error',
          errorMessage: msg,
        }));
      });
    },
    [
      diaryId,
      diaryDate,
      clearBodyNodesImmediately,
      archiveSnapshotSilently,
      cleanupMetadataForRemovedNodes,
      clearCellOwnerMap,
      commitCellOwnerMap,
      retractMatchingNoisePrunes,
      emitGenerationFocus,
      bumpRoutingCasesVersion,
    ],
  );

  /** 手动立即运行同步（供 Shift+Enter / Cmd+Enter / 单格 ▶ 按钮调用，无视 manualMode 门禁）。 */
  const runSyncNow = useCallback(
    (options?: { targetCellId?: string | null; bodyOverride?: string }) => {
      if (!enabled || !readyRef.current || composing) return;
      preemptInFlight();
      const targetBody = options?.bodyOverride ?? textRef.current;
      if (targetBody !== textRef.current && targetBody.trim().length > 0 && isApiAvailable()) {
        skipPreemptForBodyRef.current = targetBody;
      }
      const reqSeq = latestSeqRef.current;
      executeStreamSync({
        bodyText: targetBody,
        requestSeq: reqSeq,
        targetCellId: options?.targetCellId ?? activeCellIdRef.current,
        explicitTargetCell: Boolean(options?.targetCellId),
        bypassIncompleteSkip: targetBody.trim().length > 0,
      });
    },
    [enabled, composing, preemptInFlight, executeStreamSync],
  );

  /** 按思考格区间 0ms 确定性剪枝（清格 / 删格 / 单格大幅覆盖重写）并写入 20 秒本地墓碑。 */
  const applyCellPruneLocal = useCallback(
    (params: {
      prevSpans: readonly ThinkingCellSpan[];
      nextSpans: readonly ThinkingCellSpan[];
      nextBody: string;
      changedCellId: string;
      action: 'clear' | 'delete' | 'replace';
      prevBody: string;
    }): string[] => {
      const prePruneGraph = graphRef.current;
      const prePrunePinned = pinnedRef.current;
      const prePruneCollapsed = collapsedRef.current;
      if (prePruneGraph.nodes.length === 0) return [];

      const pruned = pruneGraphForCellChange({
        graph: prePruneGraph,
        prevSpans: params.prevSpans,
        nextSpans: params.nextSpans,
        nextBody: params.nextBody,
        changedCellId: params.changedCellId,
        action: params.action,
        cellOwnerMap: cellOwnerMapRef.current,
      });
      if (!pruned.changed) return [];

      if (pruned.removedNodeIds.length > 0) {
        tombstonesRef.current = capturePrunedTombstones({
          existing: tombstonesRef.current,
          prevGraph: prePruneGraph,
          prevPinned: prePrunePinned,
          prevCollapsed: prePruneCollapsed,
          removedNodeIds: pruned.removedNodeIds,
          prevBody: params.prevBody,
          postBody: params.nextBody,
          clearAllBatch: !params.nextBody.trim(),
        });
      }

      graphRef.current = pruned.graph;
      setGraph(pruned.graph);
      commitCellOwnerMap(pruned.nextOwnerMap);

      if (pruned.removedNodeIds.length > 0) {
        cleanupMetadataForRemovedNodes(
          pruned.removedNodeIds,
          prePrunePinned,
          prePruneCollapsed,
        );
      }
      if (pruned.graph.nodes.length === 0) {
        lastClearedCkptIdRef.current = activeCkptRef.current;
        activeCkptRef.current = null;
        setActiveCkptId(null);
      }
      // 删格/清格持久化轻量检查点：涵盖手动模式（含删空思考格），以及自动模式下删除已清空空思考格引发的下游偏移重锚
      const shouldPersistPruneCheckpoint =
        (params.action === 'clear' || params.action === 'delete') &&
        isApiAvailable() &&
        Boolean(diaryId) &&
        pruned.graph.nodes.length > 0 &&
        (manualModeRef.current
          ? pruned.removedNodeIds.length > 0 || pruned.changed
          : pruned.removedNodeIds.length === 0 && pruned.changed && Boolean(activeCkptRef.current));
      if (shouldPersistPruneCheckpoint) {
        if (!manualModeRef.current && pruned.removedNodeIds.length === 0) {
          preemptInFlight();
        }
        persistPrunedCheckpoint(params.nextBody, pruned.graph);
      }
      return pruned.removedNodeIds;
    },
    [diaryId, commitCellOwnerMap, cleanupMetadataForRemovedNodes, preemptInFlight, persistPrunedCheckpoint],
  );

  /** 普通格内打字导致前序格字数变化时，实时平移后续思考格的原文证据偏移。 */
  const shiftEvidenceForCellEditLocal = useCallback(
    (params: {
      prevSpans: readonly ThinkingCellSpan[];
      nextSpans: readonly ThinkingCellSpan[];
      nextBody: string;
    }) => {
      const shifted = shiftGraphEvidenceForCellEdit({
        graph: graphRef.current,
        prevSpans: params.prevSpans,
        nextSpans: params.nextSpans,
        nextBody: params.nextBody,
        cellOwnerMap: cellOwnerMapRef.current,
      });
      if (shifted.changed) {
        graphRef.current = shifted.graph;
        setGraph(shifted.graph);
      }
      if (shifted.ownerMapChanged) {
        commitCellOwnerMap(shifted.nextOwnerMap);
      }
    },
    [commitCellOwnerMap],
  );

  /** 全文视图编辑时按公共前后缀增量重锚下游卡片证据偏移（手动/自动模式均即时生效）。 */
  const reanchorEvidenceForFullTextLocal = useCallback(
    (params: { prevBody: string; nextBody: string }) => {
      const realigned = reanchorGraphEvidenceForTextEdit(
        graphRef.current,
        params.prevBody,
        params.nextBody,
      );
      if (realigned.changed) {
        graphRef.current = realigned.graph;
        setGraph(realigned.graph);
      }
    },
    [],
  );

  /** 显式「归档并清空画布」：先保存历史检查点（含未推演草稿正文），再清掉正文/手改/发散卡片并断开旧检查点链。 */
  const archiveAndResetCanvas = useCallback(
    async (options?: { keepSources?: boolean; bodySnapshot?: string }) => {
      const keepSources = options?.keepSources ?? true;
      const bodySnapshot = options?.bodySnapshot ?? textRef.current;
      preemptInFlight();
      const prevGraph = graphRef.current;
      const prevPinned = pinnedRef.current;
      if (isApiAvailable() && diaryId) {
        const activeCkpt = checkpointsRef.current.find((c) => c.ckpt_id === activeCkptRef.current);
        if (
          shouldArchiveBeforeReset({
            body: bodySnapshot,
            graph: prevGraph,
            activeCheckpoint: activeCkpt,
            lastArchivedSignature: lastClearArchiveSigRef.current,
          })
        ) {
          const sig = computeArchiveSnapshotSignature(bodySnapshot, prevGraph);
          try {
            const created = await saveManualCheckpoint({
              diary_id: diaryId,
              parent_ckpt_id: activeCkptRef.current,
              diary_body_snapshot: bodySnapshot,
              graph: serializeGraphForWire(prevGraph, prevPinned),
              metrics: {
                gate_ms: telemetry.gateMs ?? undefined,
                effort: telemetry.effort,
                thinking_move: telemetry.thinkingMove,
                entry_mode: telemetry.entryMode,
                topology: telemetry.topology,
                topology_source: telemetry.topologySource,
                sibling_order: telemetry.siblingOrder,
                tok_per_sec: telemetry.tokPerSec ?? undefined,
                cache_hit: Boolean(activeCkptRef.current),
                ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
              },
            });
            lastClearArchiveSigRef.current = sig;
            setCheckpoints((prev) => {
              const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
              return [...filtered, created];
            });
          } catch {
            // 归档失败不阻断本地重置
          }
        }
      }

      const keptNodes = keepSources
        ? prevGraph.nodes
            .filter((n) => n.kind === 'source')
            .map((n) => (n.parent_id ? { ...n, parent_id: null } : n))
        : [];
      const keptIds = new Set(keptNodes.map((n) => n.id));
      const keptEdges = prevGraph.edges.filter((e) => keptIds.has(e.from) && keptIds.has(e.to));
      const nextGraph: ThinkingGraphState = { nodes: keptNodes, edges: keptEdges };

      tombstonesRef.current = [];
      lastDeletionRef.current = null;
      setDeletionUndo(null);
      clearCellOwnerMap();
      graphRef.current = nextGraph;
      setGraph(nextGraph);

      if (keptIds.size === 0) {
        clearStoredPinnedPositionsByLayout(diaryIdRef.current);
        commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
      } else {
        const nextByLayout = prunePinnedPositionsByLayout(pinnedByLayoutRef.current, keptIds);
        if (nextByLayout !== pinnedByLayoutRef.current) {
          if (readStoredPinnedPositionsByLayout(diaryIdRef.current) !== null) {
            persistPinnedByLayout(nextByLayout);
          } else {
            commitPinnedByLayout(nextByLayout);
          }
        }
      }
      pruneWeighedSelectionsForAlive(keptIds, nextGraph);
      collapsedRef.current = new Set();
      setCollapsedNodeIds(new Set());
      setFocusedNodeId(null);
      setSidecarHints([]);
      lastClearedCkptIdRef.current = null;
      activeCkptRef.current = null;
      setActiveCkptId(null);
      lastStreamedBodyRef.current = '';
      lastSyncedBodyRef.current = '';
      setSyncedBody('');
      setTelemetry((prev) =>
        keptNodes.length > 0
          ? { ...prev, phase: 'ready', errorMessage: null }
          : resetTelemetryToIdle(prev),
      );
      playUiSound('delete');
    },
    [diaryId, preemptInFlight, telemetry, clearCellOwnerMap, commitPinnedByLayout, pruneWeighedSelectionsForAlive],
  );

  // 正文归零 0ms 当帧剪枝断链；非空时在自动伴写模式下按双速自适应防抖触发 executeStreamSync；
  // 手动运行模式下仅保留清空即时消卡与 Cmd+Z 整篇墓碑复活，绝不自动发起模型请求。
  // 注意：windowActive 仅用于暂停装饰动效，绝不因窗口失焦误杀正在生成的流式卡片
  useEffect(() => {
    // 刚由思考格运行并同步追加空白格时，跳过该次由分隔符引起的无害抢占，避免中断刚发出的流
    if (
      enabled &&
      ready &&
      !composing &&
      skipPreemptForBodyRef.current !== null &&
      text === skipPreemptForBodyRef.current
    ) {
      skipPreemptForBodyRef.current = null;
      return;
    }
    skipPreemptForBodyRef.current = null;
    // 任意新键入/IME 组合立刻抢占取消旧流，但不清空画布上已完整渲染的合法节点
    preemptInFlight();

    if (!enabled || !ready || composing) {
      return;
    }
    if (skipNextAutoTriggerRef.current) {
      skipNextAutoTriggerRef.current = false;
      return;
    }

    const trimmed = text.trim();
    const currentGraph = graphRef.current;
    const baselineBody = lastSyncedBodyRef.current || lastStreamedBodyRef.current;

    // 1) 正文清空：绕过 350ms 防抖，0ms 当帧立即清理全部正文卡片并断开旧检查点祖先链
    //    （手动模式下同样即时生效；非正文来源的手改/发散/文献节点保持受保护）
    if (trimmed.length === 0) {
      clearBodyNodesImmediately(baselineBody || lastStreamedBodyRef.current);
      return;
    }

    const canRestoreTombstone = hasMatchingPrunedTombstone(
      tombstonesRef.current,
      currentGraph,
      text,
    );

    // 2) 手动运行模式：不自动发起流式推理，仅允许整篇 Cmd+Z 撤销时无模型开销原位复活墓碑
    if (manualMode) {
      if (canRestoreTombstone) {
        const restored = restoreGraphFromTombstones({
          graph: graphRef.current,
          pinnedPositions: pinnedRef.current,
          collapsedNodeIds: collapsedRef.current,
          rawText: text,
          tombstones: tombstonesRef.current,
        });
        if (restored.changed && restored.fullyCovered) {
          tombstonesRef.current = restored.remainingTombstones;
          graphRef.current = restored.graph;
          collapsedRef.current = restored.collapsedNodeIds;
          setGraph(restored.graph);
          commitPinsForCurrentLayout(restored.pinnedPositions);
          setCollapsedNodeIds(restored.collapsedNodeIds);
          if (activeCkptRef.current === null && lastClearedCkptIdRef.current) {
            activeCkptRef.current = lastClearedCkptIdRef.current;
            setActiveCkptId(lastClearedCkptIdRef.current);
            lastClearedCkptIdRef.current = null;
          }
          lastStreamedBodyRef.current = text;
          lastSyncedBodyRef.current = text;
          setSyncedBody(text);
          setTelemetry((prev) => ({
            ...prev,
            phase: restored.graph.nodes.length > 0 ? 'ready' : 'idle',
            errorMessage: null,
          }));
        }
      }
      return;
    }

    const deletionDiff =
      baselineBody.length > 0
        ? detectTextDeletion(baselineBody, text)
        : {
            hasRemovalOrEdit: false,
            hasSubstantialRemoval: false,
            pureDeletion: false,
            netRemovedChars: 0,
            removedChars: 0,
            addedChars: nonWhitespaceLength(text),
          };
    const bodyHasRemovalOrEdit = deletionDiff.hasRemovalOrEdit;

    // 3) 非空但不足 6 字：仅在已有卡片且存在删改或可复活墓碑时触发同步
    if (
      trimmed.length < 6 &&
      !(bodyHasRemovalOrEdit && currentGraph.nodes.length > 0) &&
      !canRestoreTombstone
    ) {
      return;
    }
    if (
      text === lastStreamedBodyRef.current &&
      currentGraph.nodes.length > 0 &&
      !canRestoreTombstone
    ) {
      return;
    }
    // 纯空白/换行增删（如新增或删除已清空的空白思考格）：绝不触发网关或模型重推前序未修改格；
    // 若已造成后端检查点与当前正文之间的 evidence 偏移或切片失效，则持久化一次轻量重锚检查点。
    if (
      baselineBody.length > 0 &&
      currentGraph.nodes.length > 0 &&
      !bodyHasRemovalOrEdit &&
      deletionDiff.addedChars === 0 &&
      !canRestoreTombstone
    ) {
      const activeCkpt = activeCkptRef.current
        ? checkpointsRef.current.find((c) => c.ckpt_id === activeCkptRef.current)
        : undefined;
      if (
        activeCkpt &&
        needsWhitespaceReanchorPersist({
          checkpointBody: activeCkpt.diary_body_snapshot,
          checkpointGraph: activeCkpt.graph,
          currentGraph,
          currentBody: text,
        })
      ) {
        persistPrunedCheckpoint(text, currentGraph);
      }
      lastStreamedBodyRef.current = text;
      lastSyncedBodyRef.current = text;
      setSyncedBody(text);
      return;
    }

    const runtimeHint = {
      runtimeMode: capabilitiesRef.current.runtime_mode,
      primaryIsLocal: capabilitiesRef.current.primary_is_local,
    };
    if (
      shouldDeferCloudIncrementalSync({
        text,
        addedChars: deletionDiff.addedChars,
        hasExistingNodes: currentGraph.nodes.length > 0,
        hasRemovalOrEdit: bodyHasRemovalOrEdit,
        canRestoreTombstone,
        hint: runtimeHint,
      })
    ) {
      return;
    }

    if (isApiAvailable()) {
      setTelemetry((prev) => ({
        ...prev,
        phase: 'pending',
        errorMessage: null,
      }));
    }

    const requestSeq = latestSeqRef.current;
    const debounceMs =
      deletionDiff.pureDeletion || canRestoreTombstone
        ? 350
        : computeThinkingDebounceMs(text, runtimeHint);
    const timer = window.setTimeout(() => {
      if (requestSeq !== latestSeqRef.current) return;
      executeStreamSync({
        bodyText: text,
        requestSeq,
        targetCellId: activeCellIdRef.current,
      });
    }, debounceMs);

    return () => {
      window.clearTimeout(timer);
    };
  }, [
    text,
    diaryId,
    diaryDate,
    enabled,
    ready,
    composing,
    manualMode,
    preemptInFlight,
    clearBodyNodesImmediately,
    executeStreamSync,
    persistPrunedCheckpoint,
  ]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      clearPendingPrunes();
    };
  }, [clearPendingPrunes]);

  const pinPosition = useCallback(
    (nodeId: string, pos: Point2D) => {
      const mode = layoutModeRef.current;
      writeStoredPinLayoutScope(diaryIdRef.current, mode);
      persistPinnedByLayout(
        setPinnedPositionInLayout(pinnedByLayoutRef.current, mode, nodeId, pos),
      );
    },
    [persistPinnedByLayout],
  );

  const unlockPin = useCallback(
    (nodeId: string) => {
      persistPinnedByLayout(
        unlockPinInLayout(pinnedByLayoutRef.current, layoutModeRef.current, nodeId),
      );
    },
    [persistPinnedByLayout],
  );

  const resetAllPins = useCallback(() => {
    const mode = layoutModeRef.current;
    const hasMapPins = Object.keys(pinnedRef.current).length > 0;
    const hasNodePins = graphRef.current.nodes.some((n) => n.pinned);
    if (!hasMapPins && !hasNodePins) return;

    persistPinnedByLayout(clearPinsInLayout(pinnedByLayoutRef.current, mode));

    if (hasNodePins) {
      const cleaned: ThinkingGraphState = {
        ...graphRef.current,
        nodes: graphRef.current.nodes.map((n) =>
          n.pinned ? { ...n, pinned: undefined, x: undefined, y: undefined } : n,
        ),
      };
      graphRef.current = cleaned;
      setGraph(cleaned);
    }
  }, [persistPinnedByLayout]);

  const removeNodeLocal = useCallback((nodeId: string) => {
    const nextGraph = applyGraphOpClient(graphRef.current, { op: 'remove_node', id: nodeId });
    graphRef.current = nextGraph;
    setGraph(nextGraph);
    pruneWeighedSelectionsForAlive(new Set(nextGraph.nodes.map((n) => n.id)), nextGraph);
  }, [pruneWeighedSelectionsForAlive]);

  const dismissSidecarHint = useCallback(
    (hintOrRefId: RagHintItem | string, nodeId?: string) => {
      const refId = typeof hintOrRefId === 'string' ? hintOrRefId : hintOrRefId.ref_id;
      setDismissedHintIds((prev) => {
        const next = new Set(prev);
        next.add(refId);
        return next;
      });
      if (typeof hintOrRefId === 'string' || !isApiAvailable() || !diaryId) return;
      const body = textRef.current;
      if (!body.trim()) return;
      const resolvedNodeId = nodeId ?? hintOrRefId.target_node_id ?? 'canvas';
      const targetNode =
        resolvedNodeId !== 'canvas'
          ? graphRef.current.nodes.find((n) => n.id === resolvedNodeId) ?? null
          : null;
      if (targetNode && !isPersonalEligibleNode(targetNode)) return;
      void captureRoutingCase({
        signal_kind: 'sidecar_dismiss',
        diary_id: diaryId,
        node_id: resolvedNodeId,
        ref_id: hintOrRefId.ref_id,
        ref_title: hintOrRefId.title,
        ref_snippet: hintOrRefId.snippet,
        query: body,
        raw_body: body,
        target_node: targetNode,
        ckpt_id: activeCkptRef.current,
        gate_prediction: {
          confidence: hintOrRefId.confidence,
          rel: true,
          relation: hintOrRefId.relation,
          predicted_relation: hintOrRefId.relation,
        },
      })
        .then((res) => {
          if (res.captured) bumpRoutingCasesVersion();
        })
        .catch(() => {
          // 伴随采集失败不打断画布心流
        });
    },
    [diaryId, bumpRoutingCasesVersion],
  );

  const pinSidecarHint = useCallback(
    async (
      hint: RagHintItem,
      options?: { nodeId?: string; relation?: RagRelation },
    ) => {
      let targetCkptId = activeCkptRef.current;
      // 若尚未落库首个 Checkpoint，先将当前画布保存为检查点再挂入显式参考锚点
      if (!targetCkptId) {
        const created = await saveManualCheckpoint({
          diary_id: diaryId,
          parent_ckpt_id: null,
          diary_body_snapshot: text,
          graph: serializeGraphForWire(graphRef.current, pinnedRef.current),
          metrics: {
            effort: telemetry.effort,
            thinking_move: telemetry.thinkingMove,
            ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
          },
        });
        targetCkptId = created.ckpt_id;
        setActiveCkptId(created.ckpt_id);
        setCheckpoints((prev) => [...prev, created]);
      }

      const effectiveRelation: RagRelation = options?.relation ?? hint.relation;
      const resolvedNodeId = options?.nodeId ?? hint.target_node_id ?? null;
      const gatePrediction: Record<string, unknown> = {
        ...(lastGatePredictionRef.current ?? {}),
        confidence: hint.confidence,
        relation: hint.relation,
        predicted_relation: hint.relation,
      };
      const res = await pinSidecarReference({
        ckpt_id: targetCkptId,
        node_id: resolvedNodeId,
        predicted_relation: hint.relation,
        gate_prediction: gatePrediction,
        reference: {
          ref_id: hint.ref_id,
          source_type: hint.source_type,
          title: hint.title,
          snippet: hint.snippet,
          relation: effectiveRelation,
        },
      });
      setCheckpoints((prev) =>
        prev.map((item) =>
          item.ckpt_id === res.checkpoint.ckpt_id ? res.checkpoint : item,
        ),
      );
      playUiSound('pin_adopt');
      bumpRoutingCasesVersion();
    },
    [diaryId, text, telemetry.effort, telemetry.thinkingMove, bumpRoutingCasesVersion],
  );

  const saveCheckpointNow = useCallback(async () => {
    if (savingCheckpoint || !isApiAvailable()) return null;
    preemptInFlight();
    setSavingCheckpoint(true);
    try {
      const liveText = textRef.current;
      const wire = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const created = await saveManualCheckpoint({
        diary_id: diaryId,
        parent_ckpt_id: activeCkptRef.current,
        diary_body_snapshot: liveText,
        graph: wire,
        metrics: {
          gate_ms: telemetry.gateMs ?? undefined,
          effort: telemetry.effort,
          thinking_move: telemetry.thinkingMove,
          entry_mode: telemetry.entryMode,
          topology: telemetry.topology,
          topology_source: telemetry.topologySource,
          sibling_order: telemetry.siblingOrder,
          tok_per_sec: telemetry.tokPerSec ?? undefined,
          cache_hit: Boolean(activeCkptRef.current),
        },
      });
      activeCkptRef.current = created.ckpt_id;
      setActiveCkptId(created.ckpt_id);
      setCheckpoints((prev) => [...prev, created]);
      lastStreamedBodyRef.current = liveText;
      lastSyncedBodyRef.current = liveText;
      playUiSound('milestone');
      return created;
    } finally {
      setSavingCheckpoint(false);
    }
  }, [diaryId, savingCheckpoint, telemetry, preemptInFlight]);

  const rollbackTo = useCallback(
    async (targetCkptId: string, archiveNote?: string) => {
      if (rollingBack || !isApiAvailable()) return null;
      preemptInFlight();
      setRollingBack(true);
      try {
        const res = await rollbackCheckpoint({
          diary_id: diaryId,
          target_ckpt_id: targetCkptId,
          archive_note: archiveNote || null,
        });
        const target = res.active_checkpoint;
        tombstonesRef.current = [];
        lastClearedCkptIdRef.current = null;
        lastClearArchiveSigRef.current = '';
        clearCellOwnerMap();
        // 回退整图替换后，旧的删卡差异已失去参照，撤销入口作废
        lastDeletionRef.current = null;
        setDeletionUndo(null);
        setCheckpoints(res.checkpoints);
        activeCkptRef.current = target.ckpt_id;
        setActiveCkptId(target.ckpt_id);
        graphRef.current = target.graph;
        setGraph(target.graph);
        pruneWeighedSelectionsForAlive(new Set(target.graph.nodes.map((n) => n.id)), target.graph);
        clearStoredPinnedPositionsByLayout(diaryId);
        restorePinnedFromLoadedGraph(target.graph, diaryId);
        const targetCollapsed = new Set(
          target.graph.nodes.filter((n) => n.collapsed).map((n) => n.id),
        );
        collapsedRef.current = targetCollapsed;
        setCollapsedNodeIds(targetCollapsed);
        lastStreamedBodyRef.current = target.diary_body_snapshot;
        lastSyncedBodyRef.current = target.diary_body_snapshot;
        setSyncedBody(target.diary_body_snapshot);
        skipNextAutoTriggerRef.current = target.diary_body_snapshot !== textRef.current;
        setTelemetry((prev) => ({
          ...prev,
          phase: 'ready',
          cacheHit: true,
        }));
        onRestoreBody?.(target.diary_body_snapshot);
        setFitViewNonce((v) => v + 1);
        if (archiveNote && archiveNote.trim() && res.archived_ckpt_ids.length > 0) {
          bumpRoutingCasesVersion();
        }
        playUiSound('milestone');
        return res;
      } finally {
        setRollingBack(false);
      }
    },
    [diaryId, rollingBack, preemptInFlight, onRestoreBody, bumpRoutingCasesVersion, clearCellOwnerMap],
  );

  const visibleHints = useMemo(
    () => sidecarHints.filter((h) => !dismissedHintIds.has(h.ref_id)),
    [sidecarHints, dismissedHintIds],
  );

  const { pinnedRefIds, pinnedRelations } = useMemo(() => {
    const ids = new Set<string>();
    const relations = new Map<string, RagRelation>();
    const active = checkpoints.find((c) => c.ckpt_id === activeCkptId);
    if (active) {
      for (const item of active.pinned_rag) {
        ids.add(item.ref_id);
        relations.set(item.ref_id, item.relation);
      }
    }
    return { pinnedRefIds: ids, pinnedRelations: relations };
  }, [checkpoints, activeCkptId]);

  const reanalyzeWithFreshProfile = useCallback(async () => {
    const body = textRef.current;
    if (!body.trim() || !isApiAvailable()) return;
    preemptInFlight();
    const requestSeq = latestSeqRef.current;
    const controller = new AbortController();
    abortRef.current = controller;

    // 使用最新个人画像与知识库对当前正文重新推演一次，保留画布现有节点平滑更新
    const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
    const streamBatchId = (generationBatchRef.current += 1);
    const batchNodeIds: string[] = [];
    const batchParentIds = new Set<string>();
    setTelemetry((prev) => ({
      ...prev,
      phase: 'gating',
      errorMessage: null,
      activeKb: [],
    }));
    const preReapplySyncedBody = lastSyncedBodyRef.current;
    let sawReapplyError = false;
    try {
      await streamThinkingGraph(
        {
          diary_id: diaryId,
          diary_date: diaryDate,
          parent_ckpt_id: null,
          body,
          prev_body: '',
          current_graph: wireGraph,
          seq: requestSeq,
          auto_checkpoint: true,
          refresh_profile: true,
          mood: moodRef.current,
          energy: energyRef.current,
        },
        {
          onGate: (gate) => {
            if (gate.seq !== latestSeqRef.current || controller.signal.aborted) return;
            lastGatePredictionRef.current = {
              should_update: gate.should_update,
              complexity: gate.complexity,
              thinking_move: gate.thinking_move,
              need_rag: gate.need_rag,
              label_mass: gate.label_mass,
              effort: gate.effort,
              fallback: gate.fallback,
            };
            setTelemetry((prev) => ({
              ...prev,
              phase: gate.should_update ? 'streaming' : 'ready',
              gateMs: gate.gate_ms,
              effort: gate.effort,
              thinkingMove: gate.thinking_move,
              entryMode: gate.entry_mode ?? prev.entryMode,
              topology:
                gate.topology ??
                (gate.entry_mode
                  ? resolveTopologyFromEntryMode(gate.entry_mode)
                  : prev.topology),
              topologySource: gate.topology_source ?? prev.topologySource,
              siblingOrder:
                gate.sibling_order ??
                (gate.topology
                  ? TOPOLOGY_TO_SIBLING_ORDER[gate.topology]
                  : gate.entry_mode
                    ? TOPOLOGY_TO_SIBLING_ORDER[resolveTopologyFromEntryMode(gate.entry_mode)]
                    : prev.siblingOrder),
              fallback: gate.fallback,
              gatePulseKey: prev.gatePulseKey + 1,
              errorMessage: null,
            }));
          },
          onContext: (ctx) => {
            if (ctx.seq !== latestSeqRef.current || controller.signal.aborted) return;
            setTelemetry((prev) => ({
              ...prev,
              profileActive: ctx.profile_active,
              activeKb: ctx.active_kb,
            }));
          },
          onGraphOp: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            lastSyncedBodyRef.current = body;
            const nextGraph = applyGraphOpClient(graphRef.current, evt.op);
            graphRef.current = nextGraph;
            setGraph(nextGraph);
            if (evt.op.op === 'remove_node') {
              pruneWeighedSelectionsForAlive(new Set(nextGraph.nodes.map((n) => n.id)), nextGraph);
            }
            if (evt.op.op === 'upsert_node') {
              if (lastGatePredictionRef.current) {
                nodeGatePredictionRef.current.set(evt.op.id, lastGatePredictionRef.current);
              }
              if (pendingPrunesRef.current.length > 0) {
                retractMatchingNoisePrunes('regenerate', {
                  quote: evt.op.evidence?.quote ?? null,
                  nodeId: evt.op.id,
                  parentNodeId: evt.op.parent_id,
                  issueNodeId: evt.op.kind === 'issue' ? evt.op.id : evt.op.parent_id,
                  notifyServer: false,
                });
              }
              if (!batchNodeIds.includes(evt.op.id)) {
                batchNodeIds.push(evt.op.id);
              }
              if (evt.op.parent_id) {
                batchParentIds.add(evt.op.parent_id);
              }
              emitGenerationFocus({
                batchId: streamBatchId,
                anchorNodeId: evt.op.parent_id,
                latestNodeId: evt.op.id,
                focusNodeIds: [...Array.from(batchParentIds), ...batchNodeIds],
                explicitNodeAction: false,
              });
            }
            setTelemetry((prev) => ({
              ...prev,
              phase: 'streaming',
              tokPerSec: evt.tok_per_sec,
            }));
          },
          onRagHint: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            setSidecarHints((prev) => {
              if (prev.some((h) => h.ref_id === evt.hint.ref_id)) return prev;
              return [...prev, evt.hint];
            });
          },
          onCheckpoint: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            const ckpt = evt.checkpoint;
            setActiveCkptId(ckpt.ckpt_id);
            setCheckpoints((prev) => {
              const filtered = prev
                .filter((item) => item.ckpt_id !== ckpt.ckpt_id)
                .map((item) =>
                  ckpt.parent_ckpt_id === null && item.status === 'active'
                    ? {
                        ...item,
                        status: 'archived' as const,
                        archive_note: item.archive_note ?? '重置或重写前自动归档',
                      }
                    : item,
                );
              return [...filtered, ckpt];
            });
            setTelemetry((prev) => ({
              ...prev,
              cacheHit: Boolean(ckpt.metrics.cache_hit),
            }));
          },
          onError: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            sawReapplyError = true;
            lastSyncedBodyRef.current = preReapplySyncedBody;
            setTelemetry((prev) => ({
              ...prev,
              phase: 'error',
              errorMessage: evt.message,
            }));
          },
          onDone: (evt) => {
            if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
            const syncAction = resolveStreamDoneSyncAction(evt, sawReapplyError);
            if (syncAction.commitStreamed) {
              lastStreamedBodyRef.current = body;
            }
            if (syncAction.commitSynced) {
              lastSyncedBodyRef.current = body;
            }
            if (!syncAction.isFailed && evt.ckpt_id) setActiveCkptId(evt.ckpt_id);
            if (typeof evt.generator_model === 'string' && evt.generator_model.trim()) {
              generatorModelRef.current = evt.generator_model.trim();
            }
            if (
              !syncAction.isFailed &&
              typeof evt.board_title === 'string' &&
              evt.board_title.trim()
            ) {
              onBoardTitleSuggestedRef.current?.(evt.board_title.trim());
            }
            if (
              !syncAction.isFailed &&
              !evt.skipped &&
              evt.ops_count > 0 &&
              recentCapturedPrunesRef.current.length > 0
            ) {
              bumpRoutingCasesVersion();
            }
            setTelemetry((prev) => ({
              ...prev,
              phase: syncAction.isFailed || prev.phase === 'error' ? 'error' : 'ready',
              tokPerSec:
                typeof evt.tok_per_sec === 'number' && evt.tok_per_sec > 0
                  ? evt.tok_per_sec
                  : prev.tokPerSec,
            }));
            if (abortRef.current === controller) {
              abortRef.current = null;
            }
          },
        },
        controller.signal,
      );
    } catch (error: unknown) {
      if (controller.signal.aborted || requestSeq !== latestSeqRef.current) return;
      const msg = error instanceof Error ? error.message : '重新应用个人画像失败';
      setTelemetry((prev) => ({
        ...prev,
        phase: 'error',
        errorMessage: msg,
      }));
    }
  }, [diaryId, diaryDate, preemptInFlight, emitGenerationFocus, retractMatchingNoisePrunes, bumpRoutingCasesVersion]);

  const toggleCollapseNode = useCallback((nodeId: string) => {
    setCollapsedNodeIds((prev) => {
      const next = new Set(prev);
      const willCollapse = !next.has(nodeId);
      if (willCollapse) next.add(nodeId);
      else next.delete(nodeId);
      collapsedRef.current = next;
      setGraph((g) => ({
        ...g,
        nodes: g.nodes.map((n) =>
          n.id === nodeId ? { ...n, collapsed: willCollapse || undefined } : n,
        ),
      }));
      return next;
    });
  }, []);

  const setBatchCollapsedNodes = useCallback((nextCollapsedInput: ReadonlySet<string>) => {
    const next = new Set<string>(nextCollapsedInput);
    collapsedRef.current = next;
    setCollapsedNodeIds(next);
    setGraph((g) => ({
      ...g,
      nodes: g.nodes.map((n) => {
        const shouldCollapse = next.has(n.id);
        if (Boolean(n.collapsed) === shouldCollapse) return n;
        return { ...n, collapsed: shouldCollapse || undefined };
      }),
    }));
  }, []);

  const divergeNode = useCallback(
    async (options: {
      targetNodeId: string;
      mode: DivergeMode;
      userPrompt?: string;
      engineTier?: EngineTier;
      autoCommit?: boolean;
      extraDocIds?: string[];
    }): Promise<void> => {
      if (!isApiAvailable()) return;
      preemptInFlight();
      const requestSeq = latestSeqRef.current;
      const controller = new AbortController();
      abortRef.current = controller;

      // 展开目标节点以便立即看到流式长出的候选子节点
      setCollapsedNodeIds((prev) => {
        if (!prev.has(options.targetNodeId)) return prev;
        const next = new Set(prev);
        next.delete(options.targetNodeId);
        return next;
      });
      const divergeBatchId = (generationBatchRef.current += 1);
      const batchNodeIds: string[] = [];
      emitGenerationFocus({
        batchId: divergeBatchId,
        anchorNodeId: options.targetNodeId,
        latestNodeId: options.targetNodeId,
        focusNodeIds: [options.targetNodeId],
        explicitNodeAction: true,
      });

      setDiverging(true);
      setTelemetry((prev) => ({
        ...prev,
        phase: 'streaming',
        errorMessage: null,
      }));

      const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const targetNode = graphRef.current.nodes.find((n) => n.id === options.targetNodeId) ?? null;
      if (targetNode) {
        const issueNodeId = resolveRootIssueId(graphRef.current, targetNode);
        retractMatchingNoisePrunes('diverge', {
          quote: targetNode.evidence?.quote ?? null,
          nodeId: targetNode.id,
          parentNodeId: targetNode.parent_id,
          issueNodeId,
          notifyServer: false,
        });
        // 通道 B-2：仅对已确认个人节点、非 free_prompt / 非 autoCommit、且网关判复杂度 <= 3 触发深挖升级采样
        if (
          !options.autoCommit &&
          options.mode !== 'free_prompt' &&
          isPersonalEligibleNode(targetNode)
        ) {
          const gatePred =
            nodeGatePredictionRef.current.get(targetNode.id) ?? lastGatePredictionRef.current;
          const gateComplexity =
            gatePred && typeof gatePred.complexity === 'number' ? gatePred.complexity : null;
          if (gateComplexity === null || gateComplexity <= 3) {
            const wireTarget =
              wireGraph.nodes.find((n) => n.id === targetNode.id) ?? targetNode;
            void captureRoutingCase({
              signal_kind: 'wheel_diverge_escalation',
              diary_id: diaryId,
              node: wireTarget,
              diverge_mode: options.mode,
              raw_body: textRef.current,
              graph: wireGraph,
              graph_summary: buildCompactGraphSummary(wireGraph),
              gate_complexity: gateComplexity,
              generator_model: generatorModelRef.current,
              ckpt_id: activeCkptRef.current,
              gate_prediction: gatePred ?? undefined,
            })
              .then((res) => {
                if (res.captured || res.retracted_prune_ids.length > 0) {
                  bumpRoutingCasesVersion();
                }
              })
              .catch(() => {
                // 伴随采样失败不阻塞主发散 SSE 流
              });
          }
        }
      }
      try {
        await streamNodeDivergence(
          {
            diary_id: diaryId,
            target_node_id: options.targetNodeId,
            parent_ckpt_id: activeCkptRef.current,
            body: textRef.current,
            current_graph: wireGraph,
            mode: options.mode,
            user_prompt: options.userPrompt ?? '',
            engine_tier: options.engineTier ?? 'local',
            auto_commit: options.autoCommit ?? false,
            extra_doc_ids: options.extraDocIds,
            seq: requestSeq,
          },
          {
            onMeta: (meta) => {
              if (meta.seq !== latestSeqRef.current || controller.signal.aborted) return;
              setLastDivergeMeta(meta);
              setTelemetry((prev) => ({
                ...prev,
                phase: 'streaming',
                effort: meta.effort,
                fallback: meta.fallback,
                gatePulseKey: prev.gatePulseKey + 1,
                errorMessage: null,
              }));
            },
            onGraphOp: (evt) => {
              if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
              const existedBefore =
                evt.op.op === 'upsert_node' &&
                graphRef.current.nodes.some((n) => n.id === evt.op.id);
              const nextGraph = applyGraphOpClient(graphRef.current, evt.op);
              graphRef.current = nextGraph;
              setGraph(nextGraph);
              if (evt.op.op === 'upsert_node') {
                if (!existedBefore) {
                  playUiSound('card_spawn');
                }
                if (!batchNodeIds.includes(evt.op.id)) {
                  batchNodeIds.push(evt.op.id);
                }
                const parentId = evt.op.parent_id ?? options.targetNodeId;
                emitGenerationFocus({
                  batchId: divergeBatchId,
                  anchorNodeId: parentId,
                  latestNodeId: evt.op.id,
                  focusNodeIds: [options.targetNodeId, parentId, ...batchNodeIds],
                  explicitNodeAction: true,
                });
              }
              setTelemetry((prev) => ({
                ...prev,
                phase: 'streaming',
                tokPerSec: evt.tok_per_sec,
              }));
            },
            onCheckpoint: (evt) => {
              if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
              const ckpt = evt.checkpoint;
              setActiveCkptId(ckpt.ckpt_id);
              setCheckpoints((prev) => {
                const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
                return [...filtered, ckpt];
              });
            },
            onError: (evt) => {
              if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
              setTelemetry((prev) => ({
                ...prev,
                phase: 'error',
                errorMessage: evt.message,
              }));
            },
            onDone: (evt) => {
              if (evt.seq !== latestSeqRef.current || controller.signal.aborted) return;
              if (evt.ckpt_id) setActiveCkptId(evt.ckpt_id);
              if (typeof evt.board_title === 'string' && evt.board_title.trim()) {
                onBoardTitleSuggestedRef.current?.(evt.board_title.trim());
              }
              if (evt.ops_count > 0 && recentCapturedPrunesRef.current.length > 0) {
                bumpRoutingCasesVersion();
              }
              setTelemetry((prev) => ({
                ...prev,
                phase: prev.phase === 'error' ? 'error' : 'ready',
                tokPerSec:
                  typeof evt.tok_per_sec === 'number' && evt.tok_per_sec > 0
                    ? evt.tok_per_sec
                    : prev.tokPerSec,
              }));
              if (abortRef.current === controller) {
                abortRef.current = null;
              }
            },
          },
          controller.signal,
        );
      } catch (error: unknown) {
        if (controller.signal.aborted || requestSeq !== latestSeqRef.current) return;
        const msg = error instanceof Error ? error.message : '节点发散请求失败';
        setTelemetry((prev) => ({
          ...prev,
          phase: 'error',
          errorMessage: msg,
        }));
      } finally {
        if (requestSeq === latestSeqRef.current) {
          setDiverging(false);
        }
      }
    },
    [diaryId, preemptInFlight, emitGenerationFocus, retractMatchingNoisePrunes, bumpRoutingCasesVersion],
  );

  const adoptCandidateNodes = useCallback(
    async (options: {
      adoptIds: string[];
      focusNodeId?: string | null;
      dismissIds?: string[];
      dismissSiblings?: boolean;
      promotePersonal?: boolean;
    }) => {
      if (!isApiAvailable()) return null;
      const resolvedFocus = options.focusNodeId ?? focusedNodeId;
      if (resolvedFocus) {
        retractMatchingNoisePrunes('manual_create', {
          parentNodeId: resolvedFocus,
          issueNodeId: resolvedFocus,
          notifyServer: false,
        });
      }
      const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const res = await adoptThinkingNodes({
        diary_id: diaryId,
        parent_ckpt_id: activeCkptRef.current,
        focus_node_id: resolvedFocus,
        diary_body_snapshot: textRef.current,
        graph: wireGraph,
        adopt_node_ids: options.adoptIds,
        dismiss_node_ids: options.dismissIds,
        promote_personal: options.promotePersonal ?? false,
        dismiss_sibling_candidates: options.dismissSiblings ?? false,
      });
      graphRef.current = res.graph;
      setGraph(res.graph);
      pruneWeighedSelectionsForAlive(new Set(res.graph.nodes.map((n) => n.id)), res.graph);
      if (res.checkpoint) {
        const ckpt = res.checkpoint;
        setActiveCkptId(ckpt.ckpt_id);
        setCheckpoints((prev) => {
          const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
          return [...filtered, ckpt];
        });
      }
      if (res.adopted_ids.length > 0) {
        playUiSound('pin_adopt');
        if (recentCapturedPrunesRef.current.length > 0) {
          bumpRoutingCasesVersion();
        }
      }
      return res;
    },
    [diaryId, focusedNodeId, retractMatchingNoisePrunes, bumpRoutingCasesVersion],
  );

  const dismissCandidateNode = useCallback((nodeId: string) => {
    const nextGraph = applyGraphOpClient(graphRef.current, { op: 'remove_node', id: nodeId });
    graphRef.current = nextGraph;
    setGraph(nextGraph);
  }, []);

  const deleteNode = useCallback(
    async (
      nodeId: string,
      options?: { cascade?: boolean; fromWheel?: boolean },
    ): Promise<void> => {
      const targetNode = graphRef.current.nodes.find((n) => n.id === nodeId);
      if (!targetNode) return;
      const preDeleteGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const preDeleteRawBody = textRef.current;
      const shouldScheduleNoisePrune =
        Boolean(options?.fromWheel) &&
        !options?.cascade &&
        isNoisePruneEligibleNode(targetNode, preDeleteRawBody);
      const preDeleteEvidence = shouldScheduleNoisePrune
        ? resolveBodyEvidenceForQuote(preDeleteRawBody, targetNode.evidence)
        : null;
      const preDeleteIssueId = shouldScheduleNoisePrune
        ? resolveRootIssueId(graphRef.current, targetNode)
        : null;
      const preDeleteGatePred =
        nodeGatePredictionRef.current.get(nodeId) ?? lastGatePredictionRef.current;
      const preDeleteGeneratorModel = generatorModelRef.current;
      const preDeleteCkptId = activeCkptRef.current;

      const nextGraph = applyGraphOpClient(graphRef.current, {
        op: 'remove_node',
        id: nodeId,
        cascade: Boolean(options?.cascade),
      });
      const aliveIds = new Set(nextGraph.nodes.map((n) => n.id));

      // 记录反向差异与被删卡片的固定坐标，所有删除入口（× / 删除键 / 轮盘）统一可撤销
      const deletionPatch = diffGraphDeletion(graphRef.current, nextGraph);
      const removedPinsByLayout = extractRemovedPinsByLayout(pinnedByLayoutRef.current, aliveIds);
      deletionTokenRef.current += 1;
      const deletionToken = deletionTokenRef.current;
      const deletionEntry = { token: deletionToken, patch: deletionPatch, pinsByLayout: removedPinsByLayout, saved: null as Promise<void> | null };
      lastDeletionRef.current = deletionEntry;
      setDeletionUndo({ token: deletionToken, label: targetNode.label, count: deletionPatch.removedNodes.length });

      graphRef.current = nextGraph;
      setGraph(nextGraph);
      playUiSound('delete');

      // 用户显式手删卡片时，同步从 20 秒墓碑移除被删节点及其级联子孙（尊重用户手删意愿）
      if (tombstonesRef.current.length > 0) {
        const explicitlyDeletedIds = new Set(
          preDeleteGraph.nodes
            .filter((n) => !aliveIds.has(n.id))
            .map((n) => n.id),
        );
        explicitlyDeletedIds.add(nodeId);
        tombstonesRef.current = tombstonesRef.current.filter(
          (entry) => !explicitlyDeletedIds.has(entry.node.id),
        );
      }

      const nextByLayout = prunePinnedPositionsByLayout(pinnedByLayoutRef.current, aliveIds);
      if (nextByLayout !== pinnedByLayoutRef.current) {
        if (readStoredPinnedPositionsByLayout(diaryIdRef.current) !== null) {
          persistPinnedByLayout(nextByLayout);
        } else {
          commitPinnedByLayout(nextByLayout);
        }
      }

      setCollapsedNodeIds((prev) => {
        if (prev.size === 0) return prev;
        let changed = false;
        for (const id of prev) {
          if (!aliveIds.has(id)) {
            changed = true;
            break;
          }
        }
        if (!changed) return prev;
        const next = new Set<string>();
        for (const id of prev) {
          if (aliveIds.has(id)) next.add(id);
        }
        return next;
      });

      setFocusedNodeId((prev) => (prev && !aliveIds.has(prev) ? null : prev));
      pruneWeighedSelectionsForAlive(aliveIds, graphRef.current);
      setSidecarHints((prev) =>
        prev.filter((h) => !h.target_node_id || aliveIds.has(h.target_node_id)),
      );

      // 保持当前正文快照为已同步基线，避免直接删卡后未改字时被旧正文重刷复活
      lastStreamedBodyRef.current = textRef.current;
      lastSyncedBodyRef.current = textRef.current;

      // 通道 B-1：轮盘单删正文实线卡片 -> 延迟 3s 校验原句是否保留，保留才暂存待审（且支持 30s 自抵消）
      if (shouldScheduleNoisePrune && preDeleteEvidence && isApiAvailable() && diaryId) {
        const pruneKey = `${diaryId}:${nodeId}:${Date.now()}`;
        const scheduledDiaryId = diaryId;
        const timerId = window.setTimeout(() => {
          pendingPrunesRef.current = pendingPrunesRef.current.filter((p) => p.key !== pruneKey);
          if (diaryIdRef.current !== scheduledDiaryId || !isApiAvailable()) return;
          const liveBody = textRef.current;
          const liveEvidence = resolveBodyEvidenceForQuote(liveBody, preDeleteEvidence);
          if (!liveEvidence) {
            // 3s 内用户已同步删除正文原句，说明是内容删改而非废卡误触发
            return;
          }
          const wireTargetNode = {
            ...targetNode,
            evidence: liveEvidence,
          };
          void captureRoutingCase({
            signal_kind: 'wheel_noise_prune',
            diary_id: scheduledDiaryId,
            node: wireTargetNode,
            raw_body: liveBody,
            body_retained: true,
            graph: preDeleteGraph,
            graph_summary: buildCompactGraphSummary(preDeleteGraph),
            issue_node_id: preDeleteIssueId,
            generator_model: preDeleteGeneratorModel,
            ckpt_id: activeCkptRef.current ?? preDeleteCkptId,
            gate_prediction: preDeleteGatePred ?? undefined,
            evidence: [liveEvidence as unknown as Record<string, unknown>],
          })
            .then((res) => {
              if (res.captured) {
                recentCapturedPrunesRef.current.push({
                  nodeId: targetNode.id,
                  parentNodeId: targetNode.parent_id,
                  issueNodeId: preDeleteIssueId,
                  quote: liveEvidence.quote,
                  capturedAt: Date.now(),
                });
                bumpRoutingCasesVersion();
              }
            })
            .catch(() => {
              // 伴随采集失败不阻塞主画布
            });
        }, NOISE_PRUNE_CONFIRM_DELAY_MS);

        pendingPrunesRef.current.push({
          key: pruneKey,
          timerId,
          nodeId: targetNode.id,
          parentNodeId: targetNode.parent_id,
          issueNodeId: preDeleteIssueId,
          quote: preDeleteEvidence.quote,
          deletedAt: Date.now(),
        });
      }

      if (isApiAvailable() && diaryId) {
        const savePromise = (async () => {
          try {
            const wire = serializeGraphForWire(nextGraph, pinnedRef.current);
            const created = await saveManualCheckpoint({
              diary_id: diaryId,
              parent_ckpt_id: activeCkptRef.current,
              diary_body_snapshot: textRef.current,
              graph: wire,
              metrics: {
                gate_ms: telemetry.gateMs ?? undefined,
                effort: telemetry.effort,
                thinking_move: telemetry.thinkingMove,
                entry_mode: telemetry.entryMode,
                topology: telemetry.topology,
                topology_source: telemetry.topologySource,
                sibling_order: telemetry.siblingOrder,
                tok_per_sec: telemetry.tokPerSec ?? undefined,
                cache_hit: Boolean(activeCkptRef.current),
                ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
              },
            });
            setActiveCkptId(created.ckpt_id);
            setCheckpoints((prev) => {
              const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
              return [...filtered, created];
            });
          } catch {
            // 离线或异步打点失败不阻塞本地画布即时删卡
          }
        })();
        deletionEntry.saved = savePromise;
        await savePromise;
      }
    },
    [diaryId, telemetry, bumpRoutingCasesVersion],
  );

  /** 撤销最近一次删卡：反向套用删除差异、恢复固定坐标、抵消待确认的废卡样本，并打一个新检查点。 */
  const undoDelete = useCallback(
    async (token: number): Promise<boolean> => {
      const entry = lastDeletionRef.current;
      if (!entry || entry.token !== token) return false;
      lastDeletionRef.current = null;
      setDeletionUndo(null);

      const restored = applyGraphDeletionUndo(graphRef.current, entry.patch);
      graphRef.current = restored;
      setGraph(restored);
      playUiSound('undo');
      const mergedPins = mergePinnedPositionsByLayout(
        pinnedByLayoutRef.current,
        entry.pinsByLayout,
      );
      if (mergedPins !== pinnedByLayoutRef.current) {
        if (readStoredPinnedPositionsByLayout(diaryIdRef.current) !== null) {
          persistPinnedByLayout(mergedPins);
        } else {
          commitPinnedByLayout(mergedPins);
        }
      }
      for (const { node } of entry.patch.removedNodes) {
        retractMatchingNoisePrunes('manual_create', { nodeId: node.id });
      }
      lastStreamedBodyRef.current = textRef.current;
      lastSyncedBodyRef.current = textRef.current;

      if (isApiAvailable() && diaryId) {
        // 等删除时的检查点先落盘，再以它为父节点打点，避免出现意外分叉
        if (entry.saved) await entry.saved;
        try {
          const created = await saveManualCheckpoint({
            diary_id: diaryId,
            parent_ckpt_id: activeCkptRef.current,
            diary_body_snapshot: textRef.current,
            graph: serializeGraphForWire(graphRef.current, pinnedRef.current),
            metrics: {
              gate_ms: telemetry.gateMs ?? undefined,
              effort: telemetry.effort,
              thinking_move: telemetry.thinkingMove,
              entry_mode: telemetry.entryMode,
              topology: telemetry.topology,
              topology_source: telemetry.topologySource,
              sibling_order: telemetry.siblingOrder,
              tok_per_sec: telemetry.tokPerSec ?? undefined,
              cache_hit: Boolean(activeCkptRef.current),
              ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
            },
          });
          setActiveCkptId(created.ckpt_id);
          activeCkptRef.current = created.ckpt_id;
          setCheckpoints((prev) => {
            const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
            return [...filtered, created];
          });
        } catch {
          // 离线时只恢复本地画布，下一次打点会带上恢复后的图谱
        }
      }
      return true;
    },
    [diaryId, telemetry, retractMatchingNoisePrunes],
  );

  const dismissDeletionUndo = useCallback((token: number) => {
    if (lastDeletionRef.current?.token === token) lastDeletionRef.current = null;
    setDeletionUndo((prev) => (prev?.token === token ? null : prev));
  }, []);

  const attachReference = useCallback(
    async (
      params: Omit<AttachReferenceParams, 'diary_id' | 'parent_ckpt_id' | 'diary_body_snapshot' | 'current_graph'>,
    ) => {
      const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const res = await attachNodeReference({
        ...params,
        diary_id: diaryId,
        parent_ckpt_id: activeCkptRef.current,
        diary_body_snapshot: textRef.current,
        current_graph: wireGraph,
        auto_checkpoint: params.auto_checkpoint ?? true,
      });
      let working = graphRef.current;
      for (const op of res.ops) {
        working = applyGraphOpClient(working, op);
      }
      if (!params.create_source_node && res.reference.node_id) {
        working = {
          ...working,
          nodes: working.nodes.map((n) => {
            if (n.id !== res.reference.node_id) return n;
            const existing = n.ref_doc_ids ?? [];
            const nextRefs = existing.includes(res.reference.doc_id)
              ? existing
              : [...existing, res.reference.doc_id];
            return { ...n, ref_doc_ids: nextRefs };
          }),
        };
      }
      graphRef.current = working;
      setGraph(working);
      setNodeReferences((prev) => {
        const filtered = prev.filter((r) => r.bind_id !== res.reference.bind_id);
        return [...filtered, res.reference];
      });
      if (res.checkpoint) {
        const ckpt = res.checkpoint;
        setActiveCkptId(ckpt.ckpt_id);
        setCheckpoints((prev) => {
          const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
          return [...filtered, ckpt];
        });
      }
      const createdIds = res.ops
        .filter((op): op is Extract<typeof op, { op: 'upsert_node' }> => op.op === 'upsert_node')
        .map((op) => op.id);
      const anchorId = params.parent_node_id ?? createdIds[0] ?? null;
      if (createdIds.length > 0 || anchorId) {
        const attachBatchId = (generationBatchRef.current += 1);
        emitGenerationFocus({
          batchId: attachBatchId,
          anchorNodeId: anchorId,
          latestNodeId: createdIds[createdIds.length - 1] ?? anchorId,
          focusNodeIds: [...(anchorId ? [anchorId] : []), ...createdIds],
          explicitNodeAction: true,
        });
      } else {
        setFitViewNonce((v) => v + 1);
      }
      playUiSound('pin_adopt');
      return res;
    },
    [diaryId, emitGenerationFocus],
  );

  const synthesizeToMarkdown = useCallback(
    async (includeReferenceFootnotes = true): Promise<SynthesizeResponse> => {
      const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      return synthesizeThinkingGraph({
        graph: wireGraph,
        include_reference_footnotes: includeReferenceFootnotes,
      });
    },
    [],
  );

  const addManualChildNode = useCallback(
    async (options: {
      parentNodeId: string | null;
      label: string;
      kind?: CardKind;
      tag?: string;
      icon?: string;
      note?: string;
      latex?: string;
      relation?: string;
      stage?: 'candidate' | 'committed';
      personalEligible?: boolean;
      preferredNodeId?: string;
    }): Promise<string | null> => {
      const cleanLabel = options.label.trim();
      if (!cleanLabel) return null;
      const cleanNote = options.note?.trim() || undefined;
      const kind: CardKind = options.kind ?? 'fact';
      const cleanLatex = options.latex?.trim() || undefined;
      const effectiveStage: 'candidate' | 'committed' = options.stage ?? 'committed';
      const preferredId = options.preferredNodeId?.trim();
      const nodeId =
        preferredId && !graphRef.current.nodes.some((n) => n.id === preferredId)
          ? preferredId
          : `n_manual_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;

      if (options.parentNodeId) {
        const pid = options.parentNodeId;
        setCollapsedNodeIds((prev) => {
          if (!prev.has(pid)) return prev;
          const next = new Set(prev);
          next.delete(pid);
          return next;
        });
      }

      let nextGraph = applyGraphOpClient(graphRef.current, {
        op: 'upsert_node',
        id: nodeId,
        kind,
        tag: options.tag,
        icon: options.icon,
        label: cleanLabel,
        parent_id: options.parentNodeId,
        origin: 'node_input',
        stage: effectiveStage,
        ...(typeof options.personalEligible === 'boolean'
          ? { personal_eligible: options.personalEligible }
          : {}),
        note: cleanNote,
        latex: cleanLatex,
      });

      if (options.parentNodeId) {
        nextGraph = applyGraphOpClient(nextGraph, {
          op: 'upsert_edge',
          id: `e_${options.parentNodeId}_${nodeId}`,
          from: options.parentNodeId,
          to: nodeId,
          relation: options.relation?.trim() || DEFAULT_TREE_RELATION_BY_KIND[kind] || '补充知识',
          edge_kind: 'tree',
        });
      }

      graphRef.current = nextGraph;
      setGraph(nextGraph);
      playUiSound('card_spawn');
      if (effectiveStage === 'committed') {
        const createdNode = nextGraph.nodes.find((n) => n.id === nodeId) ?? null;
        const issueIdForRetract = createdNode
          ? resolveRootIssueId(nextGraph, createdNode)
          : options.parentNodeId;
        retractMatchingNoisePrunes('manual_create', {
          quote: cleanLabel,
          nodeId,
          parentNodeId: options.parentNodeId,
          issueNodeId: issueIdForRetract,
          notifyServer: true,
        });
      }

      const manualBatchId = (generationBatchRef.current += 1);
      emitGenerationFocus({
        batchId: manualBatchId,
        anchorNodeId: options.parentNodeId,
        latestNodeId: nodeId,
        focusNodeIds: [...(options.parentNodeId ? [options.parentNodeId] : []), nodeId],
        explicitNodeAction: true,
        onlyIfOutsideOrZoomedOut: true,
      });

      if (isApiAvailable() && diaryId) {
        try {
          const wire = serializeGraphForWire(nextGraph, pinnedRef.current);
          const created = await saveManualCheckpoint({
            diary_id: diaryId,
            parent_ckpt_id: activeCkptRef.current,
            diary_body_snapshot: textRef.current,
            graph: wire,
            metrics: {
              gate_ms: telemetry.gateMs ?? undefined,
              effort: telemetry.effort,
              thinking_move: telemetry.thinkingMove,
              entry_mode: telemetry.entryMode,
              topology: telemetry.topology,
              topology_source: telemetry.topologySource,
              sibling_order: telemetry.siblingOrder,
              tok_per_sec: telemetry.tokPerSec ?? undefined,
              cache_hit: Boolean(activeCkptRef.current),
              ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
            },
          });
          setActiveCkptId(created.ckpt_id);
          activeCkptRef.current = created.ckpt_id;
          setCheckpoints((prev) => {
            const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
            return [...filtered, created];
          });
        } catch {
          // 离线或异步打点失败不阻塞本地画布即时落卡
        }
      }
      return nodeId;
    },
    [diaryId, telemetry, emitGenerationFocus, retractMatchingNoisePrunes],
  );

  const updateNode = useCallback(
    async (options: {
      nodeId: string;
      label: string;
      note?: string | null;
      latex?: string | null;
      kind?: CardKind;
      tag?: string | null;
      icon?: string | null;
      adoptIfCandidate?: boolean;
    }): Promise<{ updated: boolean; adopted: boolean }> => {
      const prevNode = graphRef.current.nodes.find((n) => n.id === options.nodeId);
      if (!prevNode) return { updated: false, adopted: false };

      const cleanLabel = options.label.trim();
      if (!cleanLabel) return { updated: false, adopted: false };

      const isCandidate = prevNode.stage === 'candidate';
      const shouldAdopt = isCandidate && Boolean(options.adoptIfCandidate);
      const kindLocked = prevNode.kind === 'source' || prevNode.kind === 'ghost_question';
      const nextKind =
        !kindLocked && options.kind && options.kind !== 'source' && options.kind !== 'ghost_question'
          ? options.kind
          : undefined;

      // 先试算字段变化：仅当正文卡确实发生内容修改时升级 origin 为 node_input；
      // ai_diverged / node_input / reference 均保持原 origin 与 personal_eligible 防污染围栏。
      const contentCheck = updateNodeFieldsClient(graphRef.current, options.nodeId, {
        label: cleanLabel,
        note: options.note,
        latex: options.latex,
        kind: nextKind,
        tag: options.tag,
        icon: options.icon,
      });
      const prevOrigin = prevNode.origin ?? 'body';
      const promotedOrigin =
        contentCheck.changed && prevOrigin === 'body' ? 'node_input' : prevNode.origin;

      const applied = updateNodeFieldsClient(graphRef.current, options.nodeId, {
        label: cleanLabel,
        note: options.note,
        latex: options.latex,
        kind: nextKind,
        tag: options.tag,
        icon: options.icon,
        origin: promotedOrigin,
        stage: shouldAdopt ? 'committed' : undefined,
      });
      if (!applied.changed || !applied.updatedNode) {
        return { updated: false, adopted: false };
      }

      const nextGraph = applied.graph;
      const updatedNode = applied.updatedNode;
      graphRef.current = nextGraph;
      setGraph(nextGraph);

      // 若用户手动修改了先前因删卡而被误记的废卡邻域，触发 sibling_edit 30s 自抵消
      const issueIdForRetract = resolveRootIssueId(nextGraph, updatedNode);
      retractMatchingNoisePrunes('sibling_edit', {
        quote: prevNode.evidence?.quote ?? updatedNode.label,
        nodeId: updatedNode.id,
        parentNodeId: updatedNode.parent_id,
        issueNodeId: issueIdForRetract,
        notifyServer: false,
      });

      if (!isApiAvailable() || !diaryId) {
        return { updated: true, adopted: shouldAdopt };
      }

      const wire = serializeGraphForWire(nextGraph, pinnedRef.current);
      if (shouldAdopt) {
        try {
          const res = await adoptThinkingNodes({
            diary_id: diaryId,
            parent_ckpt_id: activeCkptRef.current,
            focus_node_id: updatedNode.parent_id,
            diary_body_snapshot: textRef.current,
            graph: wire,
            adopt_node_ids: [updatedNode.id],
            promote_personal: false,
            dismiss_sibling_candidates: false,
          });
          graphRef.current = res.graph;
          setGraph(res.graph);
          if (res.checkpoint) {
            const ckpt = res.checkpoint;
            activeCkptRef.current = ckpt.ckpt_id;
            setActiveCkptId(ckpt.ckpt_id);
            setCheckpoints((prev) => {
              const filtered = prev
                .filter((item) => item.ckpt_id !== ckpt.ckpt_id)
                .map((item) =>
                  ckpt.parent_ckpt_id === null && item.status === 'active'
                    ? {
                        ...item,
                        status: 'archived' as const,
                        archive_note: item.archive_note ?? '重置或重写前自动归档',
                      }
                    : item,
                );
              return [...filtered, ckpt];
            });
          }
          if (res.adopted_ids.length > 0 && recentCapturedPrunesRef.current.length > 0) {
            bumpRoutingCasesVersion();
          }
        } catch {
          // 离线或接口瞬时异常不回滚本地已完成编辑与转正状态
        }
        return { updated: true, adopted: true };
      }

      if (isCandidate) {
        return { updated: true, adopted: false };
      }

      try {
        const created = await saveManualCheckpoint({
          diary_id: diaryId,
          parent_ckpt_id: activeCkptRef.current,
          diary_body_snapshot: textRef.current,
          graph: wire,
          metrics: {
            gate_ms: telemetry.gateMs ?? undefined,
            effort: telemetry.effort,
            thinking_move: telemetry.thinkingMove,
            entry_mode: telemetry.entryMode,
            topology: telemetry.topology,
            topology_source: telemetry.topologySource,
            sibling_order: telemetry.siblingOrder,
            tok_per_sec: telemetry.tokPerSec ?? undefined,
            cache_hit: Boolean(activeCkptRef.current),
            ...(generatorModelRef.current ? { generator_model: generatorModelRef.current } : {}),
          },
        });
        activeCkptRef.current = created.ckpt_id;
        setActiveCkptId(created.ckpt_id);
        setCheckpoints((prev) => {
          const filtered = prev.filter((item) => item.ckpt_id !== created.ckpt_id);
          return [...filtered, created];
        });
      } catch {
        // 离线或异步打点失败不阻塞本地画布即时保存
      }
      return { updated: true, adopted: false };
    },
    [diaryId, telemetry, retractMatchingNoisePrunes, bumpRoutingCasesVersion],
  );

  const acknowledgeBodyFromGraph = useCallback((nextBody: string) => {
    textRef.current = nextBody;
    lastStreamedBodyRef.current = nextBody;
    lastSyncedBodyRef.current = nextBody;
    setSyncedBody(nextBody);
  }, []);

  const captureIbisWeighing = useCallback(
    async (params: {
      issueNodeId: string;
      selectedOptionId: string;
      confidenceTier: PreferenceTier;
      primaryProb?: number | null;
      rationaleNote?: string | null;
    }): Promise<RoutingCaseItem | null> => {
      if (!isApiAvailable() || !diaryId) return null;
      const issueNode = graphRef.current.nodes.find((n) => n.id === params.issueNodeId);
      const ctx = findWeighableIssueContext(graphRef.current, issueNode);
      if (!ctx) return null;

      retractMatchingNoisePrunes('ibis_weighing', {
        issueNodeId: ctx.issueNode.id,
        notifyServer: false,
      });

      const cleanRationale = (params.rationaleNote ?? '').trim();
      let workingGraph = graphRef.current;
      if (cleanRationale) {
        const rawTargetId = params.selectedOptionId.startsWith('opt_')
          ? params.selectedOptionId.slice(4)
          : params.selectedOptionId;
        const chosenOptNode = workingGraph.nodes.find(
          (n) =>
            n.id === params.selectedOptionId ||
            n.id === rawTargetId ||
            `opt_${n.id}` === params.selectedOptionId,
        );
        if (chosenOptNode) {
          const prevNote = (chosenOptNode.note ?? '').trim();
          const rationaleLine = `拍板理由：${cleanRationale}`;
          const strippedPrev = prevNote
            .split('\n')
            .filter((line) => !line.trim().startsWith('拍板理由：'))
            .join('\n')
            .trim();
          const mergedNote = strippedPrev ? `${strippedPrev}\n${rationaleLine}` : rationaleLine;
          const patched = updateNodeFieldsClient(workingGraph, chosenOptNode.id, {
            label: chosenOptNode.label,
            note: mergedNote,
          });
          if (patched.changed) {
            workingGraph = patched.graph;
            graphRef.current = workingGraph;
            setGraph(workingGraph);
          }
        }
      }

      const wireGraph = serializeGraphForWire(workingGraph, pinnedRef.current);
      const res = await captureRoutingCase({
        signal_kind: 'ibis_option_weighing',
        diary_id: diaryId,
        issue_node_id: ctx.issueNode.id,
        selected_option_id: params.selectedOptionId,
        graph: wireGraph,
        energy: energyRef.current,
        confidence_tier: params.confidenceTier,
        primary_prob: params.primaryProb ?? null,
        raw_body: textRef.current,
        ckpt_id: activeCkptRef.current,
        gate_prediction: lastGatePredictionRef.current ?? undefined,
        generator_model: generatorModelRef.current,
      });

      const saved = res.cases[0] ?? null;
      if (saved) {
        playUiSound('weigh_capture');
        touchedWeighedIssuesRef.current.add(ctx.issueNode.id);
        setWeighedIssueSelections((prev) => ({
          ...prev,
          [ctx.issueNode.id]: {
            selectedOptionId: params.selectedOptionId,
            confidenceTier: params.confidenceTier,
            primaryProb: params.primaryProb ?? null,
            caseId: saved.case_id,
            caseVersion: saved.case_version,
            status: saved.status,
            trainingAuthorized: saved.training_authorized,
            mirrorPrediction: res.mirror_prediction ?? null,
            rationaleNote: cleanRationale || prev[ctx.issueNode.id]?.rationaleNote,
          },
        }));
        bumpRoutingCasesVersion();
      }
      return saved;
    },
    [diaryId, retractMatchingNoisePrunes, bumpRoutingCasesVersion],
  );

  const authorizeIbisWeighing = useCallback(
    async (issueNodeId: string): Promise<RoutingCaseItem | null> => {
      if (!isApiAvailable() || !diaryId) return null;
      const sel = weighedIssueSelections[issueNodeId];
      if (!sel?.caseId || typeof sel.caseVersion !== 'number') return null;
      const updated = await patchRoutingCase(sel.caseId, {
        expected_case_version: sel.caseVersion,
        action: 'approve',
        training_authorized: true,
      });
      playUiSound('pill');
      touchedWeighedIssuesRef.current.add(issueNodeId);
      setWeighedIssueSelections((prev) => {
        const cur = prev[issueNodeId];
        if (!cur) return prev;
        return {
          ...prev,
          [issueNodeId]: {
            ...cur,
            caseId: updated.case_id,
            caseVersion: updated.case_version,
            status: updated.status,
            trainingAuthorized: updated.training_authorized,
          },
        };
      });
      bumpRoutingCasesVersion();
      return updated;
    },
    [diaryId, weighedIssueSelections, bumpRoutingCasesVersion],
  );

  const preferOptionNode = useCallback(
    async (
      nodeId: string,
      options?: { toggle?: boolean; confidenceTier?: PreferenceTier },
    ): Promise<{ selected: boolean; captured: boolean; issueNodeId: string | null }> => {
      const target = graphRef.current.nodes.find((n) => n.id === nodeId);
      if (!target || target.kind !== 'option' || !isPersonalEligibleNode(target)) {
        return { selected: false, captured: false, issueNodeId: null };
      }

      const issueKey = resolveRootIssueId(graphRef.current, target) ?? target.id;
      const optionId = target.id.startsWith('opt_') ? target.id : `opt_${target.id}`;
      const existing = weighedIssueSelections[issueKey];
      const alreadySelected =
        existing !== undefined &&
        (existing.selectedOptionId === optionId || existing.selectedOptionId === target.id);

      if (options?.toggle && alreadySelected) {
        touchedWeighedIssuesRef.current.add(issueKey);
        setWeighedIssueSelections((prev) => {
          const next = { ...prev };
          delete next[issueKey];
          return next;
        });
        return { selected: false, captured: false, issueNodeId: issueKey };
      }

      const tier = options?.confidenceTier ?? existing?.confidenceTier ?? 'clear';
      touchedWeighedIssuesRef.current.add(issueKey);
      setWeighedIssueSelections((prev) => ({
        ...prev,
        [issueKey]: {
          selectedOptionId: optionId,
          confidenceTier: tier,
          primaryProb: existing?.primaryProb ?? null,
        },
      }));

      const ctx = findWeighableIssueContext(graphRef.current, target);
      if (ctx) {
        try {
          const saved = await captureIbisWeighing({
            issueNodeId: ctx.issueNode.id,
            selectedOptionId: optionId,
            confidenceTier: tier,
          });
          return { selected: true, captured: Boolean(saved), issueNodeId: ctx.issueNode.id };
        } catch {
          return { selected: true, captured: false, issueNodeId: ctx.issueNode.id };
        }
      }
      playUiSound('weigh_capture');
      return { selected: true, captured: false, issueNodeId: issueKey };
    },
    [weighedIssueSelections, captureIbisWeighing],
  );

  const hydratedCkptLruRef = useRef<Map<string, CheckpointRecord>>(new Map());
  const hydratingCkptPromisesRef = useRef<Map<string, Promise<CheckpointRecord | null>>>(new Map());

  const ensureCheckpointHydrated = useCallback(
    async (ckptId: string | null | undefined): Promise<CheckpointRecord | null> => {
      if (!ckptId || !diaryId || !isApiAvailable()) return null;
      const existing = checkpoints.find((c) => c.ckpt_id === ckptId);
      if (existing && !existing.summary_only) {
        return existing;
      }
      const cached = hydratedCkptLruRef.current.get(ckptId);
      if (cached) {
        setCheckpoints((prev) =>
          prev.map((c) => (c.ckpt_id === ckptId && c.summary_only ? cached : c)),
        );
        return cached;
      }
      const inflight = hydratingCkptPromisesRef.current.get(ckptId);
      if (inflight) return inflight;

      const targetDiaryId = diaryId;
      const promise = fetchCheckpointDetail(ckptId, targetDiaryId)
        .then((full) => {
          if (diaryIdRef.current !== targetDiaryId) return full;
          const lru = hydratedCkptLruRef.current;
          lru.delete(ckptId);
          lru.set(ckptId, full);
          while (lru.size > 32) {
            const oldestKey = lru.keys().next().value;
            if (oldestKey !== undefined) lru.delete(oldestKey);
            else break;
          }
          setCheckpoints((prev) =>
            prev.map((c) =>
              c.ckpt_id === ckptId
                ? { ...full, delta_summary: full.delta_summary ?? c.delta_summary }
                : c,
            ),
          );
          const ancestorsToPrefetch = new Set<string>();
          if (full.parent_ckpt_id) {
            ancestorsToPrefetch.add(full.parent_ckpt_id);
          }
          // 若为多步归档分支末端，同步预取其连接回主线的首个分叉父检查点，确保整条分支精确做差
          if (full.status === 'archived') {
            let cursorPid = full.parent_ckpt_id;
            let guard = 0;
            while (cursorPid && guard < 16) {
              guard += 1;
              const pItem = checkpoints.find((c) => c.ckpt_id === cursorPid);
              if (!pItem) break;
              if (pItem.status === 'active') {
                ancestorsToPrefetch.add(pItem.ckpt_id);
                break;
              }
              cursorPid = pItem.parent_ckpt_id;
            }
          }
          for (const ancId of ancestorsToPrefetch) {
            if (lru.has(ancId)) continue;
            const ancInList = checkpoints.find((c) => c.ckpt_id === ancId);
            if (ancInList?.summary_only && !hydratingCkptPromisesRef.current.has(ancId)) {
              void fetchCheckpointDetail(ancId, targetDiaryId)
                .then((ancFull) => {
                  if (diaryIdRef.current !== targetDiaryId) return;
                  lru.set(ancFull.ckpt_id, ancFull);
                  setCheckpoints((prev) =>
                    prev.map((c) =>
                      c.ckpt_id === ancFull.ckpt_id
                        ? { ...ancFull, delta_summary: ancFull.delta_summary ?? c.delta_summary }
                        : c,
                    ),
                  );
                })
                .catch(() => {});
            }
          }
          return full;
        })
        .catch(() => null)
        .finally(() => {
          hydratingCkptPromisesRef.current.delete(ckptId);
        });
      hydratingCkptPromisesRef.current.set(ckptId, promise);
      return promise;
    },
    [diaryId, checkpoints],
  );

  const applyExternalCheckpoint = useCallback((ckpt: CheckpointRecord) => {
    const aliveIds = new Set(ckpt.graph.nodes.map((n) => n.id));
    graphRef.current = ckpt.graph;
    setGraph(ckpt.graph);
    pruneWeighedSelectionsForAlive(aliveIds, ckpt.graph);
    clearStoredPinnedPositionsByLayout(diaryIdRef.current);
    restorePinnedFromLoadedGraph(ckpt.graph, diaryIdRef.current);
    activeCkptRef.current = ckpt.ckpt_id;
    setActiveCkptId(ckpt.ckpt_id);
    setCheckpoints((prev) => {
      const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
      return [...filtered, ckpt];
    });
    setCollapsedNodeIds((prev) => {
      if (prev.size === 0) return prev;
      const next = new Set<string>();
      for (const id of prev) {
        if (aliveIds.has(id)) next.add(id);
      }
      return next;
    });
    lastStreamedBodyRef.current = textRef.current;
    lastSyncedBodyRef.current = textRef.current;
  }, [pruneWeighedSelectionsForAlive, restorePinnedFromLoadedGraph]);

  return {
    graph,
    pinnedPositions,
    checkpoints,
    activeCkptId,
    ensureCheckpointHydrated,
    applyExternalCheckpoint,
    sidecarHints: visibleHints,
    pinnedRefIds,
    pinnedRelations,
    routingCasesVersion,
    bumpRoutingCasesVersion,
    weighedIssueSelections,
    captureIbisWeighing,
    authorizeIbisWeighing,
    preferOptionNode,
    acknowledgeBodyFromGraph,
    telemetry,
    capabilities,
    nodeReferences,
    collapsedNodeIds,
    focusedNodeId,
    setFocusedNodeId,
    diverging,
    lastDivergeMeta,
    generationFocus,
    requestNodeFocus,
    savingCheckpoint,
    rollingBack,
    fitViewNonce,
    pinPosition,
    unlockPin,
    resetAllPins,
    removeNodeLocal,
    dismissSidecarHint,
    pinSidecarHint,
    saveCheckpointNow,
    rollbackTo,
    reanalyzeWithFreshProfile,
    toggleCollapseNode,
    setBatchCollapsedNodes,
    divergeNode,
    adoptCandidateNodes,
    dismissCandidateNode,
    deleteNode,
    undoDelete,
    dismissDeletionUndo,
    deletionUndo,
    attachReference,
    addManualChildNode,
    updateNode,
    synthesizeToMarkdown,
    syncedBody,
    runningCellId,
    cellOwnerMap,
    runSyncNow,
    applyCellPruneLocal,
    shiftEvidenceForCellEditLocal,
    reanchorEvidenceForFullTextLocal,
    archiveAndResetCanvas,
  };
}
