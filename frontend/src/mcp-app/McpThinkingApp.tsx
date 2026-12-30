import {
  App,
  applyDocumentTheme,
} from '@modelcontextprotocol/ext-apps';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { Fragment, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { BoardIoMenu, type ExportPreviewPayload } from '../features/thinking/BoardIoMenu';
import { useEscapeLayer } from '../ui/escapeLayer';
import { BrandMark, EASE_OUT_EXPO, SlidingCapsuleThumb, useSlidingCapsule } from '../ui/motion';
import {
  buildClientResearchDossier,
  buildDistilledInboxMarkdown,
  buildGraphSvgMarkup,
  exportGraphAsSvgOrPng,
  sanitizeFileStem,
  triggerBase64Download,
  triggerBlobDownload,
  type BoardExportFormat,
  type PreviewableExportFormat,
  type ReadImportFileResult,
  type SvgExportTheme,
} from '../features/thinking/boardIo';
import { FormulaRenderer } from '../features/thinking/FormulaRenderer';
import { collectCollapsedAncestorsToUnfold } from '../features/thinking/graphNavigation';
import type { ManualAddNodeInput } from '../features/thinking/NodeActionWheel';
import { ThinkingGraphPane } from '../features/thinking/ThinkingGraphPane';
import {
  clearPinsInLayout,
  createEmptyPinnedPositionsByLayout,
  getPinnedPositionsForLayout,
  prunePinnedPositionsByLayout,
  readStoredLayoutMode,
  readStoredPinLayoutScope,
  replacePinsInLayout,
  setPinnedPositionInLayout,
  unlockPinInLayout,
  writeStoredLayoutMode,
  writeStoredPinLayoutScope,
  type PinnedPositionsByLayout,
} from '../features/thinking/layout';
import {
  cleanCardTag,
  computeDeleteNodeImpact,
  DEV_STATUS_META,
  DEV_STATUS_ORDER,
  EMPTY_GRAPH,
  extractPinnedPositions,
  getCardDisplayMeta,
  getCardMeta,
  normalizeLatexInput,
  stripEmojiText,
  type CardKind,
  type DevStatus,
  type LayoutMode,
  type PinnedPositionMap,
  type Point2D,
  type ThinkingGraphState,
  type ThinkingNode,
  type ThinkingTelemetry,
} from '../features/thinking/types';
import {
  classifyHostConnectError,
  extractSnapshot,
  isRecord,
  isStandaloneWindow,
  parseEnvelopeJson,
  resolveSnapshotTransition,
  type BoardSnapshotPayload,
  type BoardSummaryItem,
  type ToolCallEnvelope,
} from './snapshot';
import {
  extractNodeSourceAnchors,
  resolveVerifiedAnchorUris,
  type SourceAnchor,
} from './sourceRefs';
import {
  DIAGNOSTIC_KIND_META,
  mergeDiagnosticSubtreeLocal,
  parseDiagnosticPreview,
  SAMPLE_CALL_FLOW,
  SAMPLE_GIT_DIFF,
  SAMPLE_PYTHON_TRACEBACK,
} from './diagnosticTriage';
import {
  analyzeBoardDevLogic,
  composeCodingAgentBrief,
  DEV_BRIEF_MODE_META,
  pickNextBlockerId,
  type DevBriefMode,
} from './devLogicBrief';
import {
  appendComposeQuickPreset,
  buildComposeAgentMessageText,
  buildNodePillUiMeta,
  buildStagedModelContextBlocks,
  COMPOSE_QUICK_PRESETS,
  countStagedContextItems,
  EMPTY_STAGED_CONTEXT,
  hasActiveStagedContext,
  pruneStagedContextForGraph,
  removeStagedNode,
  resolveAttachButtonPresentation,
  resolveComposeTargetNodes,
  stageDevBriefContext,
  toggleStagedNode,
  toggleStagedWholeBoard,
  truncateGraphemes,
  type StagedContextState,
} from './contextBridge';
import {
  buildCandidateCardFromSearchHit,
  buildExcerptStudyCardFromChunk,
  filterReferenceChunks,
  parsePluginReferenceDetail,
  parseReferenceChunkSegments,
  parseWorkspaceSearchHits,
  type ExcerptStudyKind,
  type PluginReferenceDetail,
  type PluginWorkspaceSearchHit,
} from './studyReader';
import {
  computeBoardSummarySignature,
  detectExternalBoardUpdate,
  projectPartialStreamingGraph,
} from './streamingOps';
import {
  applyFoldAllOutlineToggle,
  buildOutlineTreeRows,
  computeFoldAllOutlineState,
  toggleOutlineCardFold,
} from './outlineFolding';

interface ExportToolPayload {
  ok?: boolean;
  filename?: string;
  mime_type?: string;
  content_base64?: string;
  content_text?: string;
}

type PluginViewMode = 'graph' | 'outline';
type TriageFilter = 'all' | 'blockers' | 'pitfalls' | 'solutions' | 'knowledge';
type ParallelCompanionMode = 'smart' | 'always' | 'off';

interface PinPatchEntry {
  pinned: boolean;
  x?: number;
  y?: number;
}

interface InspectorDraft {
  nodeId: string;
  label: string;
  kind: CardKind;
  tag: string;
  devStatus: DevStatus | '';
  note: string;
  latex: string;
}

const EDITABLE_KINDS: readonly CardKind[] = [
  'issue',
  'fact',
  'option',
  'pro',
  'con',
  'conclusion',
  'action',
  'formula',
  'source',
];

const IDLE_TELEMETRY: ThinkingTelemetry = {
  phase: 'idle',
  gateMs: null,
  effort: 'low',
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

const STREAMING_TELEMETRY: ThinkingTelemetry = {
  ...IDLE_TELEMETRY,
  phase: 'streaming',
};

const AUX_PANE_RESPONSE_SCHEMA = {
  '~standard': {
    version: 1 as const,
    vendor: 'pensieve',
    validate: (value: unknown) => ({ value }),
  },
};

function buildDemoSeedSnapshot(): BoardSnapshotPayload {
  const nodes: ThinkingNode[] = [
    {
      id: 'dbg_root',
      kind: 'issue',
      tag: '线上卡点',
      dev_status: 'investigating',
      label: 'SSE 流式推卡偶发阻塞主事件循环 680ms',
      parent_id: null,
      origin: 'node_input',
      stage: 'committed',
      note: '入口路由在 server/plugins/agent_api.py:1816，高并发推卡时打字帧率抖动',
    },
    {
      id: 'dbg_h1',
      kind: 'option',
      tag: '根因分支 A',
      dev_status: 'located',
      label: 'async 路由内同步执行 SQLite 批量写锁与重规范化',
      parent_id: 'dbg_root',
      origin: 'node_input',
      stage: 'committed',
      note: '定位代码 server/thinking_graph.py:1572-1608 与 server/plugins/agent_api.py:1842',
    },
    {
      id: 'dbg_pitfall',
      kind: 'con',
      tag: '高频踩坑',
      dev_status: 'pitfall',
      label: 'SQLite LIKE 误删下划线导致带 _ 的符号检索漏召回',
      parent_id: 'dbg_root',
      origin: 'node_input',
      stage: 'committed',
      note: '踩坑点 server/plugins/thinking.py:1445：必须用 ESCAPE \\\\ 转义 % 与 _，并兼容 JSON 双反斜杠',
    },
    {
      id: 'dbg_formula',
      kind: 'formula',
      tag: '复杂度对比',
      label: '单步重洗 vs 哈希索引批量合入复杂度',
      parent_id: 'dbg_h1',
      origin: 'node_input',
      stage: 'committed',
      latex: String.raw`T_{\text{batch}}(V, M) = \mathcal{O}(V + E + M) \ll \mathcal{O}(M \cdot V)`,
      note: '400 次卡片操作实测从 661.97ms 降至 7.99ms（提速 82.8x）',
      ref_doc_ids: ['doc-radix-paper'],
    },
    {
      id: 'dbg_source_doc',
      kind: 'source',
      tag: '新知识文献',
      label: '精读论文：SGLang RadixAttention 前缀树 KV 缓存与复杂度边界',
      parent_id: 'dbg_root',
      origin: 'reference',
      stage: 'committed',
      personal_eligible: false,
      ref_doc_ids: ['doc-radix-paper'],
      note: '点击「精读原文」可按章节浏览偏移分块，并一键摘录公式卡、结论卡或边界踩坑卡。',
    },
    {
      id: 'dbg_fix',
      kind: 'action',
      tag: '修复补丁',
      dev_status: 'open',
      label: '接入 run_in_threadpool + apply_graph_ops_batch 卸载同步 I/O',
      parent_id: 'dbg_h1',
      origin: 'node_input',
      stage: 'committed',
      note: '核验文件 server/plugins/agent_api.py:1820-1895 与 tests/test_alignment_thinking_mcp_fixes.py:912',
    },
    {
      id: 'dbg_cand',
      kind: 'conclusion',
      tag: '回归结论',
      dev_status: 'verified',
      label: '拖拽仅原地更新坐标（layout_only），消除检查点膨胀',
      parent_id: 'dbg_root',
      origin: 'ai_diverged',
      stage: 'candidate',
      note: '见 tools/pensieve_lite_store.py:768 与 frontend/src/mcp-app/McpThinkingApp.tsx:412',
    },
  ];
  const edges = nodes
    .filter((n) => n.parent_id)
    .map((n) => ({
      id: `e_${n.parent_id}_${n.id}`,
      from: n.parent_id!,
      to: n.id,
      relation: '排障推导',
      edge_kind: 'tree' as const,
    }));
  return {
    mode: 'desktop',
    board_id: 'board-agent-debug-01',
    board: {
      board_id: 'board-agent-debug-01',
      title: 'Agent 协同排障：SSE 阻塞与检索踩坑复盘',
      body: '围绕事件循环阻塞、批量图谱合并复杂度与 SQLite 转义踩坑进行因果梳理。',
    },
    boards: [
      {
        board_id: 'board-agent-debug-01',
        title: 'Agent 协同排障：SSE 阻塞与检索踩坑复盘',
        node_count: nodes.length,
      },
      {
        board_id: 'board-radix-study-02',
        title: '新知识精读：RadixAttention 前缀缓存机制',
        node_count: 14,
      },
    ],
    graph: { nodes, edges },
  };
}

function matchesTriageFilter(node: ThinkingNode, filter: TriageFilter): boolean {
  switch (filter) {
    case 'all':
      return true;
    case 'blockers':
      return (
        node.dev_status === 'open' ||
        node.dev_status === 'investigating' ||
        node.kind === 'ghost_question' ||
        (node.kind === 'issue' && node.dev_status !== 'verified' && node.dev_status !== 'located')
      );
    case 'pitfalls':
      return node.dev_status === 'pitfall' || node.kind === 'con';
    case 'solutions':
      return (
        node.kind === 'conclusion' ||
        node.kind === 'action' ||
        node.dev_status === 'located' ||
        node.dev_status === 'verified'
      );
    case 'knowledge':
      return (
        node.kind === 'formula' ||
        node.kind === 'source' ||
        Boolean(node.latex && node.latex.trim()) ||
        Boolean(node.ref_doc_ids && node.ref_doc_ids.length > 0)
      );
    default:
      return true;
  }
}

type McpIconName =
  | 'plus'
  | 'outline'
  | 'graph'
  | 'search'
  | 'bolt'
  | 'compass'
  | 'chevron'
  | 'check'
  | 'edit'
  | 'target'
  | 'sun'
  | 'moon'
  | 'filter'
  | 'paperclip'
  | 'chat';

function McpIcon({ name, className }: { name: McpIconName; className?: string }) {
  const paths: Record<McpIconName, string> = {
    plus: 'M12 5v14 M5 12h14',
    outline: 'M4 7h16 M7 12h13 M10 17h10',
    graph: 'M6 12a2 2 0 1 0 0 .01 M18 6.5a2 2 0 1 0 0 .01 M18 17.5a2 2 0 1 0 0 .01 M7.8 11.2l8.4-3.9 M7.8 12.8l8.4 3.9',
    search: 'M10.8 17.6a6.8 6.8 0 1 1 0-13.6 6.8 6.8 0 0 1 0 13.6z M16 16l4.2 4.2',
    bolt: 'M13 3L5.5 13.5h5.5L10 21l8.5-11.5H13L13 3z',
    compass: 'M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16z M14.8 9.2l-1.7 4.5-4.5 1.7 1.7-4.5 4.5-1.7z',
    chevron: 'M6 9l6 6 6-6',
    check: 'M5 12.5l4.2 4.2L19 7',
    edit: 'M4 20h4l10.2-10.2a1.6 1.6 0 0 0 0-2.3l-1.7-1.7a1.6 1.6 0 0 0-2.3 0L4 16v4z',
    target: 'M12 18a6 6 0 1 0 0-12 6 6 0 0 0 0 12z M12 3v3 M12 18v3 M3 12h3 M18 12h3',
    sun: 'M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8z M12 2v2.2 M12 19.8V22 M4.9 4.9l1.6 1.6 M17.5 17.5l1.6 1.6 M2 12h2.2 M19.8 12H22 M4.9 19.1l1.6-1.6 M17.5 6.5l1.6-1.6',
    moon: 'M20.2 14.6A8 8 0 0 1 9.4 3.8a8.2 8.2 0 1 0 10.8 10.8z',
    filter: 'M4 6h16 M7 12h10 M10 18h4',
    paperclip:
      'M21.4 11.1l-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5',
    chat: 'M4 5.5A2.5 2.5 0 0 1 6.5 3h11A2.5 2.5 0 0 1 20 5.5v8A2.5 2.5 0 0 1 17.5 16H9l-4.5 4v-4H6.5A2.5 2.5 0 0 1 4 13.5v-8z',
  };
  const cls = [
    'mcp-svg-icon',
    name === 'chevron' && !className ? 'mcp-board-trigger-chevron' : '',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ');
  return (
    <svg
      className={cls}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {paths[name].split(' M').map((segment, index) => (
        <path key={index} d={index === 0 ? segment : `M${segment}`} />
      ))}
    </svg>
  );
}

/** 仅透传宿主字体变量，锁死 Pensieve 暖石墨 / 亚麻白表面色板不被宿主冷蓝背景覆盖。 */
function applySafeHostTypography(variables: Record<string, string | undefined>): void {
  if (typeof document === 'undefined') return;
  const rootStyle = document.documentElement.style;
  const sans = variables['--font-sans'];
  const mono = variables['--font-mono'];
  if (typeof sans === 'string' && sans.trim()) {
    rootStyle.setProperty('--pensieve-host-font-sans', sans.trim());
  }
  if (typeof mono === 'string' && mono.trim()) {
    rootStyle.setProperty('--pensieve-host-font-mono', mono.trim());
  }
}

function nextDevStatusCycle(current?: DevStatus): DevStatus | undefined {
  if (!current) return 'open';
  const idx = DEV_STATUS_ORDER.indexOf(current);
  if (idx < 0 || idx === DEV_STATUS_ORDER.length - 1) return undefined;
  return DEV_STATUS_ORDER[idx + 1];
}

export function McpThinkingApp() {
  const opticalSvgUid = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const mcpHorizonRimId = `mcp-horizon-rim-${opticalSvgUid}`;
  const mcpSilverFilamentId = `mcp-silver-filament-${opticalSvgUid}`;
  const isStandaloneDemo = useMemo(
    () =>
      typeof window !== 'undefined' &&
      new URLSearchParams(window.location.search).get('demo_seed') === '1',
    [],
  );

  const appRef = useRef<App | null>(null);
  const saveTimerRef = useRef<number | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const undoTimerRef = useRef<number | null>(null);
  const busyTokensRef = useRef<Set<number>>(new Set());
  const busyTokenSeqRef = useRef<number>(0);
  const hostToolBusyTokenRef = useRef<number | null>(null);
  const hostToolBusyTimerRef = useRef<number | null>(null);

  const [connected, setConnected] = useState(isStandaloneDemo);
  const [darkTheme, setDarkTheme] = useState(
    () =>
      typeof window !== 'undefined' &&
      (new URLSearchParams(window.location.search).get('theme') === 'dark' ||
        Boolean(window.matchMedia?.('(prefers-color-scheme: dark)').matches)),
  );
  const [runtimeMode, setRuntimeMode] = useState<'desktop' | 'lite'>('lite');
  const [workspaceRoot, setWorkspaceRoot] = useState<string | null>(null);
  const [resolvedAnchors, setResolvedAnchors] = useState<Record<string, string>>({});
  const [missingAnchors, setMissingAnchors] = useState<Set<string>>(() => new Set());
  const [viewMode, setViewMode] = useState<PluginViewMode>(() =>
    typeof window !== 'undefined' && window.innerWidth <= 560 ? 'outline' : 'graph',
  );
  const [triageFilter, setTriageFilter] = useState<TriageFilter>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [searchScopeMode, setSearchScopeMode] = useState<'board' | 'workspace'>('board');
  const [workspaceHits, setWorkspaceHits] = useState<PluginWorkspaceSearchHit[]>([]);
  const [workspaceSearching, setWorkspaceSearching] = useState(false);
  const [refReaderOpen, setRefReaderOpen] = useState(false);
  const [refReaderLoading, setRefReaderLoading] = useState(false);
  const [refReaderDetail, setRefReaderDetail] = useState<PluginReferenceDetail | null>(null);
  const [refReaderParentNodeId, setRefReaderParentNodeId] = useState<string | null>(null);
  const [refReaderQuery, setRefReaderQuery] = useState('');
  const [refReaderHeading, setRefReaderHeading] = useState<string | null>(null);
  const [boards, setBoards] = useState<BoardSummaryItem[]>([]);
  const [activeBoardId, setActiveBoardId] = useState<string | null>(null);
  const [activeTitle, setActiveTitle] = useState('思考画板');
  const [activeBody, setActiveBody] = useState('');
  const [graph, setGraph] = useState<ThinkingGraphState>(EMPTY_GRAPH);
  const [layoutMode, setLayoutModeState] = useState<LayoutMode>(readStoredLayoutMode);
  const [pinnedByLayout, setPinnedByLayout] = useState<PinnedPositionsByLayout>(
    createEmptyPinnedPositionsByLayout,
  );
  const pinnedPositions = useMemo(
    () => getPinnedPositionsForLayout(pinnedByLayout, layoutMode),
    [pinnedByLayout, layoutMode],
  );
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [collapsedNodeIds, setCollapsedNodeIds] = useState<Set<string>>(() => new Set());
  const [foldedCardIds, setFoldedCardIds] = useState<Set<string>>(() => new Set());
  const [externalFocusReq, setExternalFocusReq] = useState<{ nodeId: string; nonce: number } | null>(null);
  const [inspectorDraft, setInspectorDraft] = useState<InspectorDraft | null>(null);
  const [triageSheetOpen, setTriageSheetOpen] = useState(false);
  const [triageRawText, setTriageRawText] = useState('');
  const [triageRecallPitfalls, setTriageRecallPitfalls] = useState(true);
  const [triageAttachToSelected, setTriageAttachToSelected] = useState(false);
  const [triageSubmitting, setTriageSubmitting] = useState(false);
  const [logicBriefOpen, setLogicBriefOpen] = useState(false);
  const [briefMode, setBriefMode] = useState<DevBriefMode>('anti_pitfall_impl');
  const [undoSnapshot, setUndoSnapshot] = useState<{
    label: string;
    graph: ThinkingGraphState;
    pinnedByLayout: PinnedPositionsByLayout;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [streamingCardCount, setStreamingCardCount] = useState<number | null>(null);
  const [parallelMode, setParallelMode] = useState<ParallelCompanionMode>('smart');
  const [parallelEnvOverride, setParallelEnvOverride] = useState(false);
  const [parallelSyncDelta, setParallelSyncDelta] = useState<number | null>(null);
  const [distilling, setDistilling] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [canUpdateContext, setCanUpdateContext] = useState(isStandaloneDemo);
  const [canSendMessage, setCanSendMessage] = useState(isStandaloneDemo);
  const [stagedContext, setStagedContext] = useState<StagedContextState>(EMPTY_STAGED_CONTEXT);
  const [composeOpen, setComposeOpen] = useState(false);
  const [composeNote, setComposeNote] = useState('');
  const [composeSending, setComposeSending] = useState(false);
  const [boardPickerOpen, setBoardPickerOpen] = useState(false);
  const [graphFilterExpanded, setGraphFilterExpanded] = useState(false);
  const boardPickerRef = useRef<HTMLDivElement | null>(null);
  const composePopoverRef = useRef<HTMLDivElement | null>(null);
  const composeTriggerRef = useRef<HTMLButtonElement | null>(null);
  const composeInputRef = useRef<HTMLTextAreaElement | null>(null);
  const composeComposingRef = useRef(false);
  const reducedMotion = Boolean(useReducedMotion());
  const viewCapsule = useSlidingCapsule(viewMode);
  const briefCapsule = useSlidingCapsule(logicBriefOpen ? briefMode : null);

  useEffect(() => {
    if (typeof document !== 'undefined') {
      document.documentElement.dataset.theme = darkTheme ? 'dark' : 'light';
    }
  }, [darkTheme]);

  useEscapeLayer(boardPickerOpen, () => setBoardPickerOpen(false));
  useEscapeLayer(composeOpen, () => setComposeOpen(false));
  useEscapeLayer(refReaderOpen, () => setRefReaderOpen(false));
  useEscapeLayer(triageSheetOpen, () => setTriageSheetOpen(false));
  useEscapeLayer(logicBriefOpen, () => setLogicBriefOpen(false));
  useEscapeLayer(Boolean(inspectorDraft), () => setInspectorDraft(null));

  useEffect(() => {
    if (!boardPickerOpen) return;
    const onPointerDown = (ev: MouseEvent) => {
      if (boardPickerRef.current && !boardPickerRef.current.contains(ev.target as Node)) {
        setBoardPickerOpen(false);
      }
    };
    window.addEventListener('mousedown', onPointerDown);
    return () => {
      window.removeEventListener('mousedown', onPointerDown);
    };
  }, [boardPickerOpen]);

  useEffect(() => {
    composeComposingRef.current = false;
    if (!composeOpen) return;
    const focusHandle = window.requestAnimationFrame(() => {
      composeInputRef.current?.focus();
    });
    const onPointerDown = (ev: MouseEvent) => {
      const target = ev.target as Node;
      if (composePopoverRef.current?.contains(target)) return;
      if (composeTriggerRef.current?.contains(target)) return;
      setComposeOpen(false);
    };
    window.addEventListener('mousedown', onPointerDown);
    return () => {
      composeComposingRef.current = false;
      window.cancelAnimationFrame(focusHandle);
      window.removeEventListener('mousedown', onPointerDown);
    };
  }, [composeOpen]);

  const graphRef = useRef<ThinkingGraphState>(graph);
  graphRef.current = graph;
  const boardsRef = useRef<BoardSummaryItem[]>(boards);
  boardsRef.current = boards;
  const activeBoardIdRef = useRef<string | null>(activeBoardId);
  activeBoardIdRef.current = activeBoardId;
  const activeTitleRef = useRef<string>(activeTitle);
  activeTitleRef.current = activeTitle;
  const activeBodyRef = useRef<string>(activeBody);
  activeBodyRef.current = activeBody;
  const boardBodyLoadedRef = useRef<boolean>(false);
  const persistSuspendedRef = useRef<boolean>(false);
  const boardLoadSeqRef = useRef<number>(0);
  const inspectorDraftRef = useRef<InspectorDraft | null>(null);
  inspectorDraftRef.current = inspectorDraft;
  const layoutModeRef = useRef<LayoutMode>(layoutMode);
  layoutModeRef.current = layoutMode;
  const pinnedByLayoutRef = useRef<PinnedPositionsByLayout>(pinnedByLayout);
  pinnedByLayoutRef.current = pinnedByLayout;
  const pinnedPositionsRef = useRef<PinnedPositionMap>(pinnedPositions);
  pinnedPositionsRef.current = pinnedPositions;
  const commitPinnedByLayout = useCallback((next: PinnedPositionsByLayout) => {
    pinnedByLayoutRef.current = next;
    setPinnedByLayout(next);
    pinnedPositionsRef.current = getPinnedPositionsForLayout(next, layoutModeRef.current);
  }, []);
  const handleLayoutModeChange = useCallback((next: LayoutMode) => {
    setLayoutModeState(next);
    writeStoredLayoutMode(next);
  }, []);
  const streamBaselineRef = useRef<{
    boardId: string | null;
    pinnedSessionBoardId: string | null;
    title: string;
    graph: ThinkingGraphState;
    pinnedByLayout: PinnedPositionsByLayout;
  } | null>(null);
  const streamRafRef = useRef<number | null>(null);
  const latestPartialArgsRef = useRef<unknown>(null);
  const knownBoardSignaturesRef = useRef<Map<string, string>>(new Map());
  const knownTopBoardIdRef = useRef<string | null>(null);
  const boardSignaturesReadyRef = useRef<boolean>(false);
  const pinnedSessionBoardIdRef = useRef<string | null>(null);
  const activeContentVersionRef = useRef<number | null>(null);
  const pendingRemovedIdsRef = useRef<Set<string>>(new Set());
  const pendingPinPatchesRef = useRef<Record<string, PinPatchEntry>>({});
  const parallelSyncTimerRef = useRef<number | null>(null);

  const recordBoardListSignatures = useCallback((items: readonly BoardSummaryItem[]) => {
    const nextMap = new Map<string, string>();
    for (const item of items) {
      nextMap.set(item.board_id, computeBoardSummarySignature(item));
    }
    knownBoardSignaturesRef.current = nextMap;
    knownTopBoardIdRef.current = items[0]?.board_id ?? null;
    boardSignaturesReadyRef.current = true;
  }, []);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(null), 2800);
  }, []);

  const cancelPendingSave = useCallback(() => {
    if (saveTimerRef.current !== null) {
      window.clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
  }, []);

  const resetBoardTransientEditRefs = useCallback(() => {
    cancelPendingSave();
    pendingRemovedIdsRef.current.clear();
    pendingPinPatchesRef.current = {};
    activeContentVersionRef.current = null;
  }, [cancelPendingSave]);

  const beginBusy = useCallback((): number => {
    const token = ++busyTokenSeqRef.current;
    busyTokensRef.current.add(token);
    setBusy(true);
    return token;
  }, []);

  const endBusy = useCallback((token: number | null): void => {
    if (token === null) return;
    if (busyTokensRef.current.delete(token) && busyTokensRef.current.size === 0) {
      setBusy(false);
    }
  }, []);

  const releaseHostToolBusy = useCallback((): void => {
    if (hostToolBusyTimerRef.current !== null) {
      window.clearTimeout(hostToolBusyTimerRef.current);
      hostToolBusyTimerRef.current = null;
    }
    if (hostToolBusyTokenRef.current !== null) {
      endBusy(hostToolBusyTokenRef.current);
      hostToolBusyTokenRef.current = null;
    }
  }, [endBusy]);

  const callServerTool = useCallback(
    async (name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> => {
      if (isStandaloneDemo && !appRef.current) {
        if (name === 'pensieve_app_list_boards') {
          const seed = buildDemoSeedSnapshot();
          return {
            ok: true,
            mode: 'desktop',
            boards: boardsRef.current.length > 0 ? boardsRef.current : (seed.boards ?? []),
          };
        }
        if (name === 'pensieve_app_read_board') {
          const reqId = String(args.board_id ?? '');
          const seed = buildDemoSeedSnapshot();
          if (reqId === 'board-radix-study-02') {
            const radixNodes: ThinkingNode[] = [
              {
                id: 'rx_root',
                kind: 'issue',
                tag: '核心机理',
                dev_status: 'verified',
                label: 'RadixAttention 如何实现多轮分支推理零重算复用',
                parent_id: null,
                origin: 'node_input',
                stage: 'committed',
                note: 'docs/architecture/realtime-thinking-graph.md:42',
              },
              {
                id: 'rx_formula',
                kind: 'formula',
                tag: '命中率模型',
                label: '公共前缀共享率与首字延迟缩减关系',
                parent_id: 'rx_root',
                origin: 'node_input',
                stage: 'committed',
                latex: String.raw`\text{HitRate}_{\text{Radix}} = \frac{L_{\text{shared}}}{L_{\text{prompt}}}`,
              },
            ];
            return {
              ok: true,
              mode: 'desktop',
              board_id: 'board-radix-study-02',
              board: {
                board_id: 'board-radix-study-02',
                title: '新知识精读：RadixAttention 前缀缓存机制',
                body: '保持父子 Checkpoint 前缀字节不可变，隔离未确认旁路检索块。',
              },
              boards: boardsRef.current.length > 0 ? boardsRef.current : (seed.boards ?? []),
              graph: {
                nodes: radixNodes,
                edges: [
                  {
                    id: 'e_rx_root_rx_formula',
                    from: 'rx_root',
                    to: 'rx_formula',
                    relation: '量化推导',
                    edge_kind: 'tree',
                  },
                ],
              },
            };
          }
          return {
            ...seed,
            boards: boardsRef.current.length > 0 ? boardsRef.current : (seed.boards ?? []),
          };
        }
        if (name === 'pensieve_app_save_to_inbox') {
          return { ok: true, added: 1, kb_mode: 'sidecar' };
        }
        if (name === 'pensieve_app_search_knowledge') {
          const q = String(args.query ?? '').trim().toLowerCase();
          const demoHits = [
            {
              kind: 'card',
              id: 'board-sqlite-tuning:n-ckpt-scan',
              board_id: 'board-sqlite-tuning',
              node_id: 'n-ckpt-scan',
              title: '历史踩坑：NOT EXISTS 扫描全表 thought_checkpoints 引发溢出页读放大',
              snippet: '画板《SQLite 检索调优》 · server/thinking_graph.py:4518 改用标量窗口函数 + _SEARCH_CKPT_NODE_CACHE',
              badge: '历史踩坑',
              card_kind: 'con',
              dev_status: 'pitfall',
              note: 'server/thinking_graph.py:4518',
            },
            {
              kind: 'card',
              id: 'board-radix-study-02:n-radix-lru',
              board_id: 'board-radix-study-02',
              node_id: 'n-radix-lru',
              title: 'RadixAttention 以不可变 Checkpoint 块为单位做 LRU 前缀复用',
              snippet: '画板《新知识精读：RadixAttention》 · 严禁原地改写已固化前缀字节',
              badge: '精读结论',
              card_kind: 'conclusion',
              dev_status: 'verified',
              latex: String.raw`\text{HitRate}_{\text{Radix}} = \frac{L_{\text{shared}}}{L_{\text{prompt}}}`,
            },
            {
              kind: 'inbox',
              id: 'doc-radix-paper',
              doc_id: 'doc-radix-paper',
              title: 'SGLang RadixAttention & Prefix Cache 架构精读笔记',
              snippet: '章节：1. 前缀树共享机理 / 2. 驱逐与并发一致性边界 · 支持精确偏移摘录生卡',
              badge: '资料库',
            },
          ].filter((item) => !q || `${item.title} ${item.snippet} ${item.badge}`.toLowerCase().includes(q));
          return { ok: true, mode: 'desktop', query: String(args.query ?? ''), hits: demoHits };
        }
        if (name === 'pensieve_app_read_reference') {
          const demoContent =
            '# 1. 前缀树共享机理\n\nRadixAttention 将多轮对话与树状分支推理的 KV 缓存组织在基数树（Radix Tree）中，只要父子 Checkpoint 前缀字节保持不可变，新分支即可零重算复用公共前缀。\n\n# 2. 缓存收益与命中率公式\n\n在分支因子为 B、共享前缀长度为 L_p 的树状发散中，注意力预填充计算复杂度降低为 $$C_{\\text{prefill}} = \\mathcal{O}(L_{\\text{total}} - (B - 1)\\cdot L_p)$$ 显著缩短首字延迟（TTFT）。\n\n# 3. 工程踩坑与旁路隔离边界\n\n若将未经用户 Pin 确认的动态 RAG 检索结果直接拼入系统前缀，会导致每次请求前缀哈希漂移而彻底击穿 RadixAttention 缓存；因此旁路参考必须严格隔离在未固化区。';
          const c0 = 'RadixAttention 将多轮对话与树状分支推理的 KV 缓存组织在基数树（Radix Tree）中，只要父子 Checkpoint 前缀字节保持不可变，新分支即可零重算复用公共前缀。';
          const c1 = '在分支因子为 B、共享前缀长度为 L_p 的树状发散中，注意力预填充计算复杂度降低为 $$C_{\\text{prefill}} = \\mathcal{O}(L_{\\text{total}} - (B - 1)\\cdot L_p)$$ 显著缩短首字延迟（TTFT）。';
          const c2 = '若将未经用户 Pin 确认的动态 RAG 检索结果直接拼入系统前缀，会导致每次请求前缀哈希漂移而彻底击穿 RadixAttention 缓存；因此旁路参考必须严格隔离在未固化区。';
          const cpOffset = (sub: string) => Array.from(demoContent.slice(0, demoContent.indexOf(sub))).length;
          return {
            ok: true,
            doc_id: String(args.doc_id ?? 'doc-radix-paper'),
            title: 'SGLang RadixAttention & Prefix Cache 架构精读笔记',
            content: demoContent,
            source_path: 'docs/architecture/realtime-thinking-graph.md',
            chars: Array.from(demoContent).length,
            summary_text: '章节：1. 前缀树共享机理 / 2. 缓存收益与命中率公式 / 3. 工程踩坑与旁路隔离边界',
            outline: [
              { level: 1, heading: '1. 前缀树共享机理', char_start: 0 },
              { level: 1, heading: '2. 缓存收益与命中率公式', char_start: 108 },
              { level: 1, heading: '3. 工程踩坑与旁路隔离边界', char_start: 248 },
            ],
            chunks: [
              {
                chunk_id: 'chk-demo-0',
                chunk_index: 0,
                heading: '1. 前缀树共享机理',
                char_start: cpOffset(c0),
                char_end: cpOffset(c0) + Array.from(c0).length,
                chunk_text: c0,
              },
              {
                chunk_id: 'chk-demo-1',
                chunk_index: 1,
                heading: '2. 缓存收益与命中率公式',
                char_start: cpOffset(c1),
                char_end: cpOffset(c1) + Array.from(c1).length,
                chunk_text: c1,
              },
              {
                chunk_id: 'chk-demo-2',
                chunk_index: 2,
                heading: '3. 工程踩坑与旁路隔离边界',
                char_start: cpOffset(c2),
                char_end: cpOffset(c2) + Array.from(c2).length,
                chunk_text: c2,
              },
            ],
          };
        }
        return { ok: true };
      }
      const app = appRef.current;
      if (!app) throw new Error('尚未连接到宿主 MCP 服务');
      const rawResult = (await app.callServerTool({
        name,
        arguments: args,
      })) as ToolCallEnvelope;
      if (rawResult.isError) {
        const errText =
          rawResult.content?.find((b) => b.type === 'text' && b.text)?.text ?? `调用 ${name} 失败`;
        throw new Error(errText);
      }
      return parseEnvelopeJson(rawResult) ?? {};
    },
    [isStandaloneDemo],
  );

  const applyResolvedSnapshot = useCallback(
    (snap: BoardSnapshotPayload, options?: { preserveLoadSeq?: boolean }) => {
      if (snap.mode) setRuntimeMode(snap.mode);
      if (snap.workspace_root) setWorkspaceRoot(snap.workspace_root);
      if (snap.resolved_anchors) {
        setResolvedAnchors(snap.resolved_anchors);
      } else if (snap.graph) {
        setResolvedAnchors({});
      }
      if (snap.missing_anchors) {
        setMissingAnchors(new Set(snap.missing_anchors));
      } else if (snap.graph) {
        setMissingAnchors(new Set());
      }
      if (snap.boards) {
        boardsRef.current = snap.boards;
        setBoards(snap.boards);
        recordBoardListSignatures(snap.boards);
      }
      const incomingBoardId = snap.board?.board_id ?? snap.board_id ?? null;
      const prevBoardId = activeBoardIdRef.current;
      const boardChanged = Boolean(incomingBoardId && incomingBoardId !== prevBoardId);

      if (snap.ephemeral) {
        if (!options?.preserveLoadSeq) {
          boardLoadSeqRef.current += 1;
        }
        cancelPendingSave();
        persistSuspendedRef.current = true;
        activeBoardIdRef.current = null;
        setActiveBoardId(null);
        activeTitleRef.current = '临时推演草图（未保存）';
        setActiveTitle('临时推演草图（未保存）');
        activeBodyRef.current = '';
        setActiveBody('');
        boardBodyLoadedRef.current = false;
        if (prevBoardId !== null) {
          setSelectedNodeId(null);
          setHoveredNodeId(null);
          setCollapsedNodeIds(new Set());
          setFoldedCardIds(new Set());
          setInspectorDraft(null);
          setStagedContext(EMPTY_STAGED_CONTEXT);
          setComposeOpen(false);
          if (appRef.current?.getHostCapabilities()?.updateModelContext) {
            void appRef.current.updateModelContext({ content: [] }).catch(() => {});
          }
        }
        if (snap.graph) {
          graphRef.current = snap.graph;
          setGraph(snap.graph);
          const extracted = extractPinnedPositions(snap.graph);
          const ownerLayout =
            readStoredPinLayoutScope(incomingBoardId ? `mcp:${incomingBoardId}` : null) ??
            'vertical';
          commitPinnedByLayout(
            Object.keys(extracted).length > 0
              ? replacePinsInLayout(createEmptyPinnedPositionsByLayout(), ownerLayout, extracted)
              : createEmptyPinnedPositionsByLayout(),
          );
        }
        return;
      }

      if (incomingBoardId) {
        if (boardChanged) {
          resetBoardTransientEditRefs();
          setSelectedNodeId(null);
          setHoveredNodeId(null);
          setCollapsedNodeIds(new Set());
          setFoldedCardIds(new Set());
          setInspectorDraft(null);
          setStagedContext(EMPTY_STAGED_CONTEXT);
          setComposeOpen(false);
          if (prevBoardId !== null && appRef.current?.getHostCapabilities()?.updateModelContext) {
            void appRef.current.updateModelContext({ content: [] }).catch(() => {});
          }
          activeBoardIdRef.current = incomingBoardId;
          setActiveBoardId(incomingBoardId);
          const nextTitle =
            snap.board?.title ??
            boardsRef.current.find((b) => b.board_id === incomingBoardId)?.title ??
            '思考画板';
          activeTitleRef.current = nextTitle;
          setActiveTitle(nextTitle);
          if (snap.board && typeof snap.board.body === 'string') {
            activeBodyRef.current = snap.board.body;
            setActiveBody(snap.board.body);
            boardBodyLoadedRef.current = true;
          } else {
            activeBodyRef.current = '';
            setActiveBody('');
            boardBodyLoadedRef.current = false;
          }
        } else if (snap.board) {
          activeTitleRef.current = snap.board.title;
          setActiveTitle(snap.board.title);
          if (typeof snap.board.body === 'string') {
            activeBodyRef.current = snap.board.body;
            setActiveBody(snap.board.body);
            boardBodyLoadedRef.current = true;
          }
        }
        if (typeof snap.board?.content_version === 'number') {
          activeContentVersionRef.current = snap.board.content_version;
        }
      }

      if (snap.graph) {
        if (!options?.preserveLoadSeq) {
          boardLoadSeqRef.current += 1;
        }
        cancelPendingSave();
        persistSuspendedRef.current = false;
        graphRef.current = snap.graph;
        setGraph(snap.graph);
        const extracted = extractPinnedPositions(snap.graph);
        const scopeKey = incomingBoardId
          ? `mcp:${incomingBoardId}`
          : activeBoardIdRef.current
            ? `mcp:${activeBoardIdRef.current}`
            : null;
        const ownerLayout = readStoredPinLayoutScope(scopeKey) ?? 'vertical';
        commitPinnedByLayout(
          Object.keys(extracted).length > 0
            ? replacePinsInLayout(createEmptyPinnedPositionsByLayout(), ownerLayout, extracted)
            : createEmptyPinnedPositionsByLayout(),
        );
      }
    },
    [cancelPendingSave, commitPinnedByLayout, recordBoardListSignatures, resetBoardTransientEditRefs],
  );

  const loadBoardById = useCallback(
    async (boardId: string, options?: { clearCurrent?: boolean; silent?: boolean }) => {
      if (!boardId) return;
      const loadSeq = ++boardLoadSeqRef.current;
      if (options?.clearCurrent) {
        resetBoardTransientEditRefs();
      } else {
        cancelPendingSave();
      }
      persistSuspendedRef.current = true;
      if (options?.clearCurrent) {
        graphRef.current = EMPTY_GRAPH;
        setGraph(EMPTY_GRAPH);
        commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
        setResolvedAnchors({});
        setMissingAnchors(new Set());
        setSelectedNodeId(null);
        setHoveredNodeId(null);
        setCollapsedNodeIds(new Set());
        setFoldedCardIds(new Set());
        setInspectorDraft(null);
        setStagedContext(EMPTY_STAGED_CONTEXT);
        setComposeOpen(false);
        if (appRef.current?.getHostCapabilities()?.updateModelContext) {
          void appRef.current.updateModelContext({ content: [] }).catch(() => {});
        }
      }
      const busyToken = options?.silent ? null : beginBusy();
      try {
        const res = await callServerTool('pensieve_app_read_board', { board_id: boardId });
        if (boardLoadSeqRef.current !== loadSeq) return;
        const snap = extractSnapshot(res);
        if (snap && snap.graph) {
          applyResolvedSnapshot(snap, { preserveLoadSeq: true });
        } else {
          if (snap) applyResolvedSnapshot({ ...snap, graph: EMPTY_GRAPH }, { preserveLoadSeq: true });
          persistSuspendedRef.current = true;
        }
      } catch (err) {
        if (boardLoadSeqRef.current === loadSeq && !options?.silent) {
          showToast(err instanceof Error ? err.message : '打开画板失败，已暂停自动保存');
        }
      } finally {
        endBusy(busyToken);
      }
    },
    [applyResolvedSnapshot, beginBusy, callServerTool, cancelPendingSave, commitPinnedByLayout, endBusy, resetBoardTransientEditRefs, showToast],
  );

  const applySnapshot = useCallback(
    (snap: BoardSnapshotPayload) => {
      const transition = resolveSnapshotTransition(activeBoardIdRef.current, snap);

      if (transition.kind === 'switch_and_load') {
        const incomingBoardId = transition.boardId;
        if (snap.mode) setRuntimeMode(snap.mode);
        if (snap.workspace_root) setWorkspaceRoot(snap.workspace_root);
        if (snap.boards) {
          boardsRef.current = snap.boards;
          setBoards(snap.boards);
          recordBoardListSignatures(snap.boards);
        }
        resetBoardTransientEditRefs();
        persistSuspendedRef.current = true;
        activeBoardIdRef.current = incomingBoardId;
        setActiveBoardId(incomingBoardId);
        const nextTitle =
          snap.board?.title ??
          boardsRef.current.find((b) => b.board_id === incomingBoardId)?.title ??
          '思考画板';
        activeTitleRef.current = nextTitle;
        setActiveTitle(nextTitle);
        if (snap.board && typeof snap.board.body === 'string') {
          activeBodyRef.current = snap.board.body;
          setActiveBody(snap.board.body);
          boardBodyLoadedRef.current = true;
        } else {
          activeBodyRef.current = '';
          setActiveBody('');
          boardBodyLoadedRef.current = false;
        }
        graphRef.current = EMPTY_GRAPH;
        setGraph(EMPTY_GRAPH);
        commitPinnedByLayout(createEmptyPinnedPositionsByLayout());
        setSelectedNodeId(null);
        setHoveredNodeId(null);
        setCollapsedNodeIds(new Set());
        setFoldedCardIds(new Set());
        setInspectorDraft(null);
        setStagedContext(EMPTY_STAGED_CONTEXT);
        setComposeOpen(false);
        if (appRef.current?.getHostCapabilities()?.updateModelContext) {
          void appRef.current.updateModelContext({ content: [] }).catch(() => {});
        }
        void loadBoardById(incomingBoardId);
        return;
      }

      applyResolvedSnapshot(snap);
    },
    [applyResolvedSnapshot, commitPinnedByLayout, loadBoardById, recordBoardListSignatures, resetBoardTransientEditRefs],
  );

  const refreshBoardList = useCallback(
    async (options?: { silent?: boolean; autoLoadIfEmpty?: boolean }) => {
      const autoLoad = options?.autoLoadIfEmpty ?? true;
      try {
        const res = await callServerTool('pensieve_app_list_boards', {});
        const snap = extractSnapshot(res);
        if (snap) {
          if (snap.mode) setRuntimeMode(snap.mode);
          if (snap.workspace_root) setWorkspaceRoot(snap.workspace_root);
          if (snap.boards) {
            boardsRef.current = snap.boards;
            setBoards(snap.boards);
            recordBoardListSignatures(snap.boards);
            const currentId = activeBoardIdRef.current;
            if (currentId && activeTitleRef.current === '思考画板') {
              const matched = snap.boards.find((b) => b.board_id === currentId);
              if (matched) {
                activeTitleRef.current = matched.title;
                setActiveTitle(matched.title);
              }
            }
            if (autoLoad && !currentId && snap.boards.length > 0) {
              const preferred = snap.boards.find((b) => b.node_count > 0) ?? snap.boards[0]!;
              await loadBoardById(preferred.board_id);
            }
          }
        }
      } catch (err) {
        if (!options?.silent) {
          showToast(err instanceof Error ? err.message : '读取画板列表失败');
        }
      }
    },
    [callServerTool, loadBoardById, recordBoardListSignatures, showToast],
  );

  const schedulePersistGraph = useCallback(
    (
      nextGraph: ThinkingGraphState,
      options?: {
        layoutOnly?: boolean;
        removedNodeIds?: readonly string[];
        pinPatches?: Record<string, PinPatchEntry>;
      },
    ) => {
      graphRef.current = nextGraph;
      const bid = activeBoardIdRef.current;
      if (!bid || persistSuspendedRef.current) return;
      if (options?.removedNodeIds) {
        for (const rid of options.removedNodeIds) {
          if (rid.trim()) pendingRemovedIdsRef.current.add(rid.trim());
        }
      }
      if (options?.pinPatches) {
        pendingPinPatchesRef.current = {
          ...pendingPinPatchesRef.current,
          ...options.pinPatches,
        };
      }
      cancelPendingSave();
      const isLayoutOnly = Boolean(options?.layoutOnly) && pendingRemovedIdsRef.current.size === 0;
      saveTimerRef.current = window.setTimeout(() => {
        saveTimerRef.current = null;
        if (persistSuspendedRef.current || activeBoardIdRef.current !== bid) return;
        const removedSnapshot = Array.from(pendingRemovedIdsRef.current);
        pendingRemovedIdsRef.current.clear();
        const pinPatchesSnapshot = pendingPinPatchesRef.current;
        pendingPinPatchesRef.current = {};
        const saveArgs: Record<string, unknown> = {
          board_id: bid,
          title: activeTitleRef.current,
          graph: nextGraph,
          layout_only: isLayoutOnly,
        };
        if (activeContentVersionRef.current !== null) {
          saveArgs.base_content_version = activeContentVersionRef.current;
        }
        if (!isLayoutOnly) {
          saveArgs.removed_node_ids = removedSnapshot;
        }
        if (isLayoutOnly && Object.keys(pinPatchesSnapshot).length > 0) {
          saveArgs.pin_patches = pinPatchesSnapshot;
        }
        if (boardBodyLoadedRef.current) {
          saveArgs.body = activeBodyRef.current;
        }
        void callServerTool('pensieve_app_save_graph', saveArgs)
          .then((res) => {
            if (activeBoardIdRef.current !== bid) return;
            const savedSnap = extractSnapshot(res);
            let localGraphAlignedWithServer = true;
            if (savedSnap?.graph) {
              const currentIds = new Set(graphRef.current.nodes.map((n) => n.id));
              const serverDiffers =
                savedSnap.graph.nodes.length !== currentIds.size ||
                savedSnap.graph.nodes.some((n) => !currentIds.has(n.id));
              if (serverDiffers) {
                if (saveTimerRef.current === null && inspectorDraftRef.current === null) {
                  graphRef.current = savedSnap.graph;
                  setGraph(savedSnap.graph);
                } else {
                  localGraphAlignedWithServer = false;
                }
              }
            }
            if (localGraphAlignedWithServer) {
              if (typeof savedSnap?.board?.content_version === 'number') {
                activeContentVersionRef.current = savedSnap.board.content_version;
              }
              if (savedSnap?.boards) {
                boardsRef.current = savedSnap.boards;
                setBoards(savedSnap.boards);
                recordBoardListSignatures(savedSnap.boards);
              } else {
                void refreshBoardList({ silent: true, autoLoadIfEmpty: false });
              }
            } else if (savedSnap?.boards) {
              boardsRef.current = savedSnap.boards;
              setBoards(savedSnap.boards);
            }
          })
          .catch((err: unknown) => {
            if (activeBoardIdRef.current === bid) {
              for (const rid of removedSnapshot) {
                pendingRemovedIdsRef.current.add(rid);
              }
              if (Object.keys(pinPatchesSnapshot).length > 0) {
                pendingPinPatchesRef.current = {
                  ...pinPatchesSnapshot,
                  ...pendingPinPatchesRef.current,
                };
              }
            }
            showToast(err instanceof Error ? err.message : '自动保存失败');
          });
      }, 320);
    },
    [callServerTool, cancelPendingSave, recordBoardListSignatures, refreshBoardList, showToast],
  );

  const clearStreamPreviewTimer = useCallback(() => {
    if (streamRafRef.current !== null) {
      window.cancelAnimationFrame(streamRafRef.current);
      streamRafRef.current = null;
    }
    latestPartialArgsRef.current = null;
  }, []);

  const rollbackStreamPreviewIfNeeded = useCallback(() => {
    clearStreamPreviewTimer();
    const base = streamBaselineRef.current;
    if (!base) {
      setStreamingCardCount(null);
      return;
    }
    streamBaselineRef.current = null;
    setStreamingCardCount(null);
    activeBoardIdRef.current = base.boardId;
    setActiveBoardId(base.boardId);
    pinnedSessionBoardIdRef.current = base.pinnedSessionBoardId;
    activeTitleRef.current = base.title;
    setActiveTitle(base.title);
    graphRef.current = base.graph;
    setGraph(base.graph);
    commitPinnedByLayout(base.pinnedByLayout);
    persistSuspendedRef.current = false;
  }, [clearStreamPreviewTimer, commitPinnedByLayout]);

  const applyStreamingToolArgs = useCallback(
    (rawArgs: unknown): boolean => {
      const base = streamBaselineRef.current ?? {
        boardId: activeBoardIdRef.current,
        pinnedSessionBoardId: pinnedSessionBoardIdRef.current,
        title: activeTitleRef.current,
        graph: graphRef.current,
        pinnedByLayout: pinnedByLayoutRef.current,
      };
      const projected = projectPartialStreamingGraph({
        baseGraph: base.graph,
        baseBoardId: base.boardId,
        baseTitle: base.title,
        rawArgs,
      });
      if (!projected) return false;

      if (!streamBaselineRef.current) {
        cancelPendingSave();
        persistSuspendedRef.current = true;
        streamBaselineRef.current = base;
      }
      activeTitleRef.current = projected.title;
      setActiveTitle(projected.title);
      graphRef.current = projected.graph;
      setGraph(projected.graph);
      setStreamingCardCount(projected.graph.nodes.length);
      return true;
    },
    [cancelPendingSave],
  );

  useEffect(() => {
    if (isStandaloneDemo) {
      applyResolvedSnapshot(buildDemoSeedSnapshot());
      return;
    }

    if (typeof window !== 'undefined' && isStandaloneWindow(window)) {
      appRef.current = null;
      return;
    }

    const app = new App(
      { name: 'Pensieve Thinking Board', version: '0.3.0' },
      {},
    );
    appRef.current = app;

    app.ontoolinputpartial = (params) => {
      latestPartialArgsRef.current = params.arguments;
      if (hostToolBusyTimerRef.current !== null) {
        window.clearTimeout(hostToolBusyTimerRef.current);
      }
      hostToolBusyTimerRef.current = window.setTimeout(() => {
        releaseHostToolBusy();
        setStreamingCardCount(null);
      }, 15000);
      if (streamRafRef.current === null) {
        streamRafRef.current = window.requestAnimationFrame(() => {
          streamRafRef.current = null;
          applyStreamingToolArgs(latestPartialArgsRef.current);
        });
      }
    };

    app.ontoolinput = (params) => {
      clearStreamPreviewTimer();
      releaseHostToolBusy();
      if (isRecord(params.arguments)) {
        const argBoardId =
          typeof params.arguments.board_id === 'string' && params.arguments.board_id.trim()
            ? params.arguments.board_id.trim()
            : null;
        if (argBoardId) {
          pinnedSessionBoardIdRef.current = argBoardId;
        }
      }
      const streamed = applyStreamingToolArgs(params.arguments);
      if (!streamed) {
        hostToolBusyTokenRef.current = beginBusy();
      }
      // 若宿主在 >1MiB 历史步骤重放时仅下发 tool-input 不下发 tool-result，超时自动释放防锁死
      hostToolBusyTimerRef.current = window.setTimeout(() => {
        releaseHostToolBusy();
        streamBaselineRef.current = null;
        setStreamingCardCount(null);
        persistSuspendedRef.current = false;
      }, 12000);
      setStagedContext(EMPTY_STAGED_CONTEXT);
      setComposeOpen(false);
    };

    app.ontoolresult = (result) => {
      clearStreamPreviewTimer();
      releaseHostToolBusy();
      const envelope = result as ToolCallEnvelope;
      if (envelope.isError) {
        rollbackStreamPreviewIfNeeded();
        return;
      }
      streamBaselineRef.current = null;
      setStreamingCardCount(null);
      const parsed = parseEnvelopeJson(envelope);
      const snap = extractSnapshot(parsed);
      if (snap) {
        const resultBoardId = snap.board?.board_id ?? snap.board_id ?? null;
        if (resultBoardId && !snap.ephemeral) {
          pinnedSessionBoardIdRef.current = resultBoardId;
        }
        applySnapshot(snap);
        if (!snap.boards) {
          void refreshBoardList({ silent: true, autoLoadIfEmpty: false });
        }
      } else {
        persistSuspendedRef.current = false;
      }
    };

    app.ontoolcancelled = () => {
      releaseHostToolBusy();
      rollbackStreamPreviewIfNeeded();
    };

    app.onhostcontextchanged = (ctx) => {
      if (ctx.theme) {
        applyDocumentTheme(ctx.theme);
        setDarkTheme(ctx.theme === 'dark');
      }
      if (ctx.styles?.variables) {
        applySafeHostTypography(ctx.styles.variables);
      }
    };

    void app
      .connect()
      .then(() => {
        setConnected(true);
        const ctx = app.getHostContext();
        if (ctx?.theme) {
          applyDocumentTheme(ctx.theme);
          setDarkTheme(ctx.theme === 'dark');
        }
        if (ctx?.styles?.variables) {
          applySafeHostTypography(ctx.styles.variables);
        }
        const caps = app.getHostCapabilities();
        setCanUpdateContext(Boolean(caps?.updateModelContext));
        setCanSendMessage(Boolean(caps?.message));
        void refreshBoardList();
        void callServerTool('pensieve_app_get_parallel_status', {})
          .then((res) => {
            const m = String(res.parallel_mode ?? '').trim();
            if (m === 'smart' || m === 'always' || m === 'off') {
              setParallelMode(m);
            }
            setParallelEnvOverride(Boolean(res.env_override));
          })
          .catch(() => {});
      })
      .catch((err: unknown) => {
        const classified = classifyHostConnectError(err);
        if (classified.isStandaloneFallback) {
          appRef.current = null;
        }
        if (classified.message) {
          showToast(classified.message);
        }
      });

    return () => {
      clearStreamPreviewTimer();
      releaseHostToolBusy();
      if (saveTimerRef.current !== null) window.clearTimeout(saveTimerRef.current);
      if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
      if (undoTimerRef.current !== null) window.clearTimeout(undoTimerRef.current);
      if (parallelSyncTimerRef.current !== null) window.clearTimeout(parallelSyncTimerRef.current);
    };
  }, [
    applyResolvedSnapshot,
    applySnapshot,
    applyStreamingToolArgs,
    beginBusy,
    clearStreamPreviewTimer,
    isStandaloneDemo,
    refreshBoardList,
    releaseHostToolBusy,
    rollbackStreamPreviewIfNeeded,
    showToast,
  ]);

  // 后台轻量指纹监听：当左侧 Agent 通过 pensieve_push_cards / triage_diagnostic / attach_reference
  // 或桌面端更新画板时，无需二次调用 pensieve_open_board 即可在 1 秒内无感长出新卡片。
  useEffect(() => {
    if (!connected || isStandaloneDemo) return;
    let disposed = false;
    let timerId: number | null = null;

    const scheduleNext = () => {
      if (disposed) return;
      timerId = window.setTimeout(() => {
        void pollOnce();
      }, 1100);
    };

    const pollOnce = async () => {
      if (disposed) return;
      if (
        (typeof document !== 'undefined' && document.hidden) ||
        streamBaselineRef.current !== null ||
        busyTokensRef.current.size > 0 ||
        saveTimerRef.current !== null ||
        persistSuspendedRef.current ||
        inspectorDraftRef.current !== null
      ) {
        scheduleNext();
        return;
      }
      try {
        const res = await callServerTool('pensieve_app_list_boards', {});
        if (disposed || streamBaselineRef.current !== null) {
          scheduleNext();
          return;
        }
        const snap = extractSnapshot(res);
        if (snap?.mode) setRuntimeMode(snap.mode);
        if (snap?.boards) {
          const decision = detectExternalBoardUpdate({
            activeBoardId: activeBoardIdRef.current,
            pinnedSessionBoardId: pinnedSessionBoardIdRef.current,
            knownSignatures: knownBoardSignaturesRef.current,
            knownTopBoardId: knownTopBoardIdRef.current,
            isBaselineInitialized: boardSignaturesReadyRef.current,
            boards: snap.boards,
          });
          boardsRef.current = snap.boards;
          setBoards(snap.boards);
          recordBoardListSignatures(snap.boards);

          if (decision.action === 'switch_to_board' || decision.action === 'reload_active_board') {
            const prevCount = graphRef.current.nodes.length;
            await loadBoardById(decision.boardId, { clearCurrent: false, silent: true });
            const grown = graphRef.current.nodes.length - prevCount;
            if (
              decision.action === 'reload_active_board' &&
              activeBoardIdRef.current === decision.boardId &&
              grown > 0
            ) {
              setParallelSyncDelta(grown);
              if (parallelSyncTimerRef.current !== null) {
                window.clearTimeout(parallelSyncTimerRef.current);
              }
              parallelSyncTimerRef.current = window.setTimeout(() => {
                setParallelSyncDelta(null);
                parallelSyncTimerRef.current = null;
              }, 2600);
            }
          } else if (!activeBoardIdRef.current && snap.boards.length > 0) {
            const preferred = snap.boards.find((b) => b.node_count > 0) ?? snap.boards[0]!;
            await loadBoardById(preferred.board_id, { clearCurrent: false, silent: true });
          }
        }
      } catch {
        // 静默忽略后台心跳瞬时抖动，不弹 toast 打断用户
      } finally {
        scheduleNext();
      }
    };

    scheduleNext();
    return () => {
      disposed = true;
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [callServerTool, connected, isStandaloneDemo, loadBoardById, recordBoardListSignatures]);

  const handleSelectBoard = useCallback(
    async (boardId: string) => {
      if (!boardId) return;
      pinnedSessionBoardIdRef.current = boardId;
      const switching = boardId !== activeBoardIdRef.current;
      if (switching) {
        resetBoardTransientEditRefs();
        activeBoardIdRef.current = boardId;
        setActiveBoardId(boardId);
        const matched = boardsRef.current.find((b) => b.board_id === boardId);
        if (matched) {
          activeTitleRef.current = matched.title;
          setActiveTitle(matched.title);
        }
        activeBodyRef.current = '';
        setActiveBody('');
        boardBodyLoadedRef.current = false;
      }
      await loadBoardById(boardId, { clearCurrent: switching });
    },
    [loadBoardById, resetBoardTransientEditRefs],
  );

  const handleCreateBoard = useCallback(async () => {
    const busyToken = beginBusy();
    try {
      const res = await callServerTool('pensieve_app_save_graph', {
        title: `思考画板 ${new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' })}`,
        body: '',
        graph: EMPTY_GRAPH,
      });
      const snap = extractSnapshot(res);
      if (snap) {
        const createdId = snap.board?.board_id ?? snap.board_id ?? null;
        if (createdId) pinnedSessionBoardIdRef.current = createdId;
        applySnapshot(snap);
      }
      await refreshBoardList();
      showToast('已新建思考画板');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '新建画板失败');
    } finally {
      endBusy(busyToken);
    }
  }, [applySnapshot, beginBusy, callServerTool, endBusy, refreshBoardList, showToast]);

  const handlePinPosition = useCallback(
    (nodeId: string, pos: Point2D) => {
      const mode = layoutModeRef.current;
      const scopeKey = activeBoardIdRef.current ? `mcp:${activeBoardIdRef.current}` : null;
      writeStoredPinLayoutScope(scopeKey, mode);
      const nextByLayout = setPinnedPositionInLayout(
        pinnedByLayoutRef.current,
        mode,
        nodeId,
        pos,
      );
      commitPinnedByLayout(nextByLayout);
      const activePins = getPinnedPositionsForLayout(nextByLayout, mode);
      setGraph((prev) => {
        const next: ThinkingGraphState = {
          nodes: prev.nodes.map((n) => {
            const pinnedCoord = activePins[n.id];
            return pinnedCoord
              ? {
                  ...n,
                  pinned: true,
                  x: Math.round(pinnedCoord.x),
                  y: Math.round(pinnedCoord.y),
                }
              : n.pinned
                ? { ...n, pinned: false, x: undefined, y: undefined }
                : n;
          }),
          edges: prev.edges,
        };
        schedulePersistGraph(next, {
          layoutOnly: true,
          pinPatches: {
            [nodeId]: {
              pinned: true,
              x: Math.round(pos.x),
              y: Math.round(pos.y),
            },
          },
        });
        return next;
      });
    },
    [commitPinnedByLayout, schedulePersistGraph],
  );

  const handleUnlockPin = useCallback(
    (nodeId: string) => {
      commitPinnedByLayout(
        unlockPinInLayout(pinnedByLayoutRef.current, layoutModeRef.current, nodeId),
      );
      setGraph((prev) => {
        const next: ThinkingGraphState = {
          nodes: prev.nodes.map((n) =>
            n.id === nodeId ? { ...n, pinned: false, x: undefined, y: undefined } : n,
          ),
          edges: prev.edges,
        };
        schedulePersistGraph(next, {
          layoutOnly: true,
          pinPatches: { [nodeId]: { pinned: false } },
        });
        return next;
      });
    },
    [commitPinnedByLayout, schedulePersistGraph],
  );

  const handleResetAllPins = useCallback(() => {
    commitPinnedByLayout(
      clearPinsInLayout(pinnedByLayoutRef.current, layoutModeRef.current),
    );
    setGraph((prev) => {
      if (!prev.nodes.some((n) => n.pinned)) return prev;
      const resetPatches: Record<string, PinPatchEntry> = {};
      for (const n of prev.nodes) {
        if (n.pinned) resetPatches[n.id] = { pinned: false };
      }
      const next: ThinkingGraphState = {
        nodes: prev.nodes.map((n) =>
          n.pinned ? { ...n, pinned: false, x: undefined, y: undefined } : n,
        ),
        edges: prev.edges,
      };
      schedulePersistGraph(next, { layoutOnly: true, pinPatches: resetPatches });
      return next;
    });
  }, [commitPinnedByLayout, schedulePersistGraph]);

  const handleOpenInspector = useCallback((node: ThinkingNode) => {
    setSelectedNodeId(node.id);
    setInspectorDraft({
      nodeId: node.id,
      label: node.label,
      kind: node.kind === 'ghost_question' ? 'issue' : node.kind,
      tag: node.tag ?? '',
      devStatus: node.dev_status ?? '',
      note: node.note ?? '',
      latex: node.latex ?? '',
    });
  }, []);

  const handleCommitInspector = useCallback(() => {
    if (!inspectorDraft) return;
    const cleanLabel = inspectorDraft.label.trim();
    if (!cleanLabel) {
      showToast('卡片标题不能为空');
      return;
    }
    const cleanTag = cleanCardTag(inspectorDraft.tag);
    const cleanLatex = normalizeLatexInput(inspectorDraft.latex);
    const cleanNote = inspectorDraft.note.trim();
    const nextGraph: ThinkingGraphState = {
      nodes: graphRef.current.nodes.map((n) => {
        if (n.id !== inspectorDraft.nodeId) return n;
        const { icon: _removedIcon, ...restNode } = n;
        const updated: ThinkingNode = {
          ...restNode,
          kind: inspectorDraft.kind,
          label: cleanLabel,
          stage: 'committed',
          tag: cleanTag || undefined,
          dev_status: inspectorDraft.devStatus || undefined,
          note: cleanNote || undefined,
          latex: cleanLatex || undefined,
        };
        return updated;
      }),
      edges: graphRef.current.edges,
    };
    setGraph(nextGraph);
    schedulePersistGraph(nextGraph);
    setInspectorDraft(null);
    showToast('已保存卡片修改');
  }, [inspectorDraft, schedulePersistGraph, showToast]);

  const handleCycleNodeDevStatus = useCallback(
    (node: ThinkingNode) => {
      const nextStatus = nextDevStatusCycle(node.dev_status);
      const nextGraph: ThinkingGraphState = {
        nodes: graphRef.current.nodes.map((n) =>
          n.id === node.id ? { ...n, dev_status: nextStatus } : n,
        ),
        edges: graphRef.current.edges,
      };
      setGraph(nextGraph);
      schedulePersistGraph(nextGraph);
      setInspectorDraft((prev) =>
        prev && prev.nodeId === node.id ? { ...prev, devStatus: nextStatus ?? '' } : prev,
      );
    },
    [schedulePersistGraph],
  );

  const handleAdoptCandidate = useCallback(
    (node: ThinkingNode) => {
      const nextGraph: ThinkingGraphState = {
        nodes: graphRef.current.nodes.map((n) =>
          n.id === node.id ? { ...n, stage: 'committed' } : n,
        ),
        edges: graphRef.current.edges,
      };
      setGraph(nextGraph);
      setSelectedNodeId(node.id);
      schedulePersistGraph(nextGraph);
      showToast(`已采纳卡片「${node.label.slice(0, 18)}」`);
    },
    [schedulePersistGraph, showToast],
  );

  const handleAddManualNode = useCallback(
    async (input: ManualAddNodeInput) => {
      const nid = `n_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      const parentId = input.parentNodeId;
      const cleanLatex = input.latex?.trim();
      const nextNode: ThinkingNode = {
        id: nid,
        kind: input.kind,
        label: input.label,
        parent_id: parentId,
        note: input.note,
        ...(cleanLatex ? { latex: cleanLatex } : {}),
        origin: 'node_input',
        stage: 'committed',
      };
      const nextGraph: ThinkingGraphState = {
        nodes: [...graphRef.current.nodes, nextNode],
        edges: parentId
          ? [
              ...graphRef.current.edges,
              {
                id: `e_${parentId}_${nid}`,
                from: parentId,
                to: nid,
                relation: '展开',
                edge_kind: 'tree',
              },
            ]
          : graphRef.current.edges,
      };
      setGraph(nextGraph);
      setSelectedNodeId(nid);
      schedulePersistGraph(nextGraph);
      return nid;
    },
    [schedulePersistGraph],
  );

  const handleQuickAddSubCard = useCallback(
    (parentNode: ThinkingNode | null) => {
      const nid = `n_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      const parentId = parentNode?.id ?? null;
      const nextNode: ThinkingNode = {
        id: nid,
        kind: parentNode ? 'fact' : 'issue',
        label: parentNode ? '新排查线索 / 笔记' : '新核心议题',
        parent_id: parentId,
        dev_status: parentNode ? 'open' : undefined,
        origin: 'node_input',
        stage: 'committed',
      };
      const nextGraph: ThinkingGraphState = {
        nodes: [...graphRef.current.nodes, nextNode],
        edges: parentId
          ? [
              ...graphRef.current.edges,
              {
                id: `e_${parentId}_${nid}`,
                from: parentId,
                to: nid,
                relation: '展开',
                edge_kind: 'tree',
              },
            ]
          : graphRef.current.edges,
      };
      setGraph(nextGraph);
      schedulePersistGraph(nextGraph);
      handleOpenInspector(nextNode);
    },
    [handleOpenInspector, schedulePersistGraph],
  );

  const handleDeleteNode = useCallback(
    (nodeId: string, options?: { cascade?: boolean }) => {
      const prevGraphSnapshot = graphRef.current;
      const targetNode = prevGraphSnapshot.nodes.find((n) => n.id === nodeId);
      if (!targetNode) return;
      setUndoSnapshot({
        label: targetNode.label,
        graph: prevGraphSnapshot,
        pinnedByLayout: pinnedByLayoutRef.current,
      });
      if (undoTimerRef.current !== null) window.clearTimeout(undoTimerRef.current);
      undoTimerRef.current = window.setTimeout(() => {
        setUndoSnapshot(null);
        undoTimerRef.current = null;
      }, 6500);

      const promotedParentId = targetNode.parent_id ?? null;
      const impact = computeDeleteNodeImpact(prevGraphSnapshot, nodeId, Boolean(options?.cascade));
      const nextNodes = prevGraphSnapshot.nodes
        .filter((n) => !impact.removedIds.has(n.id))
        .map((n) =>
          impact.promotedIds.has(n.id) ? { ...n, parent_id: promotedParentId } : n,
        );
      const nextEdges = prevGraphSnapshot.edges.filter(
        (e) => !impact.removedIds.has(e.from) && !impact.removedIds.has(e.to),
      );
      if (promotedParentId) {
        for (const pid of impact.promotedIds) {
          nextEdges.push({
            id: `e_${promotedParentId}_${pid}`,
            from: promotedParentId,
            to: pid,
            relation: '展开',
            edge_kind: 'tree',
          });
        }
      }
      const nextGraph: ThinkingGraphState = { nodes: nextNodes, edges: nextEdges };
      const aliveIds = new Set(nextNodes.map((n) => n.id));
      commitPinnedByLayout(prunePinnedPositionsByLayout(pinnedByLayoutRef.current, aliveIds));
      setGraph(nextGraph);
      setSelectedNodeId((prev) => (prev && impact.removedIds.has(prev) ? null : prev));
      setInspectorDraft((prev) => (prev && impact.removedIds.has(prev.nodeId) ? null : prev));
      setStagedContext((prev) => {
        const pruned = pruneStagedContextForGraph(prev, nextGraph);
        if (pruned !== prev && appRef.current && canUpdateContext) {
          const nextBlocks = buildStagedModelContextBlocks({
            staged: pruned,
            graph: nextGraph,
            boardTitle: activeTitleRef.current,
          });
          void appRef.current.updateModelContext({ content: nextBlocks }).catch(() => {});
        }
        return pruned;
      });
      schedulePersistGraph(nextGraph, { removedNodeIds: Array.from(impact.removedIds) });
    },
    [canUpdateContext, commitPinnedByLayout, schedulePersistGraph],
  );

  const handleUndoDelete = useCallback(() => {
    if (!undoSnapshot) return;
    if (undoTimerRef.current !== null) {
      window.clearTimeout(undoTimerRef.current);
      undoTimerRef.current = null;
    }
    pendingRemovedIdsRef.current.clear();
    setGraph(undoSnapshot.graph);
    commitPinnedByLayout(undoSnapshot.pinnedByLayout);
    schedulePersistGraph(undoSnapshot.graph);
    setUndoSnapshot(null);
    showToast('已恢复刚删除的卡片');
  }, [commitPinnedByLayout, schedulePersistGraph, showToast, undoSnapshot]);

  const handleCycleParallelMode = useCallback(async () => {
    if (parallelEnvOverride) {
      showToast('当前已由环境变量 PENSIEVE_PARALLEL_MODE 锁定模式');
      return;
    }
    const prevMode = parallelMode;
    const order: readonly ParallelCompanionMode[] = ['smart', 'always', 'off'];
    const nextMode = order[(order.indexOf(prevMode) + 1) % order.length]!;
    setParallelMode(nextMode);
    if (!connected || isStandaloneDemo) return;
    try {
      await callServerTool('pensieve_app_set_parallel_mode', { mode: nextMode });
      const labelMap: Record<ParallelCompanionMode, string> = {
        smart: '智能伴随（复杂任务自动长卡）',
        always: '全量伴随（所有新对话自动长卡）',
        off: '已暂停后台伴随长卡',
      };
      showToast(labelMap[nextMode]);
    } catch (err) {
      setParallelMode(prevMode);
      showToast(err instanceof Error ? err.message : '切换伴随模式失败');
    }
  }, [callServerTool, connected, isStandaloneDemo, parallelEnvOverride, parallelMode, showToast]);

  const handleImportFile = useCallback(
    async (filePayload: ReadImportFileResult) => {
      const busyToken = beginBusy();
      try {
        const res = await callServerTool('pensieve_app_import_board', {
          filename: filePayload.filename,
          format: filePayload.format,
          content_text: filePayload.contentText,
          content_base64: filePayload.contentBase64,
        });
        const snap = extractSnapshot(res);
        if (snap) applySnapshot(snap);
        await refreshBoardList();
        showToast(`已导入画板「${snap?.board?.title ?? filePayload.filename}」`);
      } catch (err) {
        const msg = err instanceof Error ? err.message : '导入失败';
        showToast(msg);
        throw err instanceof Error ? err : new Error(msg);
      } finally {
        endBusy(busyToken);
      }
    },
    [applySnapshot, beginBusy, callServerTool, endBusy, refreshBoardList, showToast],
  );

  const handleExportFormat = useCallback(
    async (
      format: BoardExportFormat,
      includeCandidates: boolean,
      svgTheme: SvgExportTheme = 'adaptive',
    ) => {
      if (format === 'svg' || format === 'png') {
        try {
          const exportMeta = await exportGraphAsSvgOrPng(format, {
            graph: graphRef.current,
            title: activeTitleRef.current,
            pinnedPositions,
            layoutMode,
            includeCandidates,
            dark: darkTheme,
            svgTheme,
          });
          showToast(
            format === 'png' && exportMeta.downscaled
              ? `已导出 PNG（画板较大已缩放至 ${Math.round(exportMeta.scale * 100)}%，建议同步导出 SVG）`
              : `已导出 ${format.toUpperCase()}`,
          );
          return;
        } catch (err) {
          const msg = err instanceof Error ? err.message : '导出图像失败';
          showToast(msg);
          throw err instanceof Error ? err : new Error(msg);
        }
      }
      const bid = activeBoardIdRef.current;
      if (!bid) {
        if (format === 'dossier') {
          const md = buildClientResearchDossier({
            title: activeTitleRef.current,
            graph: graphRef.current,
            includeCandidates,
          });
          const fname = `${sanitizeFileStem(activeTitleRef.current)}.dossier.md`;
          triggerBlobDownload(new Blob([md], { type: 'text/markdown;charset=utf-8' }), fname);
          showToast(`已导出 ${fname}`);
          return;
        }
        showToast('请先保存或选择一个画板');
        return;
      }
      const busyToken = beginBusy();
      try {
        const res = (await callServerTool('pensieve_app_export_board', {
          board_id: bid,
          format,
          include_candidates: includeCandidates,
          svg_theme: svgTheme,
        })) as ExportToolPayload;
        if (res.content_base64 && res.filename && res.mime_type) {
          triggerBase64Download(res.content_base64, res.mime_type, res.filename);
          showToast(`已导出 ${res.filename}`);
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : '导出失败';
        showToast(msg);
        throw err instanceof Error ? err : new Error(msg);
      } finally {
        endBusy(busyToken);
      }
    },
    [beginBusy, callServerTool, darkTheme, endBusy, layoutMode, pinnedPositions, showToast],
  );

  const handlePreviewExportFormat = useCallback(
    async (
      format: PreviewableExportFormat,
      opts: { includeCandidates: boolean; svgTheme: SvgExportTheme },
    ): Promise<ExportPreviewPayload> => {
      const stem = sanitizeFileStem(activeTitleRef.current);
      if (format === 'svg') {
        const { svg } = buildGraphSvgMarkup({
          graph: graphRef.current,
          title: activeTitleRef.current,
          pinnedPositions,
          layoutMode,
          includeCandidates: opts.includeCandidates,
          dark: darkTheme,
          svgTheme: opts.svgTheme,
        });
        return {
          format: 'svg',
          filename: `${stem}.svg`,
          mimeType: 'image/svg+xml;charset=utf-8',
          content: svg,
        };
      }
      const bid = activeBoardIdRef.current;
      if (bid && connected) {
        const res = (await callServerTool('pensieve_app_export_board', {
          board_id: bid,
          format,
          include_candidates: opts.includeCandidates,
          svg_theme: opts.svgTheme,
        })) as ExportToolPayload & { content_text?: string };
        if (typeof res.content_text === 'string' && res.filename) {
          return {
            format,
            filename: res.filename,
            mimeType: res.mime_type ?? 'text/markdown;charset=utf-8',
            content: res.content_text,
          };
        }
      }
      return {
        format: 'dossier',
        filename: `${stem}.dossier.md`,
        mimeType: 'text/markdown;charset=utf-8',
        content: buildClientResearchDossier({
          title: activeTitleRef.current,
          graph: graphRef.current,
          includeCandidates: opts.includeCandidates,
        }),
      };
    },
    [callServerTool, connected, darkTheme, layoutMode, pinnedPositions],
  );

  const selectedNode = useMemo(
    () => graph.nodes.find((n) => n.id === selectedNodeId) ?? null,
    [graph.nodes, selectedNodeId],
  );

  const selectedAnchors = useMemo(
    () => extractNodeSourceAnchors(selectedNode),
    [selectedNode],
  );

  const triageCounts = useMemo(() => {
    let blockers = 0;
    let pitfalls = 0;
    let solutions = 0;
    let knowledge = 0;
    for (const n of graph.nodes) {
      if (matchesTriageFilter(n, 'blockers')) blockers += 1;
      if (matchesTriageFilter(n, 'pitfalls')) pitfalls += 1;
      if (matchesTriageFilter(n, 'solutions')) solutions += 1;
      if (matchesTriageFilter(n, 'knowledge')) knowledge += 1;
    }
    return { all: graph.nodes.length, blockers, pitfalls, solutions, knowledge };
  }, [graph.nodes]);

  const devLogic = useMemo(
    () => analyzeBoardDevLogic(graph, selectedNodeId, activeTitle),
    [activeTitle, graph, selectedNodeId],
  );

  const compiledDevBrief = useMemo(
    () => composeCodingAgentBrief(devLogic, briefMode),
    [briefMode, devLogic],
  );

  const handleJumpNextBlocker = useCallback(() => {
    const nextId = pickNextBlockerId(devLogic.orderedBlockers, selectedNodeId);
    if (!nextId) {
      showToast('当前画板所有开发卡点均已定位或验证闭环');
      return;
    }
    const target = graph.nodes.find((n) => n.id === nextId);
    if (!target) return;
    const toUnfold = collectCollapsedAncestorsToUnfold(graph, target.id, collapsedNodeIds);
    if (toUnfold.length > 0) {
      setCollapsedNodeIds((prev) => {
        const next = new Set(prev);
        for (const id of toUnfold) next.delete(id);
        return next;
      });
    }
    setFoldedCardIds((prev) => {
      if (!prev.has(target.id) && toUnfold.every((id) => !prev.has(id))) return prev;
      const next = new Set(prev);
      next.delete(target.id);
      for (const id of toUnfold) next.delete(id);
      return next;
    });
    if (triageFilter !== 'all' && triageFilter !== 'blockers') {
      setTriageFilter('all');
    }
    setSelectedNodeId(target.id);
    if (viewMode === 'graph') {
      window.setTimeout(() => {
        setExternalFocusReq((prev) => ({ nodeId: target.id, nonce: (prev?.nonce ?? 0) + 1 }));
      }, 35);
    } else {
      window.requestAnimationFrame(() => {
        const rowEl = document.querySelector(`[data-testid="mcp-outline-card-${target.id}"]`);
        rowEl?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });
    }
    const idx = devLogic.orderedBlockers.findIndex((b) => b.id === target.id);
    showToast(`卡点 ${idx + 1}/${devLogic.orderedBlockers.length}：${target.label.slice(0, 22)}`);
  }, [collapsedNodeIds, devLogic.orderedBlockers, graph, selectedNodeId, showToast, triageFilter, viewMode]);

  const handleMarkNodeVerified = useCallback(
    (nodeId: string) => {
      const nextGraph: ThinkingGraphState = {
        nodes: graphRef.current.nodes.map((n) =>
          n.id === nodeId ? { ...n, dev_status: 'verified', stage: 'committed' } : n,
        ),
        edges: graphRef.current.edges,
      };
      setGraph(nextGraph);
      schedulePersistGraph(nextGraph);
      showToast('✓ 已标记该卡点为「已验证」闭环');
    },
    [schedulePersistGraph, showToast],
  );

  const syncStagedContextToHost = useCallback(
    async (
      nextStaged: StagedContextState,
      options?: { briefOverride?: string },
    ): Promise<boolean> => {
      const blocks = buildStagedModelContextBlocks({
        staged: nextStaged,
        graph,
        boardTitle: activeTitle,
        compiledDevBrief: options?.briefOverride ?? compiledDevBrief,
      });
      if (isStandaloneDemo && !appRef.current) {
        setStagedContext(nextStaged);
        if (blocks.length > 0) {
          try {
            await navigator.clipboard?.writeText(blocks.map((b) => b.text).join('\n\n'));
          } catch {
            // ignore clipboard permission in headless/demo context
          }
        }
        return true;
      }
      const app = appRef.current;
      if (!app || !canUpdateContext) return false;
      await app.updateModelContext({ content: blocks });
      setStagedContext(nextStaged);
      return true;
    },
    [activeTitle, canUpdateContext, compiledDevBrief, graph, isStandaloneDemo],
  );

  const handleCopyOrInjectDevBrief = useCallback(
    async (injectContext: boolean) => {
      if (!compiledDevBrief.trim()) return;
      if (injectContext && canUpdateContext) {
        try {
          const nextStaged = stageDevBriefContext(briefMode);
          const synced = await syncStagedContextToHost(nextStaged, {
            briefOverride: compiledDevBrief,
          });
          if (synced) {
            showToast(
              `已将「${DEV_BRIEF_MODE_META[briefMode].label}简报」放入对话输入框（不会自动发送）`,
            );
            return;
          }
        } catch (err) {
          showToast(err instanceof Error ? err.message : '注入上下文失败');
        }
      }
      try {
        await navigator.clipboard?.writeText(compiledDevBrief);
      } catch {
        // Headless/sandbox fallback
      }
      showToast(
        injectContext
          ? `已携带「${DEV_BRIEF_MODE_META[briefMode].label}简报」就绪（含因果链与踩坑护栏）`
          : `已复制「${DEV_BRIEF_MODE_META[briefMode].label}简报」到剪贴板`,
      );
    },
    [briefMode, canUpdateContext, compiledDevBrief, showToast, syncStagedContextToHost],
  );

  const trimmedSearchQuery = searchQuery.trim().toLowerCase();
  const isOutlineFiltering = Boolean(trimmedSearchQuery) || triageFilter !== 'all';

  const outlineRows = useMemo(() => {
    const ordered = buildOutlineTreeRows({
      nodes: graph.nodes,
      collapsedNodeIds,
      ignoreBranchCollapse: isOutlineFiltering,
    });
    if (!isOutlineFiltering) return ordered;
    return ordered.filter(({ node }) => {
      if (!matchesTriageFilter(node, triageFilter)) return false;
      if (!trimmedSearchQuery) return true;
      const hay = `${node.label} ${node.tag ?? ''} ${node.note ?? ''} ${node.latex ?? ''} ${node.ai_review ?? ''}`.toLowerCase();
      return hay.includes(trimmedSearchQuery);
    });
  }, [collapsedNodeIds, graph.nodes, isOutlineFiltering, triageFilter, trimmedSearchQuery]);

  const outlineFoldAllState = useMemo(
    () =>
      computeFoldAllOutlineState({
        nodes: graph.nodes,
        collapsedNodeIds,
        foldedCardIds,
      }),
    [collapsedNodeIds, foldedCardIds, graph.nodes],
  );

  const handleToggleOutlineCardFold = useCallback(
    (nodeId: string, hasChildren: boolean) => {
      const next = toggleOutlineCardFold({
        nodeId,
        hasChildren,
        collapsedNodeIds,
        foldedCardIds,
      });
      setCollapsedNodeIds(next.nextCollapsedNodeIds);
      setFoldedCardIds(next.nextFoldedCardIds);
    },
    [collapsedNodeIds, foldedCardIds],
  );

  const handleToggleFoldAllOutline = useCallback(() => {
    const next = applyFoldAllOutlineToggle({
      nodes: graph.nodes,
      collapsedNodeIds,
      foldedCardIds,
    });
    setCollapsedNodeIds(next.nextCollapsedNodeIds);
    setFoldedCardIds(next.nextFoldedCardIds);
  }, [collapsedNodeIds, foldedCardIds, graph.nodes]);

  const handleLocateNodeInGraph = useCallback(
    (node: ThinkingNode) => {
      const toUnfold = collectCollapsedAncestorsToUnfold(graph, node.id, collapsedNodeIds);
      if (toUnfold.length > 0) {
        setCollapsedNodeIds((prev) => {
          const next = new Set(prev);
          for (const id of toUnfold) next.delete(id);
          return next;
        });
      }
      setSelectedNodeId(node.id);
      setViewMode('graph');
      window.setTimeout(() => {
        setExternalFocusReq((prev) => ({ nodeId: node.id, nonce: (prev?.nonce ?? 0) + 1 }));
      }, 45);
    },
    [collapsedNodeIds, graph],
  );

  const handleOpenOrCopyAnchor = useCallback(
    async (anchor: SourceAnchor) => {
      const app = appRef.current;
      const resolution = resolveVerifiedAnchorUris(anchor, {
        workspaceRoot,
        resolvedAnchors,
        missingAnchors,
      });

      if (resolution.status === 'missing') {
        try {
          await navigator.clipboard.writeText(anchor.canonical);
        } catch {
          // ignore clipboard restriction
        }
        showToast(`当前工作区未找到 ${anchor.basename}，已复制锚点：${anchor.canonical}`);
        return;
      }

      if (app && resolution.status === 'resolved') {
        const tryOpenUri = async (uri: string): Promise<boolean> => {
          try {
            const res = await app.request(
              {
                method: 'com.google.antigravity/toggle-aux-pane',
                params: { tabType: 'fileView', uri },
              },
              AUX_PANE_RESPONSE_SCHEMA,
            );
            return !(isRecord(res) && res.isError === true);
          } catch {
            return false;
          }
        };

        if (await tryOpenUri(resolution.uriWithLine)) {
          showToast(`已打开源码：${anchor.shortDisplay}`);
          return;
        }
        if (
          resolution.plainFileUri !== resolution.uriWithLine &&
          (await tryOpenUri(resolution.plainFileUri))
        ) {
          try {
            await navigator.clipboard.writeText(anchor.canonical);
          } catch {
            // ignore clipboard restriction
          }
          showToast(
            anchor.line !== null
              ? `已打开 ${anchor.basename}（第 ${anchor.line} 行锚点已复制）`
              : `已打开源码：${anchor.basename}`,
          );
          return;
        }
      }

      try {
        await navigator.clipboard.writeText(anchor.canonical);
        showToast(`已复制源码锚点：${anchor.canonical}`);
      } catch {
        showToast(anchor.canonical);
      }
    },
    [missingAnchors, resolvedAnchors, showToast, workspaceRoot],
  );

  useEffect(() => {
    if (searchScopeMode !== 'workspace') {
      setWorkspaceHits([]);
      setWorkspaceSearching(false);
      return;
    }
    const cleanQ = searchQuery.trim();
    if (!cleanQ) {
      setWorkspaceHits([]);
      setWorkspaceSearching(false);
      return;
    }
    let cancelled = false;
    setWorkspaceSearching(true);
    const timer = window.setTimeout(() => {
      void callServerTool('pensieve_app_search_knowledge', {
        query: cleanQ,
        scope: 'all',
        limit: 18,
      })
        .then((res) => {
          if (!cancelled) {
            setWorkspaceHits(parseWorkspaceSearchHits(res));
          }
        })
        .catch((err: unknown) => {
          if (!cancelled) {
            showToast(err instanceof Error ? err.message : '跨库检索失败');
          }
        })
        .finally(() => {
          if (!cancelled) setWorkspaceSearching(false);
        });
    }, 170);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [callServerTool, searchQuery, searchScopeMode, showToast]);

  const handleOpenReferenceReader = useCallback(
    async (docId: string, parentNodeId: string | null) => {
      const cleanDoc = docId.trim();
      if (!cleanDoc) return;
      setTriageSheetOpen(false);
      setInspectorDraft(null);
      setLogicBriefOpen(false);
      setRefReaderOpen(true);
      setRefReaderParentNodeId(parentNodeId);
      setRefReaderQuery('');
      setRefReaderHeading(null);
      if (refReaderDetail?.doc_id === cleanDoc) return;
      setRefReaderLoading(true);
      try {
        const res = await callServerTool('pensieve_app_read_reference', { doc_id: cleanDoc });
        const parsed = parsePluginReferenceDetail(res);
        if (!parsed) {
          throw new Error('未能解析文献分块内容');
        }
        setRefReaderDetail(parsed);
      } catch (err) {
        showToast(err instanceof Error ? err.message : '读取参考文献详情失败');
        setRefReaderOpen(false);
      } finally {
        setRefReaderLoading(false);
      }
    },
    [callServerTool, refReaderDetail?.doc_id, showToast],
  );

  const renderGraphCardAnchorSlot = useCallback(
    (node: ThinkingNode) => {
      const anchors = extractNodeSourceAnchors(node);
      const docIds = node.ref_doc_ids ?? [];
      if (anchors.length === 0 && docIds.length === 0) return null;
      return (
        <div
          className="mcp-anchor-row mcp-graph-anchor-row nodrag nopan"
          onPointerDown={(e) => e.stopPropagation()}
        >
          {docIds.slice(0, 1).map((docId) => (
            <button
              key={docId}
              type="button"
              className="mcp-anchor-chip mcp-ref-chip mcp-graph-anchor-chip nodrag nopan"
              data-testid={`mcp-graph-ref-${node.id}`}
              title={`打开文献原文精读与一键摘录生卡（${docId}）`}
              onClick={(e) => {
                e.stopPropagation();
                setSelectedNodeId(node.id);
                void handleOpenReferenceReader(docId, node.id);
              }}
            >
              精读原文
            </button>
          ))}
          {anchors.slice(0, 3).map((anc) => (
            <button
              key={anc.canonical}
              type="button"
              className="mcp-anchor-chip mcp-graph-anchor-chip nodrag nopan"
              data-testid={`mcp-graph-anchor-${node.id}-${anc.shortDisplay}`}
              title={`点击打开源码文件或复制定位锚点：${anc.canonical}`}
              onClick={(e) => {
                e.stopPropagation();
                void handleOpenOrCopyAnchor(anc);
              }}
            >
              {anc.shortDisplay}
            </button>
          ))}
        </div>
      );
    },
    [handleOpenOrCopyAnchor, handleOpenReferenceReader],
  );

  const handleCiteWorkspaceHit = useCallback(
    (hit: PluginWorkspaceSearchHit) => {
      const existingIds = new Set(graphRef.current.nodes.map((n) => n.id));
      const parentId = selectedNode?.id ?? graphRef.current.nodes[0]?.id ?? null;
      const newCard = buildCandidateCardFromSearchHit(hit, existingIds, parentId);
      const nextGraph: ThinkingGraphState = {
        nodes: [...graphRef.current.nodes, newCard],
        edges: parentId
          ? [
              ...graphRef.current.edges,
              {
                id: `e_${parentId}_${newCard.id}`,
                from: parentId,
                to: newCard.id,
                relation: '跨库召回',
                edge_kind: 'tree',
              },
            ]
          : graphRef.current.edges,
      };
      setGraph(nextGraph);
      setSelectedNodeId(newCard.id);
      setSearchScopeMode('board');
      setSearchQuery('');
      setTriageFilter('all');
      schedulePersistGraph(nextGraph);
      showToast(`已引入待确认候选卡「${newCard.label.slice(0, 16)}」（虚线隔离，可一键采纳）`);
    },
    [schedulePersistGraph, selectedNode?.id, showToast],
  );

  const handleSpawnStudyCardFromChunk = useCallback(
    (chunkIndex: number, targetKind: ExcerptStudyKind) => {
      if (!refReaderDetail) return;
      const chunk = refReaderDetail.chunks.find((c) => c.chunk_index === chunkIndex);
      if (!chunk) return;
      const existingIds = new Set(graphRef.current.nodes.map((n) => n.id));
      const validParent =
        refReaderParentNodeId && existingIds.has(refReaderParentNodeId)
          ? refReaderParentNodeId
          : selectedNode?.id ?? graphRef.current.nodes[0]?.id ?? null;
      const studyCard = buildExcerptStudyCardFromChunk({
        detail: refReaderDetail,
        chunk,
        targetKind,
        parentNodeId: validParent,
        existingIds,
      });
      const nextGraph: ThinkingGraphState = {
        nodes: [...graphRef.current.nodes, studyCard],
        edges: validParent
          ? [
              ...graphRef.current.edges,
              {
                id: `e_${validParent}_${studyCard.id}`,
                from: validParent,
                to: studyCard.id,
                relation: '精读摘录',
                edge_kind: 'tree',
              },
            ]
          : graphRef.current.edges,
      };
      setGraph(nextGraph);
      setSelectedNodeId(studyCard.id);
      setTriageFilter('all');
      schedulePersistGraph(nextGraph);
      showToast(`已摘录生成${studyCard.tag ?? '学习'}子卡（锚定原文区间 [${chunk.char_start}, ${chunk.char_end})）`);
    },
    [refReaderDetail, refReaderParentNodeId, schedulePersistGraph, selectedNode?.id, showToast],
  );

  const visibleRefChunks = useMemo(() => {
    if (!refReaderDetail) return [];
    return filterReferenceChunks(refReaderDetail, refReaderQuery, refReaderHeading);
  }, [refReaderDetail, refReaderHeading, refReaderQuery]);

  const triagePreview = useMemo(() => {
    const parentId = triageAttachToSelected && selectedNode ? selectedNode.id : null;
    return parseDiagnosticPreview(triageRawText, parentId);
  }, [selectedNode, triageAttachToSelected, triageRawText]);

  const handleSubmitDiagnosticTriage = useCallback(async () => {
    const cleanText = triageRawText.trim();
    if (!cleanText || !triagePreview) {
      showToast('请先粘贴报错堆栈、编译器输出或 git diff');
      return;
    }
    const parentId = triageAttachToSelected && selectedNode ? selectedNode.id : null;
    setTriageSubmitting(true);
    try {
      if (isStandaloneDemo && !appRef.current) {
        const merged = mergeDiagnosticSubtreeLocal(
          graphRef.current,
          triagePreview,
          triageRecallPitfalls,
        );
        graphRef.current = merged.graph;
        setGraph(merged.graph);
        setSelectedNodeId(triagePreview.rootNodeId);
        setTriageFilter('all');
        setSearchQuery('');
        setTriageSheetOpen(false);
        setTriageRawText('');
        showToast(
          merged.recalledCount > 0
            ? `已零模型拆解 ${triagePreview.nodes.length} 张排障卡，并召回 ${merged.recalledCount} 条历史踩坑候选`
            : `已零模型拆解 ${triagePreview.nodes.length} 张排障卡（${triagePreview.anchors.length} 处源码锚点）`,
        );
        return;
      }

      const res = await callServerTool('pensieve_app_triage_diagnostic', {
        raw_text: cleanText,
        ...(activeBoardIdRef.current ? { board_id: activeBoardIdRef.current } : {}),
        ...(parentId ? { parent_node_id: parentId } : {}),
        recall_pitfalls: triageRecallPitfalls,
      });
      const snap = extractSnapshot(res);
      if (snap) {
        applyResolvedSnapshot(snap);
      }
      const rootId =
        typeof res.root_node_id === 'string' && res.root_node_id
          ? res.root_node_id
          : triagePreview.rootNodeId;
      const recalledList = Array.isArray(res.recalled_pitfalls) ? res.recalled_pitfalls : [];
      const appliedCount =
        typeof res.applied_ops === 'number' ? res.applied_ops : triagePreview.nodes.length;
      setSelectedNodeId(rootId);
      setTriageFilter('all');
      setSearchQuery('');
      setTriageSheetOpen(false);
      setTriageRawText('');
      showToast(
        recalledList.length > 0
          ? `已拆解 ${appliedCount} 项排障节点，自动召回 ${recalledList.length} 条历史踩坑候选`
          : `已零模型拆解 ${appliedCount} 项排障节点`,
      );
    } catch (err) {
      showToast(err instanceof Error ? err.message : '拆解排障日志失败');
    } finally {
      setTriageSubmitting(false);
    }
  }, [
    applyResolvedSnapshot,
    callServerTool,
    isStandaloneDemo,
    selectedNode,
    showToast,
    triageAttachToSelected,
    triagePreview,
    triageRawText,
    triageRecallPitfalls,
  ]);

  const handleToggleStageNode = useCallback(
    async (node: ThinkingNode) => {
      const { next, action } = toggleStagedNode(stagedContext, node.id);
      try {
        const ok = await syncStagedContextToHost(next);
        if (!ok) return;
        if (action === 'added') {
          showToast(
            next.nodeIds.length > 1
              ? `已追加进对话输入框（共 ${next.nodeIds.length} 张卡片胶囊，可继续输入补充说明）`
              : `已放入对话输入框：「${truncateGraphemes(node.label, 16)}」（可继续补充文字或多选卡片）`,
          );
        } else {
          showToast(`已从对话输入框移出「${truncateGraphemes(node.label, 16)}」`);
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : '更新输入框附件失败');
      }
    },
    [showToast, stagedContext, syncStagedContextToHost],
  );

  const handleAttachToConversation = useCallback(async () => {
    if (selectedNode) {
      await handleToggleStageNode(selectedNode);
      return;
    }
    const committedNodes = graph.nodes.filter((n) => n.stage !== 'candidate');
    if (committedNodes.length === 0) {
      showToast('画板暂无可放入输入框的已确认卡片');
      return;
    }
    const { next, action } = toggleStagedWholeBoard(stagedContext);
    try {
      const ok = await syncStagedContextToHost(next);
      if (!ok) return;
      showToast(
        action === 'added'
          ? `已将全图 ${committedNodes.length} 张卡片放入对话输入框（不会自动发送）`
          : '已从对话输入框移出全图附件',
      );
    } catch (err) {
      showToast(err instanceof Error ? err.message : '更新输入框附件失败');
    }
  }, [graph.nodes, handleToggleStageNode, selectedNode, showToast, stagedContext, syncStagedContextToHost]);

  const handleRemoveStagedNodeById = useCallback(
    async (nodeId: string) => {
      const next = removeStagedNode(stagedContext, nodeId);
      try {
        await syncStagedContextToHost(next);
      } catch (err) {
        showToast(err instanceof Error ? err.message : '移出附件失败');
      }
    },
    [showToast, stagedContext, syncStagedContextToHost],
  );

  const handleClearStagedContext = useCallback(async () => {
    try {
      await syncStagedContextToHost(EMPTY_STAGED_CONTEXT);
      showToast('已清空对话输入框中的 Pensieve 附件');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '清空附件失败');
    }
  }, [showToast, syncStagedContextToHost]);

  const handleResyncStagedContext = useCallback(async () => {
    if (!hasActiveStagedContext(stagedContext)) return;
    try {
      await syncStagedContextToHost(stagedContext);
      showToast('已重新同步附件胶囊至对话输入框');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '重新同步附件失败');
    }
  }, [showToast, stagedContext, syncStagedContextToHost]);

  const composeTargetNodes = useMemo(
    () => resolveComposeTargetNodes(selectedNode, stagedContext, graph),
    [graph, selectedNode, stagedContext],
  );

  const handleSubmitComposeToAgent = useCallback(async () => {
    if (composeTargetNodes.length === 0 || composeSending) return;
    const messageText = buildComposeAgentMessageText({
      targetNodes: composeTargetNodes,
      boardTitle: activeTitle,
      graph,
      userNote: composeNote,
    });
    if (isStandaloneDemo && !appRef.current) {
      setComposeOpen(false);
      setComposeNote('');
      setStagedContext(EMPTY_STAGED_CONTEXT);
      showToast(
        composeTargetNodes.length > 1
          ? `已携带 ${composeTargetNodes.length} 张卡片因果链与附言发给 Agent`
          : `已将「${truncateGraphemes(composeTargetNodes[0]!.label, 14)}」与附言发给 Agent`,
      );
      return;
    }
    const app = appRef.current;
    if (!app || !canSendMessage) return;
    setComposeSending(true);
    try {
      if (hasActiveStagedContext(stagedContext) && canUpdateContext) {
        await app.updateModelContext({ content: [] }).catch(() => {});
        setStagedContext(EMPTY_STAGED_CONTEXT);
      }
      const res = await app.sendMessage({
        role: 'user',
        content: [{ type: 'text', text: messageText }],
      });
      if (res.isError) {
        showToast('宿主拒绝了消息发送请求');
        return;
      }
      setComposeOpen(false);
      setComposeNote('');
      showToast('已携带上游因果链与你的补充说明发送给 Agent');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '发送失败');
    } finally {
      setComposeSending(false);
    }
  }, [
    activeTitle,
    canSendMessage,
    canUpdateContext,
    composeNote,
    composeSending,
    composeTargetNodes,
    graph,
    isStandaloneDemo,
    showToast,
    stagedContext,
  ]);

  const handleDistillToInbox = useCallback(async () => {
    const targetNodes = selectedNode
      ? [selectedNode]
      : graph.nodes.filter(
          (n) =>
            n.stage !== 'candidate' &&
            (n.dev_status === 'pitfall' ||
              n.dev_status === 'verified' ||
              n.dev_status === 'located' ||
              n.kind === 'conclusion' ||
              n.kind === 'formula' ||
              Boolean(n.latex)),
        );
    const effectiveNodes =
      targetNodes.length > 0
        ? targetNodes
        : graph.nodes.filter((n) => n.stage !== 'candidate');
    if (effectiveNodes.length === 0) {
      showToast('暂无可沉淀的已确认卡片');
      return;
    }
    const distilled = buildDistilledInboxMarkdown(effectiveNodes, activeTitle, graph);
    const firstAnchor = extractNodeSourceAnchors(effectiveNodes[0] ?? null)[0];
    setDistilling(true);
    try {
      await callServerTool('pensieve_app_save_to_inbox', {
        title: distilled.title,
        content: distilled.content,
        kb_mode: 'sidecar',
        ...(firstAnchor ? { source_path: firstAnchor.path } : {}),
      });
      showToast('已按 sidecar 旁路模式沉淀至资料收件箱（零日记污染）');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '沉淀至收件箱失败');
    } finally {
      setDistilling(false);
    }
  }, [activeTitle, callServerTool, graph, selectedNode, showToast]);

  const activeBoardMeta = useMemo(
    () => boards.find((b) => b.board_id === activeBoardId) ?? null,
    [activeBoardId, boards],
  );
  const activeBoardDisplayTitle = activeBoardMeta?.title ?? activeTitle;
  const activeBoardDisplayCount = activeBoardMeta?.node_count ?? graph.nodes.length;
  const stagedNodeSet = useMemo(() => new Set(stagedContext.nodeIds), [stagedContext.nodeIds]);
  const stagedNodesList = useMemo(() => {
    if (stagedContext.nodeIds.length === 0) return [];
    const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
    return stagedContext.nodeIds
      .map((id) => byId.get(id))
      .filter((n): n is ThinkingNode => Boolean(n));
  }, [graph.nodes, stagedContext.nodeIds]);
  const attachBtnMeta = useMemo(
    () => resolveAttachButtonPresentation(selectedNode, stagedContext),
    [selectedNode, stagedContext],
  );
  const stagedTotalCount = countStagedContextItems(stagedContext);
  const showExpandedSearchAndFilters =
    viewMode === 'outline' ||
    graphFilterExpanded ||
    Boolean(searchQuery.trim()) ||
    triageFilter !== 'all';

  const sheetMotionProps = reducedMotion
    ? {
        initial: { opacity: 1 },
        animate: { opacity: 1 },
        exit: { opacity: 0 },
        transition: { duration: 0 },
      }
    : {
        initial: { opacity: 0, y: 12, scale: 0.985 },
        animate: { opacity: 1, y: 0, scale: 1 },
        exit: { opacity: 0, y: 10, scale: 0.985 },
        transition: { duration: 0.18, ease: EASE_OUT_EXPO },
      };

  const renderWorkbenchActionButtons = () => (
    <>
      <button
        type="button"
        className={`mcp-btn mcp-btn--triage${triageSheetOpen ? ' is-primary' : ''}`}
        data-testid="mcp-open-triage-btn"
        disabled={!connected || busy}
        title="零模型毫秒级拆解报错堆栈、编译器输出或 git diff，并自动召回历史踩坑记录"
        onClick={() => {
          setInspectorDraft(null);
          setRefReaderOpen(false);
          setLogicBriefOpen(false);
          setTriageSheetOpen((prev) => !prev);
        }}
      >
        <McpIcon name="bolt" />
        <span>拆堆栈/Diff</span>
      </button>
      <button
        type="button"
        className={`mcp-btn${logicBriefOpen ? ' is-primary' : ''}`}
        data-testid="mcp-open-logic-brief-btn"
        disabled={graph.nodes.length === 0}
        title="梳理当前开发因果脉络、关联踩坑护栏并一键生成防坑攻关简报"
        onClick={() => {
          setInspectorDraft(null);
          setRefReaderOpen(false);
          setTriageSheetOpen(false);
          setLogicBriefOpen((prev) => !prev);
        }}
      >
        <McpIcon name="compass" />
        <span>脉络·简报</span>
      </button>
      <button
        type="button"
        className="mcp-btn"
        data-testid="mcp-quick-add-btn"
        title={selectedNode ? `在「${selectedNode.label.slice(0, 12)}」下新增子卡` : '新增顶层议题卡片'}
        onClick={() => handleQuickAddSubCard(selectedNode)}
      >
        <McpIcon name="plus" />
        <span>记卡</span>
      </button>
    </>
  );

  const renderDevProgressStrip = (inlineMode: boolean) =>
    graph.nodes.length > 0 ? (
      <div
        className={`mcp-dev-progress-strip${inlineMode ? ' mcp-dev-progress-strip--inline' : ''}`}
        data-testid="mcp-dev-progress-strip"
      >
        <div className="mcp-dev-progress-info">
          <span className="mcp-dev-progress-pct">
            攻关 {devLogic.progress.completionPercent}%
          </span>
          <span className="mcp-dev-progress-track" aria-hidden="true">
            <span
              className="mcp-dev-progress-fill"
              style={{ width: `${devLogic.progress.completionPercent}%` }}
            />
          </span>
          <span className="mcp-dev-progress-meta">
            已验 {devLogic.progress.resolvedCount} · 待解 {devLogic.progress.blockerCount} · 护栏 {devLogic.progress.pitfallCount}
          </span>
        </div>
        <div className="mcp-dev-progress-actions">
          {!inlineMode && viewMode === 'outline' ? (
            <button
              type="button"
              className="mcp-outline-fold-all-btn"
              data-testid="mcp-outline-fold-all-btn"
              title={
                outlineFoldAllState.allCompact
                  ? '展开全部卡片正文与子分支'
                  : '将全部卡片缩起为单行摘要并收起子分支，一屏纵览主干'
              }
              onClick={handleToggleFoldAllOutline}
            >
              <McpIcon
                name="chevron"
                className={`mcp-fold-chevron${outlineFoldAllState.allCompact ? ' is-folded' : ''}`}
              />
              <span>{outlineFoldAllState.allCompact ? '全部展开' : '全部收起'}</span>
            </button>
          ) : null}
          {devLogic.progress.blockerCount > 0 ? (
            <button
              type="button"
              className="mcp-next-blocker-btn"
              data-testid="mcp-next-blocker-btn"
              title="按执行深度顺序循环跳至下一个未闭环开发卡点"
              onClick={handleJumpNextBlocker}
            >
              下一卡点 ({devLogic.progress.blockerCount})
            </button>
          ) : (
            <span className="mcp-all-clear-pill">✓ 卡点已闭环</span>
          )}
        </div>
      </div>
    ) : null;

  return (
    <div className="mcp-shell" data-theme={darkTheme ? 'dark' : 'light'}>
      <header className="mcp-topbar">
        <div className="mcp-topbar-left">
          <span className="mcp-brand-wrap" title="Pensieve 实时思考画板">
            <BrandMark size={22} />
          </span>

          <div className="mcp-board-picker" ref={boardPickerRef}>
            <button
              type="button"
              className="mcp-board-trigger"
              data-testid="mcp-board-picker-btn"
              aria-label="切换思考画板"
              aria-haspopup="listbox"
              aria-expanded={boardPickerOpen}
              disabled={!connected}
              title={activeBoardDisplayTitle}
              onClick={() => {
                setBoardPickerOpen((prev) => {
                  const nextOpen = !prev;
                  if (nextOpen) {
                    void refreshBoardList({ silent: true, autoLoadIfEmpty: false });
                  }
                  return nextOpen;
                });
              }}
            >
              <span className="mcp-board-trigger-title">{activeBoardDisplayTitle}</span>
              <span className="mcp-board-trigger-count">{activeBoardDisplayCount}</span>
              <McpIcon name="chevron" />
            </button>

            <AnimatePresence>
              {boardPickerOpen ? (
                <motion.div
                  className="mcp-board-popover"
                  role="listbox"
                  aria-label="思考画板列表"
                  initial={reducedMotion ? { opacity: 1 } : { opacity: 0, y: -6, scale: 0.98 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4, scale: 0.98 }}
                  transition={reducedMotion ? { duration: 0 } : { duration: 0.15, ease: EASE_OUT_EXPO }}
                >
                  <div className="mcp-board-popover-list">
                    {boards.length === 0 ? (
                      <button
                        type="button"
                        role="option"
                        aria-selected="true"
                        className="mcp-board-option is-active"
                        onClick={() => setBoardPickerOpen(false)}
                      >
                        <span className="mcp-board-option-title">{activeTitle}</span>
                        <span className="mcp-board-option-meta">
                          <span>{graph.nodes.length}</span>
                          <McpIcon name="check" />
                        </span>
                      </button>
                    ) : (
                      boards.map((b) => {
                        const isCurrent = b.board_id === activeBoardId;
                        return (
                          <button
                            key={b.board_id}
                            type="button"
                            role="option"
                            aria-selected={isCurrent}
                            className={`mcp-board-option${isCurrent ? ' is-active' : ''}`}
                            onClick={() => {
                              setBoardPickerOpen(false);
                              void handleSelectBoard(b.board_id);
                            }}
                          >
                            <span className="mcp-board-option-title">{b.title}</span>
                            <span className="mcp-board-option-meta">
                              <span>{b.node_count}</span>
                              {isCurrent ? <McpIcon name="check" /> : null}
                            </span>
                          </button>
                        );
                      })
                    )}
                  </div>
                  <div className="mcp-board-popover-footer">
                    <button
                      type="button"
                      className="mcp-board-create-row"
                      onClick={() => {
                        setBoardPickerOpen(false);
                        void handleCreateBoard();
                      }}
                    >
                      <McpIcon name="plus" />
                      <span>新建独立思考画板</span>
                    </button>
                  </div>
                </motion.div>
              ) : null}
            </AnimatePresence>
          </div>

          <button
            type="button"
            className="mcp-btn mcp-btn--icon-only"
            disabled={!connected || busy}
            aria-label="新建独立思考画板"
            title="新建独立思考画板"
            onClick={() => void handleCreateBoard()}
          >
            <McpIcon name="plus" />
          </button>
        </div>

        <div className="mcp-topbar-right">
          <div
            ref={viewCapsule.trackRef}
            className="mcp-view-seg"
            role="tablist"
            aria-label="插件视图切换"
            data-slider-ready={viewCapsule.ready ? 'true' : 'false'}
          >
            <SlidingCapsuleThumb
              geometry={viewCapsule.geometry}
              animate={viewCapsule.animate}
              reducedMotion={reducedMotion}
              className="mcp-capsule-thumb"
            />
            <button
              ref={(el) => viewCapsule.setItemRef('outline', el)}
              type="button"
              role="tab"
              aria-selected={viewMode === 'outline'}
              data-testid="mcp-view-outline-btn"
              className={`mcp-view-seg-btn${viewMode === 'outline' ? ' is-active' : ''}`}
              title="100% 宽度排障与学习大纲视图（适合窄侧栏精读与改状态）"
              onClick={() => setViewMode('outline')}
            >
              <McpIcon name="outline" />
              <span>大纲</span>
            </button>
            <button
              ref={(el) => viewCapsule.setItemRef('graph', el)}
              type="button"
              role="tab"
              aria-selected={viewMode === 'graph'}
              data-testid="mcp-view-graph-btn"
              className={`mcp-view-seg-btn${viewMode === 'graph' ? ' is-active' : ''}`}
              title="2D 拓扑思考图谱视图（适合审视全局分支与跨线引用）"
              onClick={() => setViewMode('graph')}
            >
              <McpIcon name="graph" />
              <span>图谱</span>
            </button>
          </div>
          <BoardIoMenu
            hasNodes={graph.nodes.length > 0}
            hasCommittedNodes={graph.nodes.some(
              (n) => n.stage !== 'candidate' && n.kind !== 'ghost_question',
            )}
            busy={busy}
            hideEmojiIcons
            onImportFile={connected ? handleImportFile : undefined}
            onExportFormat={connected ? handleExportFormat : undefined}
            onPreviewFormat={handlePreviewExportFormat}
          />
          {streamingCardCount !== null ? (
            <span
              className="mcp-mode-pill is-streaming"
              data-testid="mcp-streaming-pill"
              title="Agent 正在左侧输出并同步流式生成语义卡片"
            >
              <span className="mcp-dot is-pulsing" />
              实时生卡 {streamingCardCount}
            </span>
          ) : parallelSyncDelta !== null ? (
            <span
              className="mcp-mode-pill is-streaming"
              data-testid="mcp-parallel-sync-pill"
              title="后台伴随 Worker 已增量同步新卡片到当前会话画板"
            >
              <span className="mcp-dot is-pulsing" />
              伴随 +{parallelSyncDelta}
            </span>
          ) : null}
          <button
            type="button"
            className={`mcp-mode-pill mcp-mode-pill--interactive${parallelMode !== 'off' ? ' is-desktop' : ''}`}
            data-testid="mcp-parallel-mode-btn"
            title={
              parallelMode === 'smart'
                ? '伴随长卡：智能模式（复杂任务自动并行生长，点击切换全开/关闭）'
                : parallelMode === 'always'
                  ? '伴随长卡：全开模式（每段新对话自动并行生长，点击切换关闭）'
                  : '伴随长卡：已关闭（点击重新开启智能模式）'
            }
            onClick={() => void handleCycleParallelMode()}
          >
            <span className="mcp-dot" />
            {parallelMode === 'smart' ? '伴随' : parallelMode === 'always' ? '全伴随' : '伴随关'}
          </button>
          <span
            className={`mcp-mode-pill${runtimeMode === 'desktop' ? ' is-desktop' : ''}`}
            title={
              runtimeMode === 'desktop'
                ? '已连接本地 Pensieve 桌面主库'
                : '离线插件独立副库，桌面端可随时一键同步合入'
            }
          >
            <span className="mcp-dot" />
            {runtimeMode === 'desktop' ? '桌面库' : '独立库'}
          </span>
          <button
            type="button"
            className="mcp-btn mcp-btn--icon-only"
            data-testid="mcp-theme-toggle-btn"
            aria-label={darkTheme ? '当前深色主题，点击切换为浅色' : '当前浅色主题，点击切换为深色'}
            title={darkTheme ? '切换为浅色亚麻主题' : '切换为深色暖石墨主题'}
            onClick={() => setDarkTheme((prev) => !prev)}
          >
            <McpIcon name={darkTheme ? 'sun' : 'moon'} />
          </button>
        </div>
      </header>

      <div
        className={`mcp-triage-bar${!showExpandedSearchAndFilters ? ' mcp-triage-bar--compact' : ''}`}
        role="region"
        aria-label="开发卡点与学习分诊筛选栏"
      >
        {showExpandedSearchAndFilters ? (
          <>
            <div className="mcp-search-row">
              <div className="mcp-search-box">
                <McpIcon name="search" className="mcp-search-box-icon" />
                <input
                  type="search"
                  className="mcp-search-input"
                  data-testid="mcp-search-input"
                  placeholder={
                    searchScopeMode === 'workspace'
                      ? '跨全库搜历史踩坑、公式、画板与收件箱文献…'
                      : '搜本板卡点、文件名:行号、公式或结论…'
                  }
                  aria-label="检索思考卡片或全库知识"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                />
              </div>
              <button
                type="button"
                className={`mcp-btn${searchScopeMode === 'workspace' ? ' is-primary' : ''}`}
                data-testid="mcp-search-scope-toggle"
                title={
                  searchScopeMode === 'workspace'
                    ? '当前为跨全库检索（覆盖全部历史画板与资料收件箱），点击切回本板筛选'
                    : '切换到跨全库检索：秒级召回历史踩坑卡、公式与收件箱文献'
                }
                onClick={() =>
                  setSearchScopeMode((prev) => (prev === 'board' ? 'workspace' : 'board'))
                }
              >
                {searchScopeMode === 'workspace' ? '全库' : '本板'}
              </button>
              {renderWorkbenchActionButtons()}
              {viewMode === 'graph' ? (
                <button
                  type="button"
                  className="mcp-btn mcp-btn--icon-only"
                  data-testid="mcp-toggle-graph-filter-btn"
                  aria-expanded="true"
                  title="收起检索与分诊行，释放图谱视野"
                  onClick={() => {
                    setSearchQuery('');
                    setTriageFilter('all');
                    setSearchScopeMode('board');
                    setGraphFilterExpanded(false);
                  }}
                >
                  <McpIcon name="chevron" />
                </button>
              ) : null}
            </div>
            <div className="mcp-filter-chips" role="tablist" aria-label="排障与学习快捷分诊">
              {(
                [
                  { id: 'all', label: `全部 ${triageCounts.all}` },
                  { id: 'blockers', label: `卡点 ${triageCounts.blockers}` },
                  { id: 'pitfalls', label: `踩坑 ${triageCounts.pitfalls}` },
                  { id: 'solutions', label: `根因&行动 ${triageCounts.solutions}` },
                  { id: 'knowledge', label: `知识&公式 ${triageCounts.knowledge}` },
                ] as const
              ).map((chip) => (
                <button
                  key={chip.id}
                  type="button"
                  role="tab"
                  aria-selected={triageFilter === chip.id}
                  data-testid={`mcp-filter-${chip.id}`}
                  className={`mcp-chip${triageFilter === chip.id ? ' is-active' : ''}`}
                  onClick={() =>
                    setTriageFilter((prev) => (prev === chip.id && chip.id !== 'all' ? 'all' : chip.id))
                  }
                >
                  {chip.label}
                </button>
              ))}
            </div>
            {renderDevProgressStrip(false)}
          </>
        ) : (
          <div className="mcp-compact-workbench-row">
            {renderDevProgressStrip(true)}
            <div className="mcp-compact-actions">
              {renderWorkbenchActionButtons()}
              <button
                type="button"
                className="mcp-btn"
                data-testid="mcp-toggle-graph-filter-btn"
                aria-expanded="false"
                title="展开跨全库检索与分诊筛选胶囊"
                onClick={() => setGraphFilterExpanded(true)}
              >
                <McpIcon name="filter" />
                <span>筛选/跨库</span>
              </button>
            </div>
          </div>
        )}
      </div>

      <main className="mcp-canvas-host">
        {searchScopeMode === 'workspace' && searchQuery.trim() ? (
          <div className="mcp-outline-scroll" data-testid="mcp-global-search-results">
            <div className="mcp-global-search-head">
              <span>
                跨全库检索「<strong>{searchQuery.trim()}</strong>」
                {workspaceSearching ? ' · 检索中…' : ` · 命中 ${workspaceHits.length} 条`}
              </span>
              <button
                type="button"
                className="mcp-chip"
                onClick={() => setSearchScopeMode('board')}
              >
                返回当前画板
              </button>
            </div>
            {!workspaceSearching && workspaceHits.length === 0 ? (
              <div className="mcp-outline-empty">
                <p>全工作区未找到匹配的语义卡片、历史画板或资料库文献。</p>
              </div>
            ) : (
              <ul className="mcp-outline-list" aria-label="跨全库知识与踩坑检索结果">
                {workspaceHits.map((hit, idx) => {
                  const hitDs = hit.dev_status ? DEV_STATUS_META[hit.dev_status] : null;
                  const primaryDocId = hit.doc_id ?? hit.ref_doc_ids?.[0] ?? null;
                  return (
                    <li
                      key={`${hit.kind}:${hit.id}`}
                      className="mcp-outline-card"
                      data-kind={hit.card_kind ?? (hit.kind === 'inbox' ? 'source' : 'fact')}
                      data-testid={`mcp-global-hit-${idx}`}
                    >
                      <div className="mcp-outline-card-head">
                        <div className="mcp-outline-badges">
                          <span className="mcp-outline-swatch" aria-hidden="true" />
                          <span className="mcp-kind-badge">
                            {cleanCardTag(hit.badge) || stripEmojiText(hit.badge) || hit.badge}
                          </span>
                          {hitDs ? (
                            <span className={`mcp-status-pill mcp-status-pill--${hit.dev_status}`}>
                              {hitDs.label}
                            </span>
                          ) : null}
                        </div>
                        <div className="mcp-outline-tools">
                          {primaryDocId ? (
                            <button
                              type="button"
                              className="mcp-chip"
                              data-testid={`mcp-read-hit-doc-${primaryDocId}`}
                              onClick={() =>
                                void handleOpenReferenceReader(
                                  primaryDocId,
                                  selectedNode?.id ?? graph.nodes[0]?.id ?? null,
                                )
                              }
                            >
                              精读
                            </button>
                          ) : null}
                          {hit.board_id && hit.board_id !== activeBoardId ? (
                            <button
                              type="button"
                              className="mcp-chip"
                              onClick={() => {
                                setSearchScopeMode('board');
                                setSearchQuery('');
                                void handleSelectBoard(hit.board_id!);
                              }}
                            >
                              ↗ 切画板
                            </button>
                          ) : null}
                          {hit.kind === 'card' || hit.kind === 'inbox' ? (
                            <button
                              type="button"
                              className="mcp-chip is-active"
                              data-testid={`mcp-cite-hit-${idx}`}
                              onClick={() => handleCiteWorkspaceHit(hit)}
                            >
                              + 引为候选
                            </button>
                          ) : null}
                        </div>
                      </div>
                      <div className="mcp-outline-body">
                        <div className="mcp-outline-label">
                          {stripEmojiText(hit.title) || hit.title}
                        </div>
                        {hit.snippet ? (
                          <p className="mcp-outline-note">{stripEmojiText(hit.snippet)}</p>
                        ) : null}
                      </div>
                      {hit.latex ? (
                        <div className="mcp-outline-tray">
                          <div className="mcp-outline-formula">
                            <FormulaRenderer latex={hit.latex} displayMode />
                          </div>
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        ) : viewMode === 'outline' ? (
          <div className="mcp-outline-scroll" data-testid="mcp-outline-view">
            {outlineRows.length === 0 ? (
              <div className="mcp-outline-empty">
                <p>
                  {graph.nodes.length === 0
                    ? '当前画板尚无卡片。可让 Agent 调用 pensieve_push_cards 推送排障因果树，或点击右上「+ 记卡」。'
                    : '当前筛选条件下没有匹配的语义卡片。'}
                </p>
                {triageFilter !== 'all' || searchQuery ? (
                  <button
                    type="button"
                    className="mcp-btn"
                    onClick={() => {
                      setTriageFilter('all');
                      setSearchQuery('');
                    }}
                  >
                    重置筛选条件
                  </button>
                ) : null}
              </div>
            ) : (
              <ul className="mcp-outline-list" role="tree" aria-label="思考画板层级分诊大纲">
                {outlineRows.map(({ node, depth, childCount, descendantCount }) => {
                  const meta = getCardDisplayMeta(node);
                  const anchors = extractNodeSourceAnchors(node);
                  const isSelected = selectedNodeId === node.id;
                  const isStaged = stagedNodeSet.has(node.id);
                  const isBranchCollapsed = !isOutlineFiltering && childCount > 0 && collapsedNodeIds.has(node.id);
                  const searchMatchedDetailOnly =
                    Boolean(trimmedSearchQuery) &&
                    !node.label.toLowerCase().includes(trimmedSearchQuery) &&
                    `${node.note ?? ''} ${node.latex ?? ''} ${node.ai_review ?? ''}`
                      .toLowerCase()
                      .includes(trimmedSearchQuery);
                  const isCardFolded = !searchMatchedDetailOnly && (foldedCardIds.has(node.id) || isBranchCollapsed);
                  const hiddenSubtreeCount = isBranchCollapsed ? descendantCount : 0;
                  const foldTargetsBranch = !isOutlineFiltering && childCount > 0;
                  const isCandidate = node.stage === 'candidate';
                  const dsMeta = node.dev_status ? DEV_STATUS_META[node.dev_status] : null;
                  const hasOutlineTray =
                    Boolean(node.latex && node.latex.trim()) ||
                    anchors.length > 0 ||
                    Boolean(node.ref_doc_ids && node.ref_doc_ids.length > 0) ||
                    isCandidate;
                  return (
                    <li
                      key={node.id}
                      role="treeitem"
                      aria-expanded={foldTargetsBranch ? !isBranchCollapsed : undefined}
                      aria-selected={isSelected}
                      data-kind={node.kind}
                      data-root={depth === 0 ? 'true' : undefined}
                      data-indented={depth > 0 ? 'true' : undefined}
                      data-folded={isCardFolded ? 'true' : undefined}
                      className={`mcp-outline-card${isSelected ? ' is-selected' : ''}${isStaged ? ' is-staged' : ''}${isCandidate ? ' is-candidate' : ''}${isCardFolded ? ' is-card-folded' : ''}`}
                      data-testid={`mcp-outline-card-${node.id}`}
                      style={{ marginLeft: `${Math.min(depth, 4) * 15}px` }}
                      onClick={() => setSelectedNodeId(node.id)}
                      onDoubleClick={() => handleOpenInspector(node)}
                    >
                      <div className="mcp-outline-card-head">
                        <div className="mcp-outline-badges">
                          <button
                            type="button"
                            className={`mcp-fold-btn${isCardFolded ? ' is-folded' : ''}`}
                            data-testid={`mcp-fold-card-${node.id}`}
                            aria-expanded={!isCardFolded}
                            aria-label={
                              isCardFolded
                                ? foldTargetsBranch
                                  ? `展开卡片及 ${descendantCount} 张子卡`
                                  : '展开卡片详情'
                                : foldTargetsBranch
                                  ? `缩起卡片并折叠 ${descendantCount} 张子卡`
                                  : '缩起卡片为单行摘要'
                            }
                            title={
                              isCardFolded
                                ? foldTargetsBranch
                                  ? `展开此卡及 ${descendantCount} 张子卡`
                                  : '展开此卡完整内容'
                                : foldTargetsBranch
                                  ? `缩起此卡并折叠 ${descendantCount} 张子卡`
                                  : '缩起此卡为单行摘要'
                            }
                            onDoubleClick={(e) => e.stopPropagation()}
                            onClick={(e) => {
                              e.stopPropagation();
                              handleToggleOutlineCardFold(node.id, foldTargetsBranch);
                            }}
                          >
                            <McpIcon name="chevron" className="mcp-fold-chevron" />
                            {hiddenSubtreeCount > 0 ? (
                              <span className="mcp-fold-count">+{hiddenSubtreeCount}</span>
                            ) : null}
                          </button>
                          <span className="mcp-outline-swatch" aria-hidden="true" />
                          <span className={`mcp-kind-badge mcp-kind-badge--${node.kind}`}>
                            {meta.badge}
                          </span>
                          <button
                            type="button"
                            data-testid={`mcp-status-cycle-${node.id}`}
                            className={`mcp-status-pill${node.dev_status ? ` mcp-status-pill--${node.dev_status}` : ' is-unset'}`}
                            title="点击流转排障状态：待排查 → 排查中 → 已定位 → 已验证 → 踩坑点"
                            onClick={(e) => {
                              e.stopPropagation();
                              handleCycleNodeDevStatus(node);
                            }}
                          >
                            {dsMeta ? dsMeta.label : '+ 状态'}
                          </button>
                          {isCandidate ? <span className="mcp-cand-tag">待确认候选</span> : null}
                        </div>

                        <div className="mcp-outline-tools">
                          {canUpdateContext ? (
                            <button
                              type="button"
                              className={`mcp-mini-tool${isStaged ? ' is-active' : ''}`}
                              data-testid={`mcp-stage-btn-${node.id}`}
                              aria-label={isStaged ? '从对话输入框移出此卡' : '放入对话输入框'}
                              aria-pressed={isStaged}
                              title={
                                isStaged
                                  ? '已在对话输入框附件栏中，点击移出'
                                  : '将此卡及上游因果链作为附件胶囊放入对话输入框（支持跨分支多选累计）'
                              }
                              onClick={(e) => {
                                e.stopPropagation();
                                void handleToggleStageNode(node);
                              }}
                            >
                              <McpIcon name={isStaged ? 'check' : 'paperclip'} />
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className="mcp-mini-tool"
                            data-testid={`mcp-edit-btn-${node.id}`}
                            aria-label="编辑卡片"
                            title="编辑卡片标题、状态、源码锚点与公式"
                            onClick={(e) => {
                              e.stopPropagation();
                              handleOpenInspector(node);
                            }}
                          >
                            <McpIcon name="edit" />
                          </button>
                          <button
                            type="button"
                            className="mcp-mini-tool"
                            data-testid={`mcp-locate-graph-${node.id}`}
                            aria-label="在图谱中定位卡片"
                            title="切换到 2D 图谱并聚焦此卡片"
                            onClick={(e) => {
                              e.stopPropagation();
                              handleLocateNodeInGraph(node);
                            }}
                          >
                            <McpIcon name="target" />
                          </button>
                        </div>
                      </div>

                      {isCardFolded ? (
                        <div className="mcp-outline-body is-compact">
                          <div className="mcp-outline-label is-compact" title={node.label}>
                            {node.label}
                          </div>
                        </div>
                      ) : (
                        <>
                          <div className="mcp-outline-body">
                            <div className="mcp-outline-label">{node.label}</div>

                            {node.note && node.note.trim() ? (
                              <p className="mcp-outline-note">{node.note}</p>
                            ) : null}
                          </div>

                          {hasOutlineTray ? (
                            <div className="mcp-outline-tray">
                              {node.latex && node.latex.trim() ? (
                                <div className="mcp-outline-formula">
                                  <FormulaRenderer latex={node.latex} displayMode />
                                </div>
                              ) : null}

                              {anchors.length > 0 || (node.ref_doc_ids && node.ref_doc_ids.length > 0) ? (
                                <div className="mcp-anchor-row">
                                  {node.ref_doc_ids?.map((docId) => (
                                    <button
                                      key={docId}
                                      type="button"
                                      className="mcp-anchor-chip mcp-ref-chip"
                                      data-testid={`mcp-open-ref-${node.id}`}
                                      title={`打开文献原文精读与一键摘录生卡（${docId}）`}
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        setSelectedNodeId(node.id);
                                        void handleOpenReferenceReader(docId, node.id);
                                      }}
                                    >
                                      精读原文
                                    </button>
                                  ))}
                                  {anchors.map((anc) => (
                                    <button
                                      key={anc.canonical}
                                      type="button"
                                      className="mcp-anchor-chip"
                                      data-testid={`mcp-anchor-${anc.shortDisplay}`}
                                      title={`点击打开或复制源码锚点：${anc.canonical}`}
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        void handleOpenOrCopyAnchor(anc);
                                      }}
                                    >
                                      {anc.shortDisplay}
                                    </button>
                                  ))}
                                </div>
                              ) : null}

                              {isCandidate ? (
                                <div className="mcp-cand-bar">
                                  <button
                                    type="button"
                                    className="mcp-btn is-primary"
                                    data-testid={`mcp-adopt-${node.id}`}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      handleAdoptCandidate(node);
                                    }}
                                  >
                                    ✓ 采纳结论
                                  </button>
                                  <button
                                    type="button"
                                    className="mcp-btn"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      handleDeleteNode(node.id, { cascade: true });
                                    }}
                                  >
                                    忽略
                                  </button>
                                </div>
                              ) : null}
                            </div>
                          ) : null}
                        </>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        ) : (
          <>
            <div className="mcp-stage-optical" aria-hidden="true">
              <div className="mcp-stage-horizon-veil" />
              <div className="mcp-stage-subsurface-halo" />
              <svg className="mcp-stage-filaments" viewBox="0 0 1200 720" preserveAspectRatio="none" focusable="false">
                <defs>
                  <linearGradient id={mcpHorizonRimId} x1="0" y1="0" x2="1" y2="0">
                    <stop offset="0%" stopColor="var(--mcp-opt-rim-edge)" stopOpacity="0" />
                    <stop offset="30%" stopColor="var(--mcp-opt-rim-edge)" stopOpacity="0.56" />
                    <stop offset="52%" stopColor="var(--mcp-opt-rim-core)" stopOpacity="0.86" />
                    <stop offset="76%" stopColor="var(--mcp-opt-rim-edge)" stopOpacity="0.48" />
                    <stop offset="100%" stopColor="var(--mcp-opt-rim-edge)" stopOpacity="0" />
                  </linearGradient>
                  <linearGradient id={mcpSilverFilamentId} x1="0" y1="1" x2="1" y2="0">
                    <stop offset="0%" stopColor="var(--mcp-opt-silver-main)" stopOpacity="0" />
                    <stop offset="22%" stopColor="var(--mcp-opt-silver-main)" stopOpacity="0.68" />
                    <stop offset="58%" stopColor="var(--mcp-opt-silver-sub)" stopOpacity="0.42" />
                    <stop offset="92%" stopColor="var(--mcp-opt-silver-main)" stopOpacity="0" />
                  </linearGradient>
                </defs>
                <path
                  d="M 60 -4 Q 600 76 1140 -4"
                  fill="none"
                  stroke={`url(#${mcpHorizonRimId})`}
                  strokeWidth="1.15"
                  vectorEffect="non-scaling-stroke"
                />
                <path
                  d="M -40 658 C 190 612, 300 426, 560 402 S 955 210, 1240 88"
                  fill="none"
                  stroke={`url(#${mcpSilverFilamentId})`}
                  strokeWidth="1.2"
                  strokeLinecap="round"
                  vectorEffect="non-scaling-stroke"
                />
              </svg>
            </div>
            <ThinkingGraphPane
            graph={graph}
            rawText={activeBody}
            telemetry={streamingCardCount !== null ? STREAMING_TELEMETRY : IDLE_TELEMETRY}
            hideTelemetryRow
            externalFocusRequest={externalFocusReq}
            layoutMode={layoutMode}
            onLayoutModeChange={handleLayoutModeChange}
            pinnedPositions={pinnedPositions}
            onPinPosition={handlePinPosition}
            onUnlockPin={handleUnlockPin}
            onResetAllPins={handleResetAllPins}
            hoveredNodeId={hoveredNodeId}
            onHoverNode={setHoveredNodeId}
            selectedNodeId={selectedNodeId}
            onClearSelection={() => setSelectedNodeId(null)}
            cursorMatchedNodeId={null}
            onSelectNode={(node) => setSelectedNodeId(node.id)}
            onEditNode={handleOpenInspector}
            onAcceptGhost={(node) => handleOpenInspector(node)}
            collapsedNodeIds={collapsedNodeIds}
            onSetCollapsedNodes={setCollapsedNodeIds}
            onToggleCollapse={(nodeId) => {
              setCollapsedNodeIds((prev) => {
                const next = new Set(prev);
                if (next.has(nodeId)) next.delete(nodeId);
                else next.add(nodeId);
                return next;
              });
            }}
            onAdoptCandidate={(node) => handleAdoptCandidate(node)}
            onDismissCandidate={(nodeId) => handleDeleteNode(nodeId, { cascade: true })}
            onAddManualNode={handleAddManualNode}
            onDeleteNode={handleDeleteNode}
            renderPluginFooterSlot={renderGraphCardAnchorSlot}
            hideEmojiIcons
            fullScreenStage
          />
          </>
        )}

        <AnimatePresence>
          {refReaderOpen ? (
            <motion.aside
              key="mcp-ref-reader"
              {...sheetMotionProps}
              className="mcp-inspector-sheet mcp-ref-reader-sheet"
              data-testid="mcp-ref-reader-sheet"
              aria-label="新知识文献原文精读与摘录生卡"
            >
              <div className="mcp-inspector-head">
                <div className="mcp-triage-head-title">
                  <strong>{refReaderDetail?.title ?? '正在加载文献原文…'}</strong>
                  {refReaderDetail ? (
                    <span className="mcp-triage-kind-pill">
                      {refReaderDetail.chunks.length} 个偏移分块 · {refReaderDetail.chars} 字
                    </span>
                  ) : null}
                </div>
                <button
                  type="button"
                  className="mcp-mini-tool"
                  aria-label="关闭原文精读面板"
                  data-testid="mcp-ref-reader-close-btn"
                  onClick={() => setRefReaderOpen(false)}
                >
                  ×
                </button>
              </div>

              {refReaderLoading ? (
                <p className="mcp-outline-note" role="status">
                  正在读取章节目录与精确字符偏移分块…
                </p>
              ) : refReaderDetail ? (
                <>
                  <div className="mcp-search-row">
                    <div className="mcp-search-box">
                      <McpIcon name="search" className="mcp-search-box-icon" />
                      <input
                        type="search"
                        className="mcp-search-input"
                        data-testid="mcp-ref-reader-search"
                        placeholder="在文献内搜概念、公式或边界条件…"
                        value={refReaderQuery}
                        onChange={(e) => setRefReaderQuery(e.target.value)}
                      />
                    </div>
                  </div>

                {refReaderDetail.outline.length > 0 ? (
                  <div className="mcp-filter-chips" role="tablist" aria-label="文献章节导航">
                    <button
                      type="button"
                      className={`mcp-chip${refReaderHeading === null ? ' is-active' : ''}`}
                      onClick={() => setRefReaderHeading(null)}
                    >
                      全部章节 ({refReaderDetail.chunks.length})
                    </button>
                    {refReaderDetail.outline.map((item) => (
                      <button
                        key={`${item.char_start}:${item.heading}`}
                        type="button"
                        className={`mcp-chip${refReaderHeading === item.heading ? ' is-active' : ''}`}
                        onClick={() =>
                          setRefReaderHeading((prev) =>
                            prev === item.heading ? null : item.heading,
                          )
                        }
                      >
                        {item.heading}
                      </button>
                    ))}
                  </div>
                ) : null}

                <div className="mcp-ref-chunk-list">
                  {visibleRefChunks.length === 0 ? (
                    <p className="mcp-outline-note">没有匹配当前筛选条件的文献段落。</p>
                  ) : (
                    visibleRefChunks.map((chunk) => (
                      <div
                        key={chunk.chunk_id}
                        className="mcp-ref-chunk-card"
                        data-testid={`mcp-ref-chunk-${chunk.chunk_index}`}
                      >
                        <div className="mcp-ref-chunk-meta">
                          <strong>{chunk.heading || '正文段落'}</strong>
                          <span>
                            [{chunk.char_start}..{chunk.char_end})
                          </span>
                        </div>
                        <div className="mcp-ref-chunk-text">
                          {parseReferenceChunkSegments(chunk.chunk_text).map((seg, segIdx) =>
                            seg.type === 'math' ? (
                              <FormulaRenderer
                                key={segIdx}
                                latex={seg.latex}
                                displayMode={seg.displayMode}
                                compact={!seg.displayMode}
                                className={
                                  seg.displayMode
                                    ? 'mcp-ref-chunk-formula'
                                    : 'mcp-ref-inline-math'
                                }
                              />
                            ) : (
                              <Fragment key={segIdx}>{seg.text}</Fragment>
                            ),
                          )}
                        </div>
                        <div className="mcp-ref-spawn-bar">
                          <span className="mcp-ref-spawn-hint">摘录生卡：</span>
                          <button
                            type="button"
                            className="mcp-chip"
                            data-testid={`mcp-spawn-chunk-${chunk.chunk_index}-fact`}
                            onClick={() => handleSpawnStudyCardFromChunk(chunk.chunk_index, 'fact')}
                          >
                            + 事实
                          </button>
                          <button
                            type="button"
                            className="mcp-chip"
                            data-testid={`mcp-spawn-chunk-${chunk.chunk_index}-formula`}
                            onClick={() =>
                              handleSpawnStudyCardFromChunk(chunk.chunk_index, 'formula')
                            }
                          >
                            + 公式
                          </button>
                          <button
                            type="button"
                            className="mcp-chip"
                            data-testid={`mcp-spawn-chunk-${chunk.chunk_index}-conclusion`}
                            onClick={() =>
                              handleSpawnStudyCardFromChunk(chunk.chunk_index, 'conclusion')
                            }
                          >
                            + 结论
                          </button>
                          <button
                            type="button"
                            className="mcp-chip"
                            data-testid={`mcp-spawn-chunk-${chunk.chunk_index}-con`}
                            onClick={() => handleSpawnStudyCardFromChunk(chunk.chunk_index, 'con')}
                          >
                            + 踩坑
                          </button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
                </>
              ) : null}
            </motion.aside>
          ) : null}
        </AnimatePresence>

        <AnimatePresence>
          {triageSheetOpen ? (
            <motion.aside
              key="mcp-triage"
              {...sheetMotionProps}
              className="mcp-inspector-sheet mcp-triage-sheet"
              data-testid="mcp-triage-sheet"
              aria-label="零模型拆解报错堆栈与 Git Diff"
            >
            <div className="mcp-inspector-head">
              <div className="mcp-triage-head-title">
                <strong>零模型拆解堆栈 / Git Diff</strong>
                {triagePreview ? (
                  <span className="mcp-triage-kind-pill" data-testid="mcp-triage-kind-pill">
                    {DIAGNOSTIC_KIND_META[triagePreview.diagnosticKind].label}
                  </span>
                ) : null}
              </div>
              <button
                type="button"
                className="mcp-mini-tool"
                aria-label="关闭拆解面板"
                onClick={() => setTriageSheetOpen(false)}
              >
                ×
              </button>
            </div>

            <div className="mcp-triage-presets">
              <span className="mcp-triage-preset-hint">一键填入示例或直接粘贴终端输出：</span>
              <div className="mcp-topbar-right">
                <button
                  type="button"
                  className="mcp-chip"
                  data-testid="mcp-triage-sample-tb"
                  onClick={() => setTriageRawText(SAMPLE_PYTHON_TRACEBACK)}
                >
                  示例 Traceback
                </button>
                <button
                  type="button"
                  className="mcp-chip"
                  data-testid="mcp-triage-sample-diff"
                  onClick={() => setTriageRawText(SAMPLE_GIT_DIFF)}
                >
                  示例 Git Diff
                </button>
                <button
                  type="button"
                  className="mcp-chip"
                  data-testid="mcp-triage-sample-flow"
                  onClick={() => setTriageRawText(SAMPLE_CALL_FLOW)}
                >
                  示例调用脉络
                </button>
              </div>
            </div>

            <label className="mcp-field">
              <span>粘贴报错堆栈、pytest/tsc 输出、git diff 或 A -&gt; B -&gt; C 开发调用链草图</span>
              <textarea
                rows={6}
                className="mcp-triage-textarea"
                data-testid="mcp-triage-textarea"
                placeholder="粘贴 Traceback (most recent call last): ... 或 diff --git a/... b/..."
                value={triageRawText}
                onChange={(e) => setTriageRawText(e.target.value)}
              />
            </label>

            {triagePreview ? (
              <div className="mcp-triage-preview" data-testid="mcp-triage-preview">
                <div className="mcp-triage-preview-stats">
                  <span>
                    将生成 <strong>{triagePreview.nodes.length}</strong> 张金字塔排障卡 · 识别{' '}
                    <strong>{triagePreview.anchors.length}</strong> 处 <code>file:line</code> 锚点
                  </span>
                  {triagePreview.riskCount > 0 ? (
                    <span className="mcp-triage-risk-badge">
                      检出 {triagePreview.riskCount} 处潜在踩坑风险
                    </span>
                  ) : null}
                </div>
                {triagePreview.anchors.length > 0 ? (
                  <div className="mcp-anchor-row">
                    {triagePreview.anchors.slice(0, 5).map((anc) => (
                      <span key={anc.canonical} className="mcp-anchor-chip is-static">
                        {anc.shortDisplay}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}

            <div className="mcp-triage-options">
              <label className="mcp-triage-check">
                <input
                  type="checkbox"
                  checked={triageRecallPitfalls}
                  onChange={(e) => setTriageRecallPitfalls(e.target.checked)}
                />
                <span>自动从历史画板与收件箱召回相似踩坑候选（虚线隔离，零日记污染）</span>
              </label>
              {selectedNode ? (
                <label className="mcp-triage-check">
                  <input
                    type="checkbox"
                    checked={triageAttachToSelected}
                    onChange={(e) => setTriageAttachToSelected(e.target.checked)}
                  />
                  <span>挂载到当前选中卡「{selectedNode.label.slice(0, 18)}」下方</span>
                </label>
              ) : null}
            </div>

            <div className="mcp-inspector-actions">
              <button
                type="button"
                className="mcp-btn"
                disabled={!triageRawText}
                onClick={() => setTriageRawText('')}
              >
                清空
              </button>
              <div className="mcp-topbar-right">
                <button
                  type="button"
                  className="mcp-btn"
                  onClick={() => setTriageSheetOpen(false)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="mcp-btn is-primary"
                  data-testid="mcp-triage-submit-btn"
                  disabled={!triagePreview || triageSubmitting}
                  onClick={() => void handleSubmitDiagnosticTriage()}
                >
                  {triageSubmitting ? '拆解中…' : '生成排障子树'}
                </button>
              </div>
            </div>
          </motion.aside>
          ) : null}
        </AnimatePresence>

        <AnimatePresence>
          {logicBriefOpen ? (
            <motion.aside
              key="mcp-logic-brief"
              {...sheetMotionProps}
              className="mcp-inspector-sheet mcp-logic-brief-sheet"
              data-testid="mcp-logic-brief-sheet"
              aria-label="开发逻辑脉络梳理与防坑攻关简报"
            >
            <div className="mcp-inspector-head">
              <div className="mcp-triage-head-title">
                <strong>开发逻辑脉络与防坑简报</strong>
                <span className="mcp-triage-kind-pill">
                  完成度 {devLogic.progress.completionPercent}%
                </span>
              </div>
              <button
                type="button"
                className="mcp-mini-tool"
                aria-label="关闭脉络与简报面板"
                data-testid="mcp-logic-brief-close-btn"
                onClick={() => setLogicBriefOpen(false)}
              >
                ×
              </button>
            </div>

            {devLogic.causalChain.length > 0 ? (
              <div className="mcp-logic-section">
                <div className="mcp-logic-sec-title">
                  上游执行与因果链（点击定位节点或打开源码）
                </div>
                <ol className="mcp-causal-chain-list">
                  {devLogic.causalChain.map(({ node, anchors }, idx) => {
                    const st = node.dev_status ? DEV_STATUS_META[node.dev_status] : null;
                    const isFocus = devLogic.focusNode?.id === node.id;
                    return (
                      <li
                        key={node.id}
                        className={`mcp-causal-step${isFocus ? ' is-focus' : ''}`}
                      >
                        <div className="mcp-causal-step-row">
                          <button
                            type="button"
                            className="mcp-causal-node-btn"
                            onClick={() => setSelectedNodeId(node.id)}
                          >
                            <span className="mcp-causal-idx">{idx + 1}</span>
                            {st ? <span className={`mcp-status-pill mcp-status-pill--${node.dev_status}`}>{st.shortLabel}</span> : null}
                            <span className="mcp-causal-node-label">{node.label}</span>
                          </button>
                          {node.dev_status === 'open' || node.dev_status === 'investigating' ? (
                            <button
                              type="button"
                              className="mcp-chip"
                              data-testid={`mcp-verify-blocker-${node.id}`}
                              title="确认该卡点已解决，一键标记为已验证"
                              onClick={() => handleMarkNodeVerified(node.id)}
                            >
                              ✓ 已解决
                            </button>
                          ) : null}
                        </div>
                        {anchors.length > 0 ? (
                          <div className="mcp-anchor-row">
                            {anchors.slice(0, 3).map((anc) => (
                              <button
                                key={anc.canonical}
                                type="button"
                                className="mcp-anchor-chip"
                                onClick={() => void handleOpenOrCopyAnchor(anc)}
                              >
                                {anc.shortDisplay}
                              </button>
                            ))}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ol>
              </div>
            ) : null}

            {devLogic.branchPitfalls.length > 0 ? (
              <div className="mcp-logic-section">
                <div className="mcp-logic-sec-title">
                  关联踩坑护栏（{devLogic.branchPitfalls.length} 项边界约束）
                </div>
                <ul className="mcp-pitfall-guard-list">
                  {devLogic.branchPitfalls.map(({ node, anchors }) => (
                    <li key={node.id} className="mcp-pitfall-guard-item">
                      <div className="mcp-pitfall-guard-title">
                        {node.label}
                        {anchors[0] ? (
                          <button
                            type="button"
                            className="mcp-anchor-chip"
                            onClick={() => void handleOpenOrCopyAnchor(anchors[0]!)}
                          >
                            {anchors[0].shortDisplay}
                          </button>
                        ) : null}
                      </div>
                      {node.note ? <p className="mcp-outline-note">{node.note}</p> : null}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}

            <div className="mcp-logic-section">
              <div className="mcp-logic-sec-head">
                <span className="mcp-logic-sec-title">Agent 协同攻关简报模式</span>
                <div
                  ref={briefCapsule.trackRef}
                  className="mcp-brief-seg"
                  role="tablist"
                  aria-label="简报模式切换"
                  data-slider-ready={briefCapsule.ready ? 'true' : 'false'}
                >
                  <SlidingCapsuleThumb
                    geometry={briefCapsule.geometry}
                    animate={briefCapsule.animate}
                    reducedMotion={reducedMotion}
                    className="mcp-capsule-thumb"
                  />
                  {(['root_cause', 'anti_pitfall_impl', 'verification'] as const).map((mKey) => {
                    const mMeta = DEV_BRIEF_MODE_META[mKey];
                    return (
                      <button
                        key={mKey}
                        ref={(el) => briefCapsule.setItemRef(mKey, el)}
                        type="button"
                        role="tab"
                        aria-selected={briefMode === mKey}
                        data-testid={`mcp-brief-mode-${mKey}`}
                        className={`mcp-view-seg-btn${briefMode === mKey ? ' is-active' : ''}`}
                        title={mMeta.subtitle}
                        onClick={() => setBriefMode(mKey)}
                      >
                        {mMeta.label}
                      </button>
                    );
                  })}
                </div>
              </div>
              <pre className="mcp-brief-preview" data-testid="mcp-brief-preview">
                {compiledDevBrief}
              </pre>
            </div>

            <div className="mcp-inspector-actions">
              <button
                type="button"
                className="mcp-btn"
                data-testid="mcp-copy-brief-btn"
                onClick={() => void handleCopyOrInjectDevBrief(false)}
              >
                复制简报
              </button>
              <div className="mcp-topbar-right">
                <button
                  type="button"
                  className="mcp-btn"
                  onClick={() => setLogicBriefOpen(false)}
                >
                  关闭
                </button>
                <button
                  type="button"
                  className="mcp-btn is-primary"
                  data-testid="mcp-inject-brief-btn"
                  onClick={() => void handleCopyOrInjectDevBrief(true)}
                >
                  注入 Agent 上下文
                </button>
              </div>
            </div>
          </motion.aside>
          ) : null}
        </AnimatePresence>

        <AnimatePresence>
          {inspectorDraft ? (
            <motion.aside
              key="mcp-card-inspector"
              {...sheetMotionProps}
              className="mcp-inspector-sheet"
              data-testid="mcp-inspector-sheet"
              aria-label="语义卡片详情编辑"
            >
            <div className="mcp-inspector-head">
              <strong>编辑语义卡片</strong>
              <button
                type="button"
                className="mcp-mini-tool"
                aria-label="关闭编辑面板"
                onClick={() => setInspectorDraft(null)}
              >
                ×
              </button>
            </div>

            <div className="mcp-inspector-grid">
              <label className="mcp-field">
                <span>标题</span>
                <input
                  type="text"
                  data-testid="mcp-inspector-label"
                  value={inspectorDraft.label}
                  onChange={(e) =>
                    setInspectorDraft((prev) => (prev ? { ...prev, label: e.target.value } : null))
                  }
                />
              </label>

              <div className="mcp-field-row">
                <label className="mcp-field">
                  <span>卡片类型</span>
                  <select
                    value={inspectorDraft.kind}
                    onChange={(e) =>
                      setInspectorDraft((prev) =>
                        prev ? { ...prev, kind: e.target.value as CardKind } : null,
                      )
                    }
                  >
                    {EDITABLE_KINDS.map((k) => (
                      <option key={k} value={k}>
                        {getCardMeta(k).badge}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="mcp-field">
                  <span>排障状态</span>
                  <select
                    data-testid="mcp-inspector-status"
                    value={inspectorDraft.devStatus}
                    onChange={(e) =>
                      setInspectorDraft((prev) =>
                        prev ? { ...prev, devStatus: e.target.value as DevStatus | '' } : null,
                      )
                    }
                  >
                    <option value="">无状态标记</option>
                    {DEV_STATUS_ORDER.map((st) => (
                      <option key={st} value={st}>
                        {DEV_STATUS_META[st].label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <label className="mcp-field">
                <span>短标签（2-6字纯文本）</span>
                <input
                  type="text"
                  maxLength={12}
                  placeholder="如：根因定位 / 踩坑"
                  value={inspectorDraft.tag}
                  onChange={(e) =>
                    setInspectorDraft((prev) => (prev ? { ...prev, tag: e.target.value } : null))
                  }
                />
              </label>

              <label className="mcp-field">
                <span>源码锚点与排障备注（支持多处 path/file.py:120-145）</span>
                <textarea
                  rows={2}
                  data-testid="mcp-inspector-note"
                  placeholder="例如：server/lite_sync.py:340-358 事务锁重入风险"
                  value={inspectorDraft.note}
                  onChange={(e) =>
                    setInspectorDraft((prev) => (prev ? { ...prev, note: e.target.value } : null))
                  }
                />
              </label>

              <label className="mcp-field">
                <span>LaTeX 公式（可选，不含外层 $）</span>
                <input
                  type="text"
                  placeholder="\mathcal{O}(V + E + M)"
                  value={inspectorDraft.latex}
                  onChange={(e) =>
                    setInspectorDraft((prev) => (prev ? { ...prev, latex: e.target.value } : null))
                  }
                />
              </label>
            </div>

            <div className="mcp-inspector-actions">
              <button
                type="button"
                className="mcp-btn mcp-btn--danger"
                onClick={() => handleDeleteNode(inspectorDraft.nodeId, { cascade: false })}
              >
                删除此卡
              </button>
              <div className="mcp-topbar-right">
                <button type="button" className="mcp-btn" onClick={() => setInspectorDraft(null)}>
                  取消
                </button>
                <button
                  type="button"
                  className="mcp-btn is-primary"
                  data-testid="mcp-inspector-save"
                  onClick={handleCommitInspector}
                >
                  保存修改
                </button>
              </div>
            </div>
          </motion.aside>
          ) : null}
        </AnimatePresence>
      </main>

      {undoSnapshot ? (
        <div className="mcp-undo-bar" role="status">
          <span>已删除「{undoSnapshot.label.slice(0, 18)}」</span>
          <button type="button" className="mcp-btn" onClick={handleUndoDelete}>
            撤销
          </button>
        </div>
      ) : null}

      <AnimatePresence>
        {composeOpen && composeTargetNodes.length > 0 ? (
          <motion.section
            key="mcp-compose-popover"
            ref={composePopoverRef}
            {...sheetMotionProps}
            className="mcp-compose-popover"
            data-testid="mcp-compose-popover"
            aria-label="附言发给 Agent"
          >
            <div className="mcp-compose-head">
              <div className="mcp-compose-target-summary">
                <McpIcon name="chat" />
                <span>
                  {composeTargetNodes.length > 1
                    ? `将携带已选 ${composeTargetNodes.length} 张卡片因果链发给 Agent`
                    : `将携带「${truncateGraphemes(composeTargetNodes[0]!.label, 22)}」因果链发给 Agent`}
                </span>
              </div>
              <button
                type="button"
                className="mcp-mini-tool"
                aria-label="关闭附言发送框"
                onClick={() => setComposeOpen(false)}
              >
                ×
              </button>
            </div>

            <div className="mcp-compose-chips" role="group" aria-label="快捷附言指令">
              {COMPOSE_QUICK_PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className="mcp-chip"
                  data-testid={`mcp-compose-preset-${preset.id}`}
                  onClick={() => {
                    setComposeNote((prev) => appendComposeQuickPreset(prev, preset.promptText));
                    composeInputRef.current?.focus();
                  }}
                >
                  {preset.chipLabel}
                </button>
              ))}
            </div>

            <textarea
              ref={composeInputRef}
              rows={2}
              className="mcp-compose-textarea"
              data-testid="mcp-compose-input"
              placeholder="补充你的想法、限制条件或指定关注的文件（Enter 发送，Shift+Enter 换行）…"
              value={composeNote}
              onChange={(e) => setComposeNote(e.target.value)}
              onCompositionStart={() => {
                composeComposingRef.current = true;
              }}
              onCompositionEnd={() => {
                composeComposingRef.current = false;
              }}
              onKeyDown={(e) => {
                if (
                  composeComposingRef.current ||
                  e.nativeEvent.isComposing ||
                  e.keyCode === 229
                ) {
                  return;
                }
                if (e.key === 'Escape') {
                  e.preventDefault();
                  setComposeOpen(false);
                  return;
                }
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  void handleSubmitComposeToAgent();
                }
              }}
            />

            <div className="mcp-compose-foot">
              <span className="mcp-compose-hint">
                点击确认后才发送；若想在主对话框自由编辑，推荐点下方「放入输入框」
              </span>
              <div className="mcp-topbar-right">
                <button
                  type="button"
                  className="mcp-btn"
                  data-testid="mcp-compose-cancel-btn"
                  onClick={() => setComposeOpen(false)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="mcp-btn is-primary"
                  data-testid="mcp-compose-submit-btn"
                  disabled={composeSending || composeTargetNodes.length === 0}
                  onClick={() => void handleSubmitComposeToAgent()}
                >
                  {composeSending ? '发送中…' : '发送给 Agent'}
                </button>
              </div>
            </div>
          </motion.section>
        ) : null}
      </AnimatePresence>

      {canUpdateContext && hasActiveStagedContext(stagedContext) ? (
        <div
          className="mcp-staged-strip"
          data-testid="mcp-staged-strip"
          role="region"
          aria-label="对话输入框待发附件胶囊队列"
        >
          <span className="mcp-staged-strip-label">
            <McpIcon name="paperclip" />
            已在输入框 ({stagedTotalCount})
          </span>
          <div className="mcp-staged-pill-list">
            {stagedNodesList.map((node) => {
              const pillUi = buildNodePillUiMeta(node, activeTitle);
              const meta = getCardDisplayMeta(node);
              return (
                <span
                  key={node.id}
                  className={`mcp-staged-pill${selectedNodeId === node.id ? ' is-selected' : ''}`}
                  data-testid={`mcp-staged-pill-${node.id}`}
                  title={pillUi.description}
                >
                  <button
                    type="button"
                    className="mcp-staged-pill-focus"
                    onClick={() => setSelectedNodeId(node.id)}
                  >
                    <span>[{meta.badge}]</span>
                    <span>{truncateGraphemes(node.label, 14)}</span>
                  </button>
                  <button
                    type="button"
                    className="mcp-staged-pill-remove"
                    data-testid={`mcp-unstage-pill-${node.id}`}
                    aria-label={`从输入框移出 ${node.label}`}
                    onClick={() => void handleRemoveStagedNodeById(node.id)}
                  >
                    ×
                  </button>
                </span>
              );
            })}
            {stagedContext.wholeBoard ? (
              <span
                className="mcp-staged-pill"
                data-testid="mcp-staged-pill-whole-board"
                title={`画板《${activeTitle}》全部已确认语义卡片与拓扑脉络`}
              >
                <span className="mcp-staged-pill-focus">
                  全图 ({graph.nodes.filter((n) => n.stage !== 'candidate').length}卡)
                </span>
                <button
                  type="button"
                  className="mcp-staged-pill-remove"
                  aria-label="从输入框移出全图"
                  onClick={() => void handleClearStagedContext()}
                >
                  ×
                </button>
              </span>
            ) : null}
            {stagedContext.briefMode ? (
              <span
                className="mcp-staged-pill"
                data-testid="mcp-staged-pill-brief"
                title={DEV_BRIEF_MODE_META[stagedContext.briefMode].subtitle}
              >
                <span className="mcp-staged-pill-focus">
                  {DEV_BRIEF_MODE_META[stagedContext.briefMode].label}简报
                </span>
                <button
                  type="button"
                  className="mcp-staged-pill-remove"
                  aria-label="从输入框移出简报"
                  onClick={() => void handleClearStagedContext()}
                >
                  ×
                </button>
              </span>
            ) : null}
          </div>
          <div className="mcp-staged-strip-actions">
            <button
              type="button"
              className="mcp-staged-link-btn"
              data-testid="mcp-resync-staged-btn"
              title="若已在宿主输入框手动删掉胶囊，点击重新推送当前队列"
              onClick={() => void handleResyncStagedContext()}
            >
              同步
            </button>
            <button
              type="button"
              className="mcp-staged-link-btn"
              data-testid="mcp-clear-staged-btn"
              onClick={() => void handleClearStagedContext()}
            >
              清空
            </button>
          </div>
        </div>
      ) : null}

      <footer className="mcp-action-bar">
        <div className="mcp-action-bar-left">
          {selectedNode ? (
            <>
              <span className="mcp-selected-dot" aria-hidden="true" />
              <span title={selectedNode.label}>已选：{selectedNode.label}</span>
            </>
          ) : (
            <span>共 {graph.nodes.length} 张推演卡片</span>
          )}
        </div>
        <div className="mcp-topbar-right">
          {selectedAnchors.slice(0, 2).map((anc) => (
            <button
              key={anc.canonical}
              type="button"
              className="mcp-btn"
              title={`打开或复制源码锚点：${anc.canonical}`}
              onClick={() => void handleOpenOrCopyAnchor(anc)}
            >
              {anc.shortDisplay}
            </button>
          ))}
          <button
            type="button"
            className="mcp-btn"
            data-testid="mcp-distill-inbox-btn"
            disabled={!connected || distilling || graph.nodes.length === 0}
            title="将选中分支或画板踩坑/公式结论以 sidecar 模式沉淀至资料收件箱（不污染个人日记）"
            onClick={() => void handleDistillToInbox()}
          >
            {distilling ? '沉淀中…' : '沉淀知识库'}
          </button>
          {canSendMessage && composeTargetNodes.length > 0 ? (
            <button
              ref={composeTriggerRef}
              type="button"
              data-testid="mcp-compose-send-btn"
              className={`mcp-btn${composeOpen ? ' is-staged' : ''}`}
              aria-expanded={composeOpen}
              title="打开附言框，补充你的问题或约束后再发送给当前对话 Agent（防单次误触盲发）"
              onClick={() => setComposeOpen((prev) => !prev)}
            >
              附言发给 Agent
            </button>
          ) : null}
          {canUpdateContext ? (
            <button
              type="button"
              data-testid="mcp-attach-context-btn"
              className={`mcp-btn ${attachBtnMeta.isStaged ? 'is-staged' : 'is-primary'}`}
              title={attachBtnMeta.title}
              onClick={() => void handleAttachToConversation()}
            >
              {attachBtnMeta.label}
            </button>
          ) : null}
        </div>
      </footer>

      {toast ? <div className="mcp-toast">{toast}</div> : null}
    </div>
  );
}
