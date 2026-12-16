import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { isApiAvailable } from '../../api/base';
import {
  adoptThinkingNodes,
  attachNodeReference,
  fetchCheckpoints,
  fetchNodeReferences,
  fetchThinkingCapabilities,
  pinSidecarReference,
  rollbackCheckpoint,
  saveManualCheckpoint,
  streamNodeDivergence,
  streamThinkingGraph,
  synthesizeThinkingGraph,
  type AttachReferenceParams,
} from './api';
import { nonWhitespaceLength, pruneGraphForText } from './prune';
import {
  applyGraphOpClient,
  EMPTY_GRAPH,
  extractPinnedPositions,
  serializeGraphForWire,
  type CardKind,
  type CheckpointRecord,
  type DivergeMetaPayload,
  type DivergeMode,
  type EngineTier,
  type GenerationFocusState,
  type NodeReferenceItem,
  type PinnedPositionMap,
  type Point2D,
  type RagHintItem,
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
  onRestoreBody?: (body: string) => void;
}

const DEBOUNCE_CLOSED_MS = 420;
const DEBOUNCE_OPEN_CLAUSE_MS = 1200;
const SENTENCE_END_RE = /[。！？!?；;\n]$/;
const CLAUSE_SPLIT_RE = /[，,、。！？!?；;\n]+/;
const OPEN_TRAIL_PHRASES = [
  '包括', '如何', '怎么', '怎样', '借助', '通过', '利用', '使用', '采用',
  '关于', '对于', '针对', '围绕', '基于', '以及', '并且', '或者', '还是',
  '如果', '假如', '要是', '虽然', '尽管', '因为', '由于', '所以', '因此',
  '但是', '然而', '不过', '比如', '例如', '像是', '是否', '能否',
  '准备', '打算', '正在', '需要', '想要', '希望', '以便', '为了',
];
const OPEN_TRAIL_SINGLE_RE = /[把将与和及对向从在被让由或且的地得（([【「『《“"]$/;

/**
 * 双速自适应停笔防抖：
 * - 句末已闭合（。！？；换行）或刚写完较长分句后补逗号：420ms 极速触发；
 * - 句中无标点且处于较短/悬空引导词半句（如「包括如何借助」）：1200ms 缓冲等待续写，防止半句抢跑拆成碎卡。
 */
export function computeThinkingDebounceMs(text: string): number {
  const trimmed = text.trimEnd();
  if (!trimmed) return 350;
  if (SENTENCE_END_RE.test(trimmed)) return DEBOUNCE_CLOSED_MS;
  if (/[，,]$/.test(trimmed)) {
    const beforeComma = trimmed.slice(0, -1).split(CLAUSE_SPLIT_RE).pop()?.trim() ?? '';
    return nonWhitespaceLength(beforeComma) >= 10 ? DEBOUNCE_CLOSED_MS : DEBOUNCE_OPEN_CLAUSE_MS;
  }
  const trailingClause = trimmed.split(CLAUSE_SPLIT_RE).pop()?.trim() ?? '';
  const compact = trailingClause.replace(/\s+/g, '');
  if (
    nonWhitespaceLength(compact) < 12 ||
    OPEN_TRAIL_SINGLE_RE.test(compact) ||
    OPEN_TRAIL_PHRASES.some((phrase) => compact.endsWith(phrase))
  ) {
    return DEBOUNCE_OPEN_CLAUSE_MS;
  }
  return DEBOUNCE_CLOSED_MS;
}

const INITIAL_TELEMETRY: ThinkingTelemetry = {
  phase: 'idle',
  gateMs: null,
  effort: 'off',
  thinkingMove: 'framing',
  entryMode: 'reflection',
  tokPerSec: null,
  cacheHit: false,
  fallback: false,
  gatePulseKey: 0,
  errorMessage: null,
  profileActive: false,
  activeKb: [],
};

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
  onRestoreBody,
}: UseThinkingSessionParams) {
  const [graph, setGraph] = useState<ThinkingGraphState>(EMPTY_GRAPH);
  const [pinnedPositions, setPinnedPositions] = useState<PinnedPositionMap>({});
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
  });
  const [nodeReferences, setNodeReferences] = useState<NodeReferenceItem[]>([]);
  const [collapsedNodeIds, setCollapsedNodeIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [focusedNodeId, setFocusedNodeId] = useState<string | null>(null);
  const [diverging, setDiverging] = useState(false);
  const [lastDivergeMeta, setLastDivergeMeta] = useState<DivergeMetaPayload | null>(null);
  const [generationFocus, setGenerationFocus] = useState<GenerationFocusState | null>(null);

  const latestSeqRef = useRef(0);
  const generationBatchRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const lastStreamedBodyRef = useRef('');
  const lastSyncedBodyRef = useRef('');
  const textRef = useRef(text);
  const readyRef = useRef(ready);
  const graphRef = useRef<ThinkingGraphState>(graph);
  const pinnedRef = useRef<PinnedPositionMap>(pinnedPositions);
  const activeCkptRef = useRef<string | null>(activeCkptId);
  const moodRef = useRef<string | null>(mood);
  const energyRef = useRef<string | null>(energy);
  const skipNextAutoTriggerRef = useRef(false);

  textRef.current = text;
  readyRef.current = ready;
  graphRef.current = graph;
  pinnedRef.current = pinnedPositions;
  activeCkptRef.current = activeCkptId;
  moodRef.current = mood;
  energyRef.current = energy;

  // 切换日记时加载已有 Checkpoint 分支历史、节点文献绑定与引擎能力状态
  useEffect(() => {
    if (!diaryId || !isApiAvailable()) return;
    const controller = new AbortController();
    void fetchThinkingCapabilities(controller.signal)
      .then((cap) => {
        if (!controller.signal.aborted) setCapabilities(cap);
      })
      .catch(() => {});
    void fetchNodeReferences(diaryId, controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setNodeReferences(res.references);
      })
      .catch(() => {});
    void fetchCheckpoints(diaryId, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setCheckpoints(res.checkpoints);
        setActiveCkptId(res.active_ckpt_id);
        const active = res.checkpoints.find(
          (item) => item.ckpt_id === res.active_ckpt_id,
        );
        if (
          active &&
          active.graph.nodes.length > 0 &&
          graphRef.current.nodes.length === 0 &&
          !(
            readyRef.current &&
            textRef.current.trim().length === 0 &&
            active.graph.nodes.every((n) => (!n.origin || n.origin === 'body') && n.kind !== 'source')
          )
        ) {
          setGraph(active.graph);
          setPinnedPositions(extractPinnedPositions(active.graph));
          setCollapsedNodeIds(
            new Set(active.graph.nodes.filter((n) => n.collapsed).map((n) => n.id)),
          );
          lastStreamedBodyRef.current = active.diary_body_snapshot;
          lastSyncedBodyRef.current = active.diary_body_snapshot;
          setTelemetry((prev) => ({
            ...prev,
            phase: 'ready',
            gateMs: active.metrics.gate_ms ?? prev.gateMs,
            effort: active.metrics.effort ?? prev.effort,
            thinkingMove: active.metrics.thinking_move ?? prev.thinkingMove,
            entryMode: active.metrics.entry_mode ?? prev.entryMode,
            tokPerSec: active.metrics.tok_per_sec ?? prev.tokPerSec,
            cacheHit: Boolean(active.metrics.cache_hit),
          }));
          setFitViewNonce((v) => v + 1);
        }
      })
      .catch(() => {
        // 读取失败不阻断离线写作
      });
    return () => controller.abort();
  }, [diaryId]);

  // 续写即让路（Graceful Preemption）：输入新字符或进入 IME 组合时立刻 abort 在飞流，保留已完整上屏卡片
  const preemptInFlight = useCallback(() => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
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

  // 停笔 350ms 且 !isComposing 时先本地零延迟剪枝，再触发后端语义同步 SSE
  // 注意：windowActive 仅用于暂停装饰动效，绝不因窗口失焦误杀正在生成的流式卡片
  useEffect(() => {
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
    const bodyShortened =
      trimmed.length === 0 ||
      (baselineBody.length > 0 &&
        nonWhitespaceLength(text) < nonWhitespaceLength(baselineBody));

    // 1) 正文清空：仅清理源自正文的卡片，保留从节点发散或文献挂载长出的独立子树（Spec v2 不变量 #1）
    if (trimmed.length === 0) {
      if (currentGraph.nodes.length === 0 && currentGraph.edges.length === 0) {
        lastStreamedBodyRef.current = '';
        lastSyncedBodyRef.current = '';
        return;
      }
      const requestSeq = latestSeqRef.current;
      const timer = window.setTimeout(() => {
        if (requestSeq !== latestSeqRef.current) return;
        const pruned = pruneGraphForText(graphRef.current, '');
        if (pruned.changed) {
          graphRef.current = pruned.graph;
          setGraph(pruned.graph);
          if (pruned.graph.nodes.length === 0) {
            pinnedRef.current = {};
            setPinnedPositions({});
            setSidecarHints([]);
          } else if (pruned.removedNodeIds.length > 0) {
            const removedSet = new Set(pruned.removedNodeIds);
            const nextPinned: PinnedPositionMap = {};
            for (const [id, pos] of Object.entries(pinnedRef.current)) {
              if (!removedSet.has(id)) nextPinned[id] = pos;
            }
            pinnedRef.current = nextPinned;
            setPinnedPositions(nextPinned);
            setSidecarHints((prev) =>
              prev.filter((h) => !h.target_node_id || !removedSet.has(h.target_node_id)),
            );
          }
        }
        lastStreamedBodyRef.current = '';
        lastSyncedBodyRef.current = '';
        setTelemetry((prev) => ({
          ...prev,
          phase: graphRef.current.nodes.length > 0 ? 'ready' : 'idle',
          errorMessage: null,
        }));
      }, 350);
      return () => {
        window.clearTimeout(timer);
      };
    }

    // 2) 非空但不足 6 字：仅在已有卡片且正文缩短时走本地剪枝 + 语义兜底
    if (trimmed.length < 6 && !(bodyShortened && currentGraph.nodes.length > 0)) {
      return;
    }
    if (text === lastStreamedBodyRef.current && currentGraph.nodes.length > 0) {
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
    const debounceMs = bodyShortened ? 350 : computeThinkingDebounceMs(text);
    const timer = window.setTimeout(() => {
      if (requestSeq !== latestSeqRef.current) return;

      // 前端零延迟同步：部分删除时先按 evidence.quote（含核心子串与错字容错）移除失效卡片及其连线与悬空子节点
      let workingGraph = graphRef.current;
      let workingPinned = pinnedRef.current;
      if (bodyShortened && workingGraph.nodes.length > 0) {
        const pruned = pruneGraphForText(workingGraph, text);
        if (pruned.changed) {
          workingGraph = pruned.graph;
          graphRef.current = workingGraph;
          setGraph(workingGraph);
          if (pruned.removedNodeIds.length > 0) {
            const removedSet = new Set(pruned.removedNodeIds);
            const nextPinned: PinnedPositionMap = {};
            let pinnedChanged = false;
            for (const [id, pos] of Object.entries(workingPinned)) {
              if (removedSet.has(id)) {
                pinnedChanged = true;
              } else {
                nextPinned[id] = pos;
              }
            }
            if (pinnedChanged) {
              workingPinned = nextPinned;
              pinnedRef.current = nextPinned;
              setPinnedPositions(nextPinned);
            }
            setSidecarHints((prev) =>
              prev.filter(
                (h) => !h.target_node_id || !removedSet.has(h.target_node_id),
              ),
            );
          }
        }
      }

      // 若删到不足 6 字且画布已被本地清空，无需再调用后端模型
      if (trimmed.length < 6 && workingGraph.nodes.length === 0) {
        lastStreamedBodyRef.current = text;
        lastSyncedBodyRef.current = text;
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

      setTelemetry((prev) => ({
        ...prev,
        phase: 'gating',
        errorMessage: null,
      }));

      const wireGraph = serializeGraphForWire(workingGraph, workingPinned);
      const prevBodyForSync = lastSyncedBodyRef.current || lastStreamedBodyRef.current;
      const streamBatchId = (generationBatchRef.current += 1);
      const batchNodeIds: string[] = [];
      const batchParentIds = new Set<string>();

      void streamThinkingGraph(
        {
          diary_id: diaryId,
          diary_date: diaryDate,
          parent_ckpt_id: activeCkptRef.current,
          body: text,
          prev_body: prevBodyForSync,
          current_graph: wireGraph,
          seq: requestSeq,
          auto_checkpoint: true,
          mood: moodRef.current,
          energy: energyRef.current,
        },
        {
          onGate: (gate) => {
            if (gate.seq !== latestSeqRef.current || controller.signal.aborted) return;
            setTelemetry((prev) => ({
              ...prev,
              phase: gate.should_update ? 'streaming' : 'ready',
              gateMs: gate.gate_ms,
              effort: gate.effort,
              thinkingMove: gate.thinking_move,
              entryMode: gate.entry_mode ?? prev.entryMode,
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
            lastSyncedBodyRef.current = text;
            const nextGraph = applyGraphOpClient(graphRef.current, evt.op);
            graphRef.current = nextGraph;
            setGraph(nextGraph);
            if (evt.op.op === 'upsert_node') {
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
              const prevPins = pinnedRef.current;
              let changed = false;
              const kept: PinnedPositionMap = {};
              for (const [id, pos] of Object.entries(prevPins)) {
                if (aliveIds.has(id)) kept[id] = pos;
                else changed = true;
              }
              if (changed) {
                pinnedRef.current = kept;
                setPinnedPositions(kept);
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
            setActiveCkptId(ckpt.ckpt_id);
            setCheckpoints((prev) => {
              const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
              return [...filtered, ckpt];
            });
            setTelemetry((prev) => ({
              ...prev,
              cacheHit: Boolean(ckpt.metrics.cache_hit),
            }));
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
            lastStreamedBodyRef.current = text;
            if (!evt.skipped) {
              lastSyncedBodyRef.current = text;
            }
            if (evt.ckpt_id) setActiveCkptId(evt.ckpt_id);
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
      ).catch((error: unknown) => {
        if (controller.signal.aborted || requestSeq !== latestSeqRef.current) return;
        const msg =
          error instanceof Error ? error.message : '实时思考图谱连接中断';
        setTelemetry((prev) => ({
          ...prev,
          phase: 'error',
          errorMessage: msg,
        }));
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
    preemptInFlight,
    emitGenerationFocus,
  ]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const pinPosition = useCallback((nodeId: string, pos: Point2D) => {
    setPinnedPositions((prev) => ({
      ...prev,
      [nodeId]: {
        x: Math.round(pos.x * 10) / 10,
        y: Math.round(pos.y * 10) / 10,
      },
    }));
  }, []);

  const unlockPin = useCallback((nodeId: string) => {
    setPinnedPositions((prev) => {
      if (!(nodeId in prev)) return prev;
      const next = { ...prev };
      delete next[nodeId];
      return next;
    });
  }, []);

  const removeNodeLocal = useCallback((nodeId: string) => {
    setGraph((prev) => applyGraphOpClient(prev, { op: 'remove_node', id: nodeId }));
  }, []);

  const dismissSidecarHint = useCallback((refId: string) => {
    setDismissedHintIds((prev) => {
      const next = new Set(prev);
      next.add(refId);
      return next;
    });
  }, []);

  const pinSidecarHint = useCallback(
    async (hint: RagHintItem) => {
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
          },
        });
        targetCkptId = created.ckpt_id;
        setActiveCkptId(created.ckpt_id);
        setCheckpoints((prev) => [...prev, created]);
      }

      const res = await pinSidecarReference({
        ckpt_id: targetCkptId,
        reference: {
          ref_id: hint.ref_id,
          source_type: hint.source_type,
          title: hint.title,
          snippet: hint.snippet,
          relation: hint.relation,
        },
      });
      setCheckpoints((prev) =>
        prev.map((item) =>
          item.ckpt_id === res.checkpoint.ckpt_id ? res.checkpoint : item,
        ),
      );
    },
    [diaryId, text, telemetry.effort, telemetry.thinkingMove],
  );

  const saveCheckpointNow = useCallback(async () => {
    if (savingCheckpoint || !isApiAvailable()) return null;
    setSavingCheckpoint(true);
    try {
      const wire = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const created = await saveManualCheckpoint({
        diary_id: diaryId,
        parent_ckpt_id: activeCkptRef.current,
        diary_body_snapshot: text,
        graph: wire,
        metrics: {
          gate_ms: telemetry.gateMs ?? undefined,
          effort: telemetry.effort,
          thinking_move: telemetry.thinkingMove,
          entry_mode: telemetry.entryMode,
          tok_per_sec: telemetry.tokPerSec ?? undefined,
          cache_hit: Boolean(activeCkptRef.current),
        },
      });
      setActiveCkptId(created.ckpt_id);
      setCheckpoints((prev) => [...prev, created]);
      lastStreamedBodyRef.current = text;
      lastSyncedBodyRef.current = text;
      return created;
    } finally {
      setSavingCheckpoint(false);
    }
  }, [diaryId, text, savingCheckpoint, telemetry]);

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
        setCheckpoints(res.checkpoints);
        setActiveCkptId(target.ckpt_id);
        setGraph(target.graph);
        setPinnedPositions(extractPinnedPositions(target.graph));
        lastStreamedBodyRef.current = target.diary_body_snapshot;
        lastSyncedBodyRef.current = target.diary_body_snapshot;
        skipNextAutoTriggerRef.current = target.diary_body_snapshot !== textRef.current;
        setTelemetry((prev) => ({
          ...prev,
          phase: 'ready',
          cacheHit: true,
        }));
        onRestoreBody?.(target.diary_body_snapshot);
        setFitViewNonce((v) => v + 1);
        return res;
      } finally {
        setRollingBack(false);
      }
    },
    [diaryId, rollingBack, preemptInFlight, onRestoreBody],
  );

  const visibleHints = useMemo(
    () => sidecarHints.filter((h) => !dismissedHintIds.has(h.ref_id)),
    [sidecarHints, dismissedHintIds],
  );

  const pinnedRefIds = useMemo(() => {
    const ids = new Set<string>();
    const active = checkpoints.find((c) => c.ckpt_id === activeCkptId);
    if (active) {
      for (const item of active.pinned_rag) {
        ids.add(item.ref_id);
      }
    }
    return ids;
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
            setTelemetry((prev) => ({
              ...prev,
              phase: gate.should_update ? 'streaming' : 'ready',
              gateMs: gate.gate_ms,
              effort: gate.effort,
              thinkingMove: gate.thinking_move,
              entryMode: gate.entry_mode ?? prev.entryMode,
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
            if (evt.op.op === 'upsert_node') {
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
              const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
              return [...filtered, ckpt];
            });
            setTelemetry((prev) => ({
              ...prev,
              cacheHit: Boolean(ckpt.metrics.cache_hit),
            }));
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
            lastStreamedBodyRef.current = body;
            if (!evt.skipped) {
              lastSyncedBodyRef.current = body;
            }
            if (evt.ckpt_id) setActiveCkptId(evt.ckpt_id);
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
      const msg = error instanceof Error ? error.message : '重新应用个人画像失败';
      setTelemetry((prev) => ({
        ...prev,
        phase: 'error',
        errorMessage: msg,
      }));
    }
  }, [diaryId, diaryDate, preemptInFlight, emitGenerationFocus]);

  const toggleCollapseNode = useCallback((nodeId: string) => {
    setCollapsedNodeIds((prev) => {
      const next = new Set(prev);
      const willCollapse = !next.has(nodeId);
      if (willCollapse) next.add(nodeId);
      else next.delete(nodeId);
      setGraph((g) => ({
        ...g,
        nodes: g.nodes.map((n) =>
          n.id === nodeId ? { ...n, collapsed: willCollapse || undefined } : n,
        ),
      }));
      return next;
    });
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
              const nextGraph = applyGraphOpClient(graphRef.current, evt.op);
              graphRef.current = nextGraph;
              setGraph(nextGraph);
              if (evt.op.op === 'upsert_node') {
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
    [diaryId, preemptInFlight, emitGenerationFocus],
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
      const wireGraph = serializeGraphForWire(graphRef.current, pinnedRef.current);
      const res = await adoptThinkingNodes({
        diary_id: diaryId,
        parent_ckpt_id: activeCkptRef.current,
        focus_node_id: options.focusNodeId ?? focusedNodeId,
        diary_body_snapshot: textRef.current,
        graph: wireGraph,
        adopt_node_ids: options.adoptIds,
        dismiss_node_ids: options.dismissIds,
        promote_personal: options.promotePersonal ?? false,
        dismiss_sibling_candidates: options.dismissSiblings ?? false,
      });
      graphRef.current = res.graph;
      setGraph(res.graph);
      if (res.checkpoint) {
        const ckpt = res.checkpoint;
        setActiveCkptId(ckpt.ckpt_id);
        setCheckpoints((prev) => {
          const filtered = prev.filter((item) => item.ckpt_id !== ckpt.ckpt_id);
          return [...filtered, ckpt];
        });
      }
      return res;
    },
    [diaryId, focusedNodeId],
  );

  const dismissCandidateNode = useCallback((nodeId: string) => {
    const nextGraph = applyGraphOpClient(graphRef.current, { op: 'remove_node', id: nodeId });
    graphRef.current = nextGraph;
    setGraph(nextGraph);
  }, []);

  const deleteNode = useCallback(
    async (nodeId: string, options?: { cascade?: boolean }): Promise<void> => {
      if (!graphRef.current.nodes.some((n) => n.id === nodeId)) return;
      const nextGraph = applyGraphOpClient(graphRef.current, {
        op: 'remove_node',
        id: nodeId,
        cascade: Boolean(options?.cascade),
      });
      const aliveIds = new Set(nextGraph.nodes.map((n) => n.id));

      graphRef.current = nextGraph;
      setGraph(nextGraph);

      const prevPins = pinnedRef.current;
      let pinsChanged = false;
      const nextPins: PinnedPositionMap = {};
      for (const [id, pos] of Object.entries(prevPins)) {
        if (aliveIds.has(id)) nextPins[id] = pos;
        else pinsChanged = true;
      }
      if (pinsChanged) {
        pinnedRef.current = nextPins;
        setPinnedPositions(nextPins);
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
      setSidecarHints((prev) =>
        prev.filter((h) => !h.target_node_id || aliveIds.has(h.target_node_id)),
      );

      // 保持当前正文快照为已同步基线，避免直接删卡后未改字时被旧正文重刷复活
      lastStreamedBodyRef.current = textRef.current;
      lastSyncedBodyRef.current = textRef.current;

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
              tok_per_sec: telemetry.tokPerSec ?? undefined,
              cache_hit: Boolean(activeCkptRef.current),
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
      }
    },
    [diaryId, telemetry],
  );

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
      note?: string;
    }): Promise<string | null> => {
      const cleanLabel = options.label.trim();
      if (!cleanLabel) return null;
      const cleanNote = options.note?.trim() || undefined;
      const kind: CardKind = options.kind ?? 'fact';
      const nodeId = `n_manual_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;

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
        label: cleanLabel,
        parent_id: options.parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: cleanNote,
      });

      if (options.parentNodeId) {
        const relationByKind: Partial<Record<CardKind, string>> = {
          fact: '补充知识',
          issue: '拆解子问题',
          option: '备选方案',
          pro: '支持论据',
          con: '风险顾虑',
          action: '落地行动',
          source: '文献依据',
        };
        nextGraph = applyGraphOpClient(nextGraph, {
          op: 'upsert_edge',
          id: `e_${options.parentNodeId}_${nodeId}`,
          from: options.parentNodeId,
          to: nodeId,
          relation: relationByKind[kind] ?? '补充知识',
          edge_kind: 'tree',
        });
      }

      graphRef.current = nextGraph;
      setGraph(nextGraph);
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
              tok_per_sec: telemetry.tokPerSec ?? undefined,
              cache_hit: Boolean(activeCkptRef.current),
            },
          });
          setActiveCkptId(created.ckpt_id);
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
    [diaryId, telemetry, emitGenerationFocus],
  );

  return {
    graph,
    pinnedPositions,
    checkpoints,
    activeCkptId,
    sidecarHints: visibleHints,
    pinnedRefIds,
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
    removeNodeLocal,
    dismissSidecarHint,
    pinSidecarHint,
    saveCheckpointNow,
    rollbackTo,
    reanalyzeWithFreshProfile,
    toggleCollapseNode,
    divergeNode,
    adoptCandidateNodes,
    dismissCandidateNode,
    deleteNode,
    attachReference,
    addManualChildNode,
    synthesizeToMarkdown,
  };
}
