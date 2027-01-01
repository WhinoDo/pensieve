import './writing-scene.css';
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { motion } from 'motion/react';
import { isApiAvailable, isLocalDesktop } from '../../api/base';
import { copyTextSafe } from '../../ui/clipboard';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { captureActiveTriggerElement, resolveRightRailReservePx } from '../../ui/focusTrap';
import { isImeKeyEvent, isPrimaryModifierKey, readImeTimestamp } from '../../ui/ime';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import { useTouchInput } from '../../hooks/useTouchInput';
import { BoardIoMenu, type ExportPreviewPayload } from '../thinking/BoardIoMenu';
import { useThinkingTour } from '../thinking/useThinkingTour';
import {
  buildClientResearchDossier,
  buildGraphSvgMarkup,
  exportGraphAsSvgOrPng,
  sanitizeFileStem,
  triggerBlobDownload,
  type BoardExportFormat,
  type PreviewableExportFormat,
  type ReadImportFileResult,
  type SvgExportTheme,
} from '../thinking/boardIo';
import { DeletionUndoToast } from '../thinking/DeletionUndoToast';
import {
  formatNodeForBodyInsertion,
  type CandidateActionIntent,
} from '../thinking/cardActions';
import type { ScrubCommitOptions } from '../thinking/CheckpointTimeline';
import type { BranchDiffFilter } from '../thinking/BranchDiffHud';
import {
  buildArchivedBranchesModel,
  computeCheckpointGraphDiff,
  formatCheckpointTime,
  resolveActiveChain,
  type CheckpointGraphDiffSummaryCounts,
} from '../thinking/checkpointBranches';
import { IbisWeighingStrip } from '../thinking/IbisWeighingStrip';
import type { CardEditDraft } from '../thinking/NodeFocusBar';
import { isNonBodyOriginNode } from '../thinking/prune';
import type { ReferenceHighlightSpan, ReferenceReaderDocOption } from '../thinking/ReferenceReaderDrawer';
import { summarizeAssistantAnswerForCandidateCard } from '../thinking/desktopStudyExcerpt';
import { buildCandidateCardFromSidecarPreview } from '../thinking/memoryGovernance';
import { extractBoardPortalLinks } from '../thinking/subtreePortal';

const AttachReferenceDialog = lazy(() =>
  import('../thinking/AttachReferenceDialog').then((m) => ({
    default: m.AttachReferenceDialog,
  })),
);
const CardQaPanel = lazy(() =>
  import('../thinking/CardQaPanel').then((m) => ({ default: m.CardQaPanel })),
);
const ThinkingTourHud = lazy(() =>
  import('../thinking/ThinkingTourHud').then((m) => ({ default: m.ThinkingTourHud })),
);
const CheckpointTimeline = lazy(() =>
  import('../thinking/CheckpointTimeline').then((m) => ({
    default: m.CheckpointTimeline,
  })),
);
const BranchDiffHud = lazy(() =>
  import('../thinking/BranchDiffHud').then((m) => ({
    default: m.BranchDiffHud,
  })),
);
const NodeFocusBar = lazy(() =>
  import('../thinking/NodeFocusBar').then((m) => ({ default: m.NodeFocusBar })),
);
const PersonalProfileDrawer = lazy(() =>
  import('../thinking/PersonalProfileDrawer').then((m) => ({
    default: m.PersonalProfileDrawer,
  })),
);
const ReferenceReaderDrawer = lazy(() =>
  import('../thinking/ReferenceReaderDrawer').then((m) => ({
    default: m.ReferenceReaderDrawer,
  })),
);

const evaluateFormulaEquivalencesLazy = (g: import('../thinking/types').ThinkingGraphState) =>
  import('../thinking/formulaCompute').then((m) => m.evaluateGraphFormulaEquivalences(g));
import { resolveCanvasWeighableContext } from '../thinking/routingSampling';
import { collectCollapsedAncestorsToUnfold } from '../thinking/graphNavigation';
import { SidecarReferencePopover } from '../thinking/SidecarReferencePopover';
import {
  ThinkingGraphPane,
  type CollapsingNodePhantom,
  type ViewportSafeInsets,
} from '../thinking/ThinkingGraphPane';
import { readStoredLayoutMode, writeStoredLayoutMode } from '../thinking/layout';
import {
  createThinkingBoard,
  deleteThinkingBoard,
  exportLiveThinkingGraphFile,
  exportThinkingBoardFile,
  fetchKnowledgeDocuments,
  fetchPersonalProfile,
  fetchThinkingBoard,
  importThinkingBoard,
  saveManualCheckpoint,
  splitSubtreeToBoard,
  streamCardChat,
  updateThinkingBoard,
} from '../thinking/api';
import { buildSampleShowcaseBoard } from '../thinking/sampleBoard';
import { useThinkingSession } from '../thinking/useThinkingSession';
import {
  buildEditorBackdropSegments,
  CARD_CHAT_MAX_HISTORY_TURNS,
  CARD_CHAT_MAX_QUESTION_CHARS,
  CARD_CHAT_MAX_TURN_CHARS,
  computeDeleteNodeImpact,
  resolveGhostInputSlots,
  resolveGhostPromptInBody,
  truncateCodePoints,
  utf16OffsetToCodePoint,
  verifyCodePointEvidence,
  type CardChatMessage,
  type DivergeMode,
  type EditorSpotlightSpan,
  type EngineTier,
  type LayoutMode,
  type Point2D,
  type RagHintItem,
  type ThinkingNode,
} from '../thinking/types';
import {
  buildCellNodeIndex,
  computeCellSpans,
  createThinkingCell,
  findCellSpanForUtf16Offset,
  mapGlobalCpSpanToCellUtf16,
  planGhostInsertionInCells,
  readStoredEditorSyncMode,
  readStoredEditorViewMode,
  rememberCellLayoutSnapshot,
  restoreCellsForBody,
  saveStoredEditorSyncMode,
  saveStoredEditorViewMode,
  serializeCells,
  type EditorSyncMode,
  type EditorViewMode,
  type ThinkingCell,
} from './thinkingCells';
import { computeScrollTopToRevealRect } from './editorScroll';
import { countDisplayWords } from './wordCount';
import {
  ThinkingCellList,
  type CellFocusRequest,
  type CellHoverRevealTarget,
  type CellScrollRequest,
} from './ThinkingCellList';
import { detectTextDeletion } from '../thinking/prune';
import { FloatingEditorPod } from './FloatingEditorPod';
import { JudgmentPanel } from './JudgmentPanel';
import {
  DIARY_PURGED_EVENT,
  isValidIsoCalendarDate,
  recordLastEditedThinkingRoute,
  writingBoardDraftKey,
  writingDraftKey,
} from './storageKeys';
import { ensureDiary, getTodayDiary, getJob, getDiaryRevisionDetail, listDiaryRevisions, saveDiaryState, saveDraft, submitDiary, openEventStream, retryJob,
  type ConflictError, type DiaryRevision, type Draft, type AcceptedSpan } from './api';

type LocalDraft = {
  body: string;
  baseBody: string;
  cells?: ThinkingCell[];
  title?: string;
  baseTitle?: string;
  version: number | null;
  diaryId: string | null;
  spans: AcceptedSpan[];
  jobId: string | null;
  mood?: string | null;
  energy?: string | null;
};

const MOOD_OPTIONS = ['不错', '平静', '专注', '疲惫', '焦虑'] as const;
const ENERGY_OPTIONS = ['高', '中', '低'] as const;
const DEFAULT_BOARD_TITLE = '未命名思考画板';
const IME_SWITCH_NOTICE = '请先完成输入法选词后再切换视图模式。';
type SaveState = 'loading' | 'dirty' | 'saving' | 'saved' | 'offline' | 'conflict' | 'error' | 'storage-error';
type GhostFlightState = {
  id: string;
  label: string;
  skeleton: string;
  insertAt: number;
  targetCellId?: string | null;
  from: Point2D;
  to: Point2D;
};
function localDate() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
function readLocal(key: string): LocalDraft | null {
  try { return JSON.parse(localStorage.getItem(key) ?? 'null') as LocalDraft | null; } catch { return null; }
}

/** 轻量离线镜像计算 <textarea> 指定字符偏移处的视口坐标（仅用于虚线盲点卡飞入终点定位）。 */
function measureTextareaCaretPoint(el: HTMLTextAreaElement, offset: number): Point2D {
  const rect = el.getBoundingClientRect();
  const style = window.getComputedStyle(el);
  const mirror = document.createElement('div');
  mirror.style.position = 'fixed';
  mirror.style.visibility = 'hidden';
  mirror.style.pointerEvents = 'none';
  mirror.style.whiteSpace = 'pre-wrap';
  mirror.style.wordWrap = 'break-word';
  mirror.style.overflowWrap = 'break-word';
  mirror.style.left = `${rect.left}px`;
  mirror.style.top = `${rect.top}px`;
  mirror.style.width = `${el.clientWidth}px`;
  mirror.style.fontFamily = style.fontFamily;
  mirror.style.fontSize = style.fontSize;
  mirror.style.lineHeight = style.lineHeight;
  mirror.style.letterSpacing = style.letterSpacing;
  mirror.style.paddingTop = style.paddingTop;
  mirror.style.paddingRight = style.paddingRight;
  mirror.style.paddingBottom = style.paddingBottom;
  mirror.style.paddingLeft = style.paddingLeft;
  mirror.style.boxSizing = style.boxSizing;

  const before = el.value.slice(0, Math.max(0, Math.min(el.value.length, offset)));
  mirror.textContent = before;
  const marker = document.createElement('span');
  marker.textContent = '\u200b';
  mirror.appendChild(marker);
  document.body.appendChild(mirror);
  const markerRect = marker.getBoundingClientRect();
  document.body.removeChild(mirror);

  const clampedY = Math.min(
    rect.bottom - 24,
    Math.max(rect.top + 8, markerRect.top - el.scrollTop),
  );
  const clampedX = Math.min(
    rect.right - 120,
    Math.max(rect.left + 8, markerRect.left),
  );
  return { x: clampedX, y: clampedY };
}

type WritePageProps = {
  focusMode?: boolean;
  editorExpanded?: boolean;
  onToggleEditor?: () => void;
  onSetEditorExpanded?: (open: boolean) => void;
  onDiaryReady?: () => void;
};

/** 自动保存触发的外壳刷新（最近记录、徽章）最小间隔。 */
const AUTOSAVE_SHELL_NOTIFY_INTERVAL_MS = 20_000;
const EMPTY_STRING_SET: ReadonlySet<string> = new Set<string>();

// memo：App 层的日记刷新计数等无关状态变化时，不重渲染整棵写作与图谱子树（props 均为稳定引用）。
export const WritePage = memo(function WritePage({
  focusMode = false,
  editorExpanded = true,
  onToggleEditor,
  onSetEditorExpanded,
  onDiaryReady,
}: WritePageProps = {}) {
  const [params, setParams] = useSearchParams();
  const rawBoard = params.get('board') ?? '';
  const boardId = /^board-[a-zA-Z0-9_-]{4,64}$/.test(rawBoard) ? rawBoard : null;
  const rawDate = params.get('date') ?? '';
  const date = isValidIsoCalendarDate(rawDate) ? rawDate : localDate();
  const attachDocId = (params.get('attach_doc') ?? '').trim() || null;
  const focusNodeId = (params.get('focus_node') ?? '').trim() || null;
  const clearAttachDocParam = useCallback(() => {
    setParams((prev) => {
      if (!prev.has('attach_doc')) return prev;
      const next = new URLSearchParams(prev);
      next.delete('attach_doc');
      return next;
    }, { replace: true });
  }, [setParams]);
  const clearFocusNodeParam = useCallback(() => {
    setParams((prev) => {
      if (!prev.has('focus_node')) return prev;
      const next = new URLSearchParams(prev);
      next.delete('focus_node');
      return next;
    }, { replace: true });
  }, [setParams]);
  const [resetEpoch, setResetEpoch] = useState(0);
  const [flashNotice, setFlashNotice] = useState<{ targetKey: string; text: string } | null>(null);
  const activeTargetKey = boardId ?? date;
  const matchedFlashMessage =
    flashNotice && flashNotice.targetKey === activeTargetKey ? flashNotice.text : '';
  const queueFlashForTarget = useCallback((targetKey: string, text: string) => {
    setFlashNotice({ targetKey, text });
  }, []);
  const consumeMatchedFlash = useCallback(() => {
    setFlashNotice((prev) => (prev && prev.targetKey === activeTargetKey ? null : prev));
  }, [activeTargetKey]);

  useEffect(() => {
    const onDiaryPurged = (event: Event) => {
      const detail = (event as CustomEvent<{ diaryDate?: string }>).detail;
      if (!boardId && detail?.diaryDate === date) {
        setResetEpoch((prev) => prev + 1);
      }
    };
    window.addEventListener(DIARY_PURGED_EVENT, onDiaryPurged);
    return () => window.removeEventListener(DIARY_PURGED_EVENT, onDiaryPurged);
  }, [boardId, date]);

  return (
    <Editor
      key={`${boardId ?? date}:${resetEpoch}`}
      date={date}
      boardId={boardId}
      attachDocId={attachDocId}
      onConsumeAttachDoc={clearAttachDocParam}
      focusNodeId={focusNodeId}
      onConsumeFocusNode={clearFocusNodeParam}
      initialMessage={matchedFlashMessage}
      onQueueFlashMessage={queueFlashForTarget}
      onConsumeFlashMessage={consumeMatchedFlash}
      focusMode={focusMode}
      editorExpanded={editorExpanded}
      onToggleEditor={onToggleEditor}
      onSetEditorExpanded={onSetEditorExpanded}
      onDiaryReady={onDiaryReady}
    />
  );
});

function Editor({
  date,
  boardId = null,
  attachDocId = null,
  onConsumeAttachDoc,
  focusNodeId = null,
  onConsumeFocusNode,
  initialMessage = '',
  onQueueFlashMessage,
  onConsumeFlashMessage,
  editorExpanded = true,
  onToggleEditor,
  onSetEditorExpanded,
  onDiaryReady,
}: {
  date: string;
  boardId?: string | null;
  attachDocId?: string | null;
  onConsumeAttachDoc?: () => void;
  focusNodeId?: string | null;
  onConsumeFocusNode?: () => void;
  initialMessage?: string;
  onQueueFlashMessage?: (targetKey: string, msg: string) => void;
  onConsumeFlashMessage?: () => void;
} & WritePageProps) {
  const navigate = useNavigate();
  const isBoardMode = Boolean(boardId);
  const cacheKey = boardId ? writingBoardDraftKey(boardId) : writingDraftKey(date);

  // 自动保存成功后通知外壳刷新最近记录：节流到每 20 秒最多一次（首次立即、其余尾随补发），
  // 避免连续写作时每次停顿都触发整树重渲染与侧栏 4 个接口重拉；卸载时若有待发通知立即补发。
  const onDiaryReadyRef = useRef(onDiaryReady);
  onDiaryReadyRef.current = onDiaryReady;
  const lastDiaryNotifyAtRef = useRef(0);
  const trailingDiaryNotifyRef = useRef<number | null>(null);
  const notifyDiaryChangedSoon = useCallback(() => {
    if (!onDiaryReadyRef.current) return;
    const elapsed = Date.now() - lastDiaryNotifyAtRef.current;
    if (elapsed >= AUTOSAVE_SHELL_NOTIFY_INTERVAL_MS) {
      lastDiaryNotifyAtRef.current = Date.now();
      onDiaryReadyRef.current();
      return;
    }
    if (trailingDiaryNotifyRef.current !== null) return;
    trailingDiaryNotifyRef.current = window.setTimeout(() => {
      trailingDiaryNotifyRef.current = null;
      lastDiaryNotifyAtRef.current = Date.now();
      onDiaryReadyRef.current?.();
    }, AUTOSAVE_SHELL_NOTIFY_INTERVAL_MS - elapsed);
  }, []);
  useEffect(
    () => () => {
      if (trailingDiaryNotifyRef.current !== null) {
        window.clearTimeout(trailingDiaryNotifyRef.current);
        trailingDiaryNotifyRef.current = null;
        onDiaryReadyRef.current?.();
      }
    },
    [],
  );
  const cached = useMemo(() => readLocal(cacheKey), [cacheKey]);
  const initial = cached?.body ?? '';
  const initialCells = useMemo(
    () => restoreCellsForBody(initial, cached?.cells, cacheKey),
    [initial, cached, cacheKey],
  );
  const [text, setText] = useState(initial);
  const [hadNonEmptyProse, setHadNonEmptyProse] = useState(() => initial.trim().length > 0);
  useEffect(() => {
    if (text.trim().length > 0 && !hadNonEmptyProse) {
      setHadNonEmptyProse(true);
    }
  }, [text, hadNonEmptyProse]);
  const [cells, setCells] = useState<ThinkingCell[]>(initialCells);
  const cellsRef = useRef<ThinkingCell[]>(initialCells);
  cellsRef.current = cells;
  const [editorViewMode, setEditorViewMode] = useState<EditorViewMode>(() => readStoredEditorViewMode());
  const [editorSyncMode, setEditorSyncMode] = useState<EditorSyncMode>(() => readStoredEditorSyncMode());
  const viewModeCapsule = useSlidingCapsule(editorViewMode);
  const syncModeCapsule = useSlidingCapsule(editorSyncMode);
  const [activeCellId, setActiveCellId] = useState<string | null>(initialCells[0]?.id ?? null);
  const [hoveredCellId, setHoveredCellId] = useState<string | null>(null);
  const [cellFocusRequest, setCellFocusRequest] = useState<CellFocusRequest | null>(null);
  const [cellScrollRequest, setCellScrollRequest] = useState<CellScrollRequest | null>(null);
  const focusNonceRef = useRef(0);
  const scrollNonceRef = useRef(0);
  const cellLocateCycleRef = useRef<{ cellId: string; index: number }>({ cellId: '', index: -1 });
  const [syncedCellTexts, setSyncedCellTexts] = useState<Record<string, string>>({});
  const editorViewModeRef = useRef<EditorViewMode>(editorViewMode);
  editorViewModeRef.current = editorViewMode;
  const [boardTitle, setBoardTitle] = useState(cached?.title ?? '未命名思考画板');
  const [boardMissing, setBoardMissing] = useState(false);
  const [mood, setMood] = useState<string | null>(cached?.mood ?? null);
  const [energy, setEnergy] = useState<string | null>(cached?.energy ?? null);
  const [statePickerOpen, setStatePickerOpen] = useState(false);
  const [saveState, setSaveState] = useState<SaveState>('loading');
  const [ready, setReady] = useState(false);
  const [conflict, setConflict] = useState<Draft | null>(null);
  const [merging, setMerging] = useState(false);
  const [online, setOnline] = useState(navigator.onLine);
  const [message, setMessage] = useState(initialMessage);
  useEffect(() => {
    if (initialMessage) {
      onConsumeFlashMessage?.();
    }
  }, [initialMessage, onConsumeFlashMessage]);
  const [validationShown, setValidationShown] = useState(false);
  const [jobSucceeded, setJobSucceeded] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [jobId, setJobId] = useState<string | null>(cached?.jobId ?? null);
  const [jobFailed, setJobFailed] = useState(false);
  const [composing, setComposing] = useState(false);
  const composingRef = useRef(false);
  const pendingPersistAfterCompositionRef = useRef(false);
  const preCompositionBodyRef = useRef<string | null>(null);
  const preCompositionCellsRef = useRef<ThinkingCell[] | null>(null);
  const preventBlurWhileComposing = useCallback((event: { preventDefault: () => void }) => {
    if (composingRef.current) {
      event.preventDefault();
    }
  }, []);
  const [undo, setUndo] = useState<{
    before: string;
    after: string;
    spans: AcceptedSpan[];
    beforeCells?: ThinkingCell[];
  } | null>(null);
  const [windowActive, setWindowActive] = useState(() => !document.hidden && document.hasFocus());
  const [reducedMotion, setReducedMotion] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches,
  );
  const [internalExpanded, setInternalExpanded] = useState(true);
  const podExpanded = onSetEditorExpanded ? editorExpanded : internalExpanded;
  const setPodExpanded = useCallback(
    (next: boolean) => {
      if (onSetEditorExpanded) onSetEditorExpanded(next);
      else setInternalExpanded(next);
    },
    [onSetEditorExpanded],
  );
  const togglePodExpanded = useCallback(() => {
    if (onToggleEditor) onToggleEditor();
    else setInternalExpanded((prev) => !prev);
  }, [onToggleEditor]);
  const [safeInsets, setSafeInsets] = useState<ViewportSafeInsets>({
    top: 76,
    right: 36,
    bottom: 108,
    left: 440,
  });
  const [dockFitNonce, setDockFitNonce] = useState(0);
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [focusEntry, setFocusEntry] = useState<{
    target: 'edit' | 'diverge' | 'none';
    nonce: number;
    divergeMode?: DivergeMode;
  }>({
    target: 'diverge',
    nonce: 0,
  });
  const candidateDraftsRef = useRef<Map<string, CardEditDraft>>(new Map());
  const [cursorMatchedNodeId, setCursorMatchedNodeId] = useState<string | null>(null);
  const [previewCkptId, setPreviewCkptId] = useState<string | null>(null);
  const [scrubCkptId, setScrubCkptId] = useState<string | null>(null);
  const [comparePair, setComparePair] = useState<{
    baseCkptId: string;
    targetCkptId: string;
  } | null>(null);
  const [diffFilter, setDiffFilter] = useState<BranchDiffFilter>('all');
  const [diffStepIdx, setDiffStepIdx] = useState(0);
  const [diffAutoFitNonce, setDiffAutoFitNonce] = useState(0);
  const [scrubAutoFitNonce, setScrubAutoFitNonce] = useState(0);
  const [scrubBarBottomPx, setScrubBarBottomPx] = useState<number | null>(null);
  const [diffAdoptedNotice, setDiffAdoptedNotice] = useState<string | null>(null);
  const cherryPickingRef = useRef(false);
  const [editorScrollTop, setEditorScrollTop] = useState(0);
  const [editorCaret, setEditorCaret] = useState(0);
  const [editorFocused, setEditorFocused] = useState(false);
  const [editorClientWidth, setEditorClientWidth] = useState<number | null>(null);
  const [freshInsertSpan, setFreshInsertSpan] = useState<{ start: number; end: number; ghostNodeId?: string } | null>(null);
  const [ghostFlight, setGhostFlight] = useState<GhostFlightState | null>(null);
  const [collapsingNodes, setCollapsingNodes] = useState<CollapsingNodePhantom[]>([]);
  const stageRef = useRef<HTMLDivElement>(null);
  const spotlightBackdropRef = useRef<HTMLDivElement>(null);
  const spotlightInnerRef = useRef<HTMLDivElement>(null);
  const syncSpotlightScroll = useCallback((el: HTMLTextAreaElement | null) => {
    const nextScrollTop = el ? el.scrollTop : 0;
    if (spotlightInnerRef.current) {
      spotlightInnerRef.current.style.transform = `translateY(${-nextScrollTop}px)`;
    }
    setEditorScrollTop((prev) => (prev === nextScrollTop ? prev : nextScrollTop));
  }, []);
  const podExpandedRef = useRef(podExpanded);
  podExpandedRef.current = podExpanded;
  const freshInsertTimerRef = useRef<number | null>(null);
  const collapseTimerRef = useRef<number | null>(null);
  const thinkingDiaryId = boardId ?? `diary-${date}`;
  // 触屏没有 Tab / Esc / ⌘↵，提示改为点击说明；快捷键本身仍可用于外接键盘。
  const touch = useTouchInput();
  const textarea = useRef<HTMLTextAreaElement>(null);
  const alive = useRef(true);
  const blocked = useRef(false);
  const current = useRef<LocalDraft>(
    cached ?? {
      body: initial,
      baseBody: initial,
      cells: initialCells,
      title: '未命名思考画板',
      baseTitle: '未命名思考画板',
      version: null,
      diaryId: boardId,
      spans: [],
      jobId: null,
      mood: null,
      energy: null,
    },
  );
  const requestCellFocus = useCallback((cellId: string, offset: number) => {
    focusNonceRef.current += 1;
    setActiveCellId(cellId);
    setCellFocusRequest({ cellId, offset, nonce: focusNonceRef.current });
  }, []);
  const applyCellsState = useCallback((nextCells: ThinkingCell[]) => {
    const safe = nextCells.length > 0 ? nextCells : [createThinkingCell('')];
    cellsRef.current = safe;
    current.current.cells = safe;
    setCells(safe);
    setActiveCellId((prev) => (prev && safe.some((c) => c.id === prev) ? prev : safe[0]!.id));
  }, []);
  const syncCellsFromBody = useCallback(
    (nextBody: string, preferredCells?: unknown) => {
      const nextCells = restoreCellsForBody(nextBody, preferredCells, cacheKey);
      applyCellsState(nextCells);
      return nextCells;
    },
    [applyCellsState, cacheKey],
  );
  const inFlight = useRef<Promise<void> | null>(null);
  const stateSyncRef = useRef<Promise<void> | null>(null);
  const stateDirtyRef = useRef(false);
  const mergeStartBody = useRef<string | null>(null);
  const persist = useCallback(() => {
    try { localStorage.setItem(cacheKey, JSON.stringify(current.current)); return true; }
    catch { setSaveState('storage-error'); return false; }
  }, [cacheKey]);
  const markEdited = useCallback(() => {
    recordLastEditedThinkingRoute(boardId ? `/write?board=${boardId}` : `/write?date=${date}`);
  }, [boardId, date]);
  const acceptServerDraft = useCallback((diaryId: string, server: Draft) => {
    const local = current.current;
    const dirty = local.body !== local.baseBody;
    local.diaryId = diaryId;
    // A diary may have been created elsewhere since this editor first read an empty day.
    if (dirty && local.body !== server.body && local.version !== server.draft_version && local.baseBody !== server.body) {
      blocked.current = true; setConflict(server); setSaveState('conflict');
    } else {
      if (!dirty) {
        local.body = server.body;
        setText(server.body);
        syncCellsFromBody(server.body, local.cells);
      }
      local.version = server.draft_version; local.baseBody = server.body;
      if (persist()) setSaveState(local.body === server.body ? 'saved' : 'dirty');
    }
  }, [persist, syncCellsFromBody]);

  const change = useCallback((value: string, spans?: AcceptedSpan[], nextCellsOverride?: ThinkingCell[]) => {
    const old = current.current.body;
    if (!spans) {
      // Preserve unchanged accepted text through a single editing operation.
      let start = 0;
      while (start < old.length && start < value.length && old[start] === value[start]) start++;
      let suffix = 0;
      while (suffix < old.length - start && suffix < value.length - start && old[old.length - 1 - suffix] === value[value.length - 1 - suffix]) suffix++;
      const end = old.length - suffix;
      const delta = value.length - old.length;
      // 与本次编辑重叠的补全不再整段丢弃：保留未被编辑的前后段并同步其文本
      //（服务端会校验 span.text 与正文一致），只让被编辑到的部分失去来源。
      spans = current.current.spans.flatMap(s => {
        if (s.end <= start) return [s];
        if (s.start >= end) return [{ ...s, start: s.start + delta, end: s.end + delta }];
        const parts: AcceptedSpan[] = [];
        if (s.start < start) parts.push({ ...s, end: start, text: s.text.slice(0, start - s.start) });
        if (s.end > end) parts.push({ ...s, start: end + delta, end: s.end + delta, text: s.text.slice(end - s.start) });
        return parts;
      });
    }
    const resolvedCells =
      nextCellsOverride && serializeCells(nextCellsOverride) === value
        ? nextCellsOverride
        : serializeCells(cellsRef.current) === value
          ? cellsRef.current
          : restoreCellsForBody(value, nextCellsOverride, cacheKey);
    current.current.body = value;
    current.current.cells = resolvedCells;
    current.current.spans = spans;
    if (resolvedCells !== cellsRef.current) {
      cellsRef.current = resolvedCells;
      setCells(resolvedCells);
      setActiveCellId((prev) =>
        prev && resolvedCells.some((c) => c.id === prev) ? prev : (resolvedCells[0]?.id ?? null),
      );
    }
    setText(value); setJobSucceeded(false); setValidationShown(false);
    if (!current.current.jobId) setMessage('');
    if (composingRef.current) {
      pendingPersistAfterCompositionRef.current = true;
      return;
    }
    markEdited();
    if (persist()) setSaveState(blocked.current ? 'conflict' : isApiAvailable() ? 'dirty' : 'offline');
  }, [persist, markEdited, cacheKey]);

  const handleBoardTitleChange = useCallback((nextTitle: string) => {
    current.current.title = nextTitle;
    setBoardTitle(nextTitle);
    markEdited();
    if (persist()) setSaveState(isApiAvailable() ? 'dirty' : 'offline');
  }, [persist, markEdited]);

  const updateDiaryState = useCallback((nextMood: string | null, nextEnergy: string | null) => {
    current.current.mood = nextMood;
    current.current.energy = nextEnergy;
    stateDirtyRef.current = true;
    setMood(nextMood);
    setEnergy(nextEnergy);
    markEdited();
    persist();
    if (!isApiAvailable()) return;
    const prevSync = stateSyncRef.current;
    const task = (async () => {
      if (prevSync) await prevSync.catch(() => {});
      while (inFlight.current) { await inFlight.current.catch(() => {}); }
      if (!alive.current) return;
      if (boardId) {
        try {
          await updateThinkingBoard(boardId, {
            mood: current.current.mood ?? null,
            energy: current.current.energy ?? null,
          });
          stateDirtyRef.current = false;
        } catch {
          // 状态保存失败不阻断正文写作，本地 localStorage 已保留
        }
        return;
      }
      let targetDiaryId = current.current.diaryId;
      if (!targetDiaryId) {
        try {
          const diary = await ensureDiary(date);
          if (!alive.current) return;
          if (diary.draft) acceptServerDraft(diary.id, diary.draft);
          else current.current.diaryId = diary.id;
          targetDiaryId = diary.id;
        } catch {
          return;
        }
      }
      if (!targetDiaryId) return;
      try {
        await saveDiaryState(targetDiaryId, {
          mood: current.current.mood ?? null,
          energy: current.current.energy ?? null,
        });
        stateDirtyRef.current = false;
      } catch {
        // 状态保存失败不阻断正文写作，本地 localStorage 已保留
      }
    })();
    stateSyncRef.current = task;
  }, [boardId, date, persist, markEdited, acceptServerDraft]);

  const [profileDrawerOpen, setProfileDrawerOpen] = useState(false);
  const [profileSummary, setProfileSummary] = useState({ profileEnabled: false, contextKbCount: 0 });
  const [attachDialogState, setAttachDialogState] = useState<{
    open: boolean;
    targetNode: ThinkingNode | null;
  }>({ open: false, targetNode: null });
  const [readerState, setReaderState] = useState<{
    docId: string | null;
    highlight: ReferenceHighlightSpan | null;
    parentNodeId: string | null;
  }>({ docId: null, highlight: null, parentNodeId: null });
  const [qaNodeId, setQaNodeId] = useState<string | null>(null);
  const [qaMessagesByNode, setQaMessagesByNode] = useState<Record<string, CardChatMessage[]>>({});
  const [qaStreamingNodeId, setQaStreamingNodeId] = useState<string | null>(null);
  const [railTopPx, setRailTopPx] = useState<number | null>(null);
  const [rightRailTab, setRightRailTab] = useState<'reader' | 'qa' | 'tour'>('reader');
  const [rightRailMode, setRightRailMode] = useState<'tabbed' | 'split'>('tabbed');
  const [measuredRightRailWidth, setMeasuredRightRailWidth] = useState<number | null>(null);
  const rightRailRef = useRef<HTMLDivElement | null>(null);
  const readerReturnFocusRef = useRef<HTMLElement | null>(null);
  const qaReturnFocusRef = useRef<HTMLElement | null>(null);
  const qaAbortRef = useRef<AbortController | null>(null);
  const qaSeqRef = useRef(0);
  const qaDiaryRef = useRef(thinkingDiaryId);
  const [synthesizing, setSynthesizing] = useState(false);
  const [boardIoBusy, setBoardIoBusy] = useState(false);
  const [seedingSampleBoard, setSeedingSampleBoard] = useState(false);
  const [mergingToDiary, setMergingToDiary] = useState(false);
  const [revisions, setRevisions] = useState<DiaryRevision[]>([]);
  const [revisionsOpen, setRevisionsOpen] = useState(false);
  const [expandedRevisionId, setExpandedRevisionId] = useState<string | null>(null);
  const [revisionBodies, setRevisionBodies] = useState<Record<string, string>>({});
  const [revisionLoadingId, setRevisionLoadingId] = useState<string | null>(null);
  const [revisionCopiedId, setRevisionCopiedId] = useState<string | null>(null);
  const handledAttachDocRef = useRef<string | null>(null);

  useEffect(() => {
    if (!isApiAvailable()) return;
    const controller = new AbortController();
    void Promise.all([
      fetchPersonalProfile(controller.signal),
      fetchKnowledgeDocuments(controller.signal, { countsOnly: true }),
    ])
      .then(([profile, kb]) => {
        if (controller.signal.aborted) return;
        setProfileSummary({
          profileEnabled: profile.configured && profile.enabled && Boolean(profile.compiled_preview),
          contextKbCount: kb.counts.context,
        });
      })
      .catch(() => {
        // 离线或尚未配置时不阻断写作
      });
    return () => controller.abort();
  }, []);

  const [layoutMode, setLayoutModeState] = useState<LayoutMode>(readStoredLayoutMode);
  const handleLayoutModeChange = useCallback((next: LayoutMode) => {
    setLayoutModeState(next);
    writeStoredLayoutMode(next);
  }, []);

  const thinking = useThinkingSession({
    diaryId: thinkingDiaryId,
    diaryDate: date,
    text,
    enabled: true,
    ready,
    composing,
    windowActive,
    mood,
    energy,
    manualMode: editorSyncMode === 'manual',
    layoutMode,
    activeCellId,
    cells,
    onRestoreBody: (restoredBody) => {
      if (current.current.body) {
        rememberCellLayoutSnapshot(cacheKey, current.current.body, cellsRef.current);
      }
      change(restoredBody, [], restoreCellsForBody(restoredBody, undefined, cacheKey));
    },
    onBoardTitleSuggested: (suggestedTitle) => {
      if (!boardId) return;
      const clean = suggestedTitle.trim();
      if (!clean || clean === DEFAULT_BOARD_TITLE) return;
      const localTitle = (current.current.title ?? '').trim();
      const baseTitle = (current.current.baseTitle ?? DEFAULT_BOARD_TITLE).trim();
      const stillUntitled =
        (localTitle === '' || localTitle === DEFAULT_BOARD_TITLE) &&
        (baseTitle === '' || baseTitle === DEFAULT_BOARD_TITLE);
      if (!stillUntitled) return;
      current.current.title = clean;
      current.current.baseTitle = clean;
      setBoardTitle(clean);
      persist();
      onDiaryReadyRef.current?.();
    },
  });

  // 同步「已推演思考格」文本快照（供手动运行模式与 [1•] 待同步标记使用），并仅在语义同步里程碑记录紧凑思考格切分索引
  useEffect(() => {
    if (!thinking.syncedBody.trim()) {
      setSyncedCellTexts({});
      return;
    }
    if (thinking.syncedBody === current.current.body) {
      rememberCellLayoutSnapshot(cacheKey, current.current.body, cellsRef.current);
      const next: Record<string, string> = {};
      for (const cell of cellsRef.current) {
        if (cell.text.trim()) next[cell.id] = cell.text;
      }
      setSyncedCellTexts(next);
    }
  }, [thinking.syncedBody, thinking.activeCkptId, cacheKey]);

  const lastCompositionEndAtRef = useRef(0);
  const handleCompositionStart = useCallback(() => {
    if (!composingRef.current) {
      preCompositionBodyRef.current = current.current.body;
      preCompositionCellsRef.current = cellsRef.current.map((c) => ({ ...c }));
    }
    composingRef.current = true;
    setComposing(true);
  }, []);

  const handleCompositionEnd = useCallback(() => {
    composingRef.current = false;
    lastCompositionEndAtRef.current = readImeTimestamp();
    setComposing(false);
    setMessage((prev) => (prev === IME_SWITCH_NOTICE ? '' : prev));
    const prevBody = preCompositionBodyRef.current;
    const prevCells = preCompositionCellsRef.current;
    preCompositionBodyRef.current = null;
    preCompositionCellsRef.current = null;
    if (!pendingPersistAfterCompositionRef.current) return;
    pendingPersistAfterCompositionRef.current = false;
    const nextBody = current.current.body;
    if (prevBody !== null && nextBody !== prevBody) {
      if (editorViewModeRef.current === 'cells' && prevCells) {
        const nextCells = cellsRef.current;
        const prevSpans = computeCellSpans(prevCells);
        const nextSpans = computeCellSpans(nextCells);
        if (nextBody.trim()) {
          const editedCell = nextCells.find((cell) => {
            const prevCell = prevCells.find((p) => p.id === cell.id);
            return prevCell && prevCell.text !== cell.text;
          });
          if (editedCell) {
            const prevCell = prevCells.find((p) => p.id === editedCell.id)!;
            if (!editedCell.text.trim()) {
              thinking.applyCellPruneLocal({
                prevSpans,
                nextSpans,
                nextBody,
                changedCellId: editedCell.id,
                action: 'clear',
                prevBody,
              });
            } else if (detectTextDeletion(prevCell.text, editedCell.text).hasRemovalOrEdit) {
              thinking.applyCellPruneLocal({
                prevSpans,
                nextSpans,
                nextBody,
                changedCellId: editedCell.id,
                action: 'replace',
                prevBody,
              });
            } else {
              thinking.shiftEvidenceForCellEditLocal({
                prevSpans,
                nextSpans,
                nextBody,
              });
            }
          } else {
            thinking.reanchorEvidenceForFullTextLocal({ prevBody, nextBody });
          }
        }
      } else if (nextBody.trim()) {
        thinking.reanchorEvidenceForFullTextLocal({ prevBody, nextBody });
      }
      markEdited();
      if (persist()) setSaveState(blocked.current ? 'conflict' : isApiAvailable() ? 'dirty' : 'offline');
    }
  }, [thinking, markEdited, persist]);

  const handleToggleViewMode = useCallback((mode: EditorViewMode) => {
    if (mode === editorViewModeRef.current) return;
    if (composingRef.current) {
      setMessage(IME_SWITCH_NOTICE);
      return;
    }
    saveStoredEditorViewMode(mode);
    setEditorViewMode(mode);
    if (mode === 'full') {
      setEditorScrollTop(0);
    }
    playUiSound('pill');
    if (mode === 'cells') {
      syncCellsFromBody(current.current.body, current.current.cells);
    }
  }, [syncCellsFromBody]);

  const handleToggleSyncMode = useCallback((mode: EditorSyncMode) => {
    setEditorSyncMode((prev) => {
      if (prev === mode) return prev;
      saveStoredEditorSyncMode(mode);
      playUiSound('pill');
      return mode;
    });
  }, []);

  useEffect(() => {
    const updateActive = () => setWindowActive(!document.hidden && document.hasFocus());
    updateActive();
    document.addEventListener('visibilitychange', updateActive);
    window.addEventListener('focus', updateActive);
    window.addEventListener('blur', updateActive);
    const media = window.matchMedia('(prefers-reduced-motion: reduce)');
    const onMotion = () => setReducedMotion(media.matches);
    media.addEventListener('change', onMotion);
    return () => {
      document.removeEventListener('visibilitychange', updateActive);
      window.removeEventListener('focus', updateActive);
      window.removeEventListener('blur', updateActive);
      media.removeEventListener('change', onMotion);
      if (freshInsertTimerRef.current !== null) {
        window.clearTimeout(freshInsertTimerRef.current);
      }
      if (collapseTimerRef.current !== null) {
        window.clearTimeout(collapseTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        isImeKeyEvent(event, {
          composing: composingRef.current || composing,
          lastCompositionEndAt: lastCompositionEndAtRef.current,
        }) ||
        event.repeat
      ) {
        return;
      }
      if (document.querySelector('dialog[open], [role="dialog"]')) return;
      if (isPrimaryModifierKey(event) && event.shiftKey && event.key.toLowerCase() === 's') {
        event.preventDefault();
        void thinking.saveCheckpointNow();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [composing, thinking]);

  const syncCursorToGraph = useCallback(() => {
    const el = textarea.current;
    const body = current.current.body;
    if (!el) {
      setCursorMatchedNodeId(null);
      return;
    }
    const selStart = el.selectionStart ?? 0;
    setEditorCaret(selStart);
    if (!body || !thinking.graph.nodes.length) {
      setCursorMatchedNodeId(null);
      return;
    }
    const cpOffset = utf16OffsetToCodePoint(body, selStart);
    let matched: string | null = null;
    let bestSpanLen = Number.POSITIVE_INFINITY;
    for (const node of thinking.graph.nodes) {
      if (node.kind === 'ghost_question' || !node.evidence || node.evidence.source_type === 'inbox_doc') {
        continue;
      }
      const spanLen = node.evidence.end - node.evidence.start;
      if (
        cpOffset >= node.evidence.start &&
        cpOffset <= node.evidence.end &&
        spanLen < bestSpanLen &&
        verifyCodePointEvidence(body, node.evidence) !== null
      ) {
        matched = node.id;
        bestSpanLen = spanLen;
      }
    }
    setCursorMatchedNodeId(matched);
  }, [thinking.graph.nodes]);

  const handleSelectGraphNode = useCallback((node: ThinkingNode) => {
    setSelectedNodeId(node.id);
    if (node.kind === 'ghost_question') return;
    if (isNonBodyOriginNode(node) || Boolean(thinking.focusedNodeId)) {
      // 用户主动最小化写作舱全屏审图时，普通点选或方向键游走绝不强行弹开左侧面板；
      // 展开状态下同步切换左侧聚焦卡片供即时编辑，但保持画布 DOM 焦点以兼容方向键空间游走。
      if (!podExpandedRef.current) return;
      setFocusEntry((prev) => ({ target: 'none', nonce: prev.nonce }));
      thinking.setFocusedNodeId(node.id);
      return;
    }
    if (!podExpandedRef.current) return;

    if (editorViewModeRef.current === 'cells') {
      const spans = computeCellSpans(cellsRef.current);
      const { cellIdByNodeId: liveCellMap } = buildCellNodeIndex(
        thinking.graph,
        spans,
        thinking.cellOwnerMap,
      );
      const targetCellId = liveCellMap.get(node.id);
      if (targetCellId) {
        const targetSpan = spans.find((s) => s.id === targetCellId);
        const localSlice =
          targetSpan && node.evidence && node.evidence.source_type !== 'inbox_doc'
            ? mapGlobalCpSpanToCellUtf16(targetSpan, node.evidence.start, node.evidence.end)
            : null;
        scrollNonceRef.current += 1;
        setCellScrollRequest({
          cellId: targetCellId,
          localUtf16Offset: localSlice?.start,
          nonce: scrollNonceRef.current,
        });
      }
      return;
    }

    if (!node.evidence) return;
    const verified = verifyCodePointEvidence(current.current.body, node.evidence);
    if (!verified) return;
    requestAnimationFrame(() => {
      const el = textarea.current;
      if (!el) return;
      const markEl = el.parentElement?.querySelector<HTMLElement>('.editor-spotlight-mark');
      let targetTop: number;
      if (markEl) {
        targetTop = Math.max(0, markEl.offsetTop - el.clientHeight * 0.35);
      } else {
        const body = current.current.body;
        let newlineCount = 0;
        for (let i = 0; i < verified.utf16Start; i += 1) {
          if (body.charCodeAt(i) === 10) newlineCount += 1;
        }
        targetTop = Math.max(0, newlineCount * 28 - el.clientHeight * 0.35);
      }
      el.scrollTo({
        top: targetTop,
        behavior: reducedMotion ? 'instant' : 'smooth',
      });
    });
  }, [reducedMotion, thinking]);

  const handleEditGraphNode = useCallback((node: ThinkingNode) => {
    if (node.kind === 'ghost_question') return;
    setSelectedNodeId(node.id);
    setFocusEntry((prev) => ({ target: 'edit', nonce: prev.nonce + 1 }));
    thinking.setFocusedNodeId(node.id);
    if (!podExpandedRef.current) {
      setPodExpanded(true);
    }
  }, [thinking, setPodExpanded]);

  const flashEditorSpan = useCallback((start: number, end: number, ghostNodeId?: string) => {
    setFreshInsertSpan({ start, end, ghostNodeId });
    if (freshInsertTimerRef.current !== null) {
      window.clearTimeout(freshInsertTimerRef.current);
    }
    freshInsertTimerRef.current = window.setTimeout(() => {
      setFreshInsertSpan(null);
      freshInsertTimerRef.current = null;
    }, 620);
  }, []);

  const commitGhostInsert = useCallback((nodeId: string, skeleton: string, insertAt: number) => {
    if (composing) return;
    const before = current.current.body;
    const beforeCells = cellsRef.current.map((c) => ({ ...c }));
    const priorSpans = [...current.current.spans];

    if (editorViewModeRef.current === 'cells') {
      const resolvedExisting = resolveGhostPromptInBody(before, {
        label: '',
        insert_skeleton: skeleton,
      });
      const plan = planGhostInsertionInCells(
        beforeCells,
        skeleton,
        resolvedExisting.seeded ? resolvedExisting.utf16LineStart : -1,
        resolvedExisting.seeded ? resolvedExisting.utf16LineEnd : -1,
      );
      const after = serializeCells(plan.cells);
      const safeAt = Math.max(0, Math.min(before.length, plan.utf16LineStart));
      const delta = after.length - before.length;
      const shifted =
        delta === 0
          ? priorSpans
          : priorSpans.map((span) =>
              span.start >= safeAt
                ? { ...span, start: span.start + delta, end: span.end + delta }
                : span,
            );
      applyCellsState(plan.cells);
      change(after, shifted, plan.cells);
      setUndo({ before, after, spans: priorSpans, beforeCells });
      setSelectedNodeId(nodeId);
      setActiveCellId(plan.cellId);
      setEditorCaret(plan.utf16LineEnd);
      setEditorFocused(true);
      flashEditorSpan(plan.utf16LineStart, plan.utf16LineEnd, nodeId);
      requestCellFocus(plan.cellId, plan.focusUtf16Offset);
      return;
    }

    const safeAt = Math.max(0, Math.min(before.length, insertAt));
    const needsLeadNewline = safeAt > 0 && before[safeAt - 1] !== '\n';
    const needsTrailNewline = safeAt < before.length && before[safeAt] !== '\n';
    const lead = needsLeadNewline ? '\n' : '';
    const trail = needsTrailNewline ? '\n' : '';
    const insertion = `${lead}${skeleton}${trail}`;
    const after = before.slice(0, safeAt) + insertion + before.slice(safeAt);
    const delta = insertion.length;
    const shifted = priorSpans.map((span) =>
      span.start >= safeAt
        ? { ...span, start: span.start + delta, end: span.end + delta }
        : span,
    );
    const skeletonUtf16Start = safeAt + lead.length;
    const skeletonUtf16End = skeletonUtf16Start + skeleton.length;
    change(after, shifted);
    // 形态 A：点击盲点卡仅将干净续写引导句种入草稿，保留画布虚线盲点卡处于「已在左侧待答」状态；
    // 待用户在冒号后写出实质回答并停笔后，由流式引擎原地转正为实线子议题并长出回答子卡片。
    setUndo({ before, after, spans: priorSpans, beforeCells });
    setSelectedNodeId(nodeId);
    setEditorCaret(skeletonUtf16End);
    setEditorFocused(true);
    flashEditorSpan(skeletonUtf16Start, skeletonUtf16End, nodeId);
    requestAnimationFrame(() => {
      textarea.current?.focus();
      textarea.current?.setSelectionRange(skeletonUtf16End, skeletonUtf16End);
      setEditorCaret(skeletonUtf16End);
    });
  }, [composing, change, flashEditorSpan, applyCellsState, requestCellFocus]);

  const handleAcceptGhost = useCallback((node: ThinkingNode, fromRect: DOMRect) => {
    if (composing || scrubCkptId || comparePair) return;
    const wasHiddenTextarea = !podExpandedRef.current || Boolean(thinking.focusedNodeId);
    if (thinking.focusedNodeId) {
      thinking.setFocusedNodeId(null);
    }

    const focusExistingSeededLine = (lineStart: number, lineEnd: number) => {
      setSelectedNodeId(node.id);
      setEditorCaret(lineEnd);
      setEditorFocused(true);
      flashEditorSpan(lineStart, lineEnd, node.id);
      if (editorViewModeRef.current === 'cells') {
        const spansNow = computeCellSpans(cellsRef.current);
        const hitSpan = findCellSpanForUtf16Offset(spansNow, lineStart);
        if (hitSpan) {
          requestCellFocus(hitSpan.id, Math.max(0, lineEnd - hitSpan.utf16Start));
          return;
        }
      }
      const el = textarea.current;
      if (!el) return;
      const beforeLines = current.current.body.slice(0, lineStart).split('\n').length - 1;
      const lineHeight = parseFloat(window.getComputedStyle(el).lineHeight) || 28;
      const targetTop = Math.max(0, beforeLines * lineHeight - el.clientHeight * 0.35);
      el.scrollTo({
        top: targetTop,
        behavior: reducedMotion ? 'instant' : 'smooth',
      });
      el.focus();
      el.setSelectionRange(lineEnd, lineEnd);
    };

    const launch = () => {
      const bodyNow = current.current.body;
      const resolved = resolveGhostPromptInBody(bodyNow, node);
      if (resolved.seeded) {
        focusExistingSeededLine(resolved.utf16LineStart, resolved.utf16LineEnd);
        return;
      }
      const skeleton = resolved.skeletonPrefix;
      const el = textarea.current;
      let insertAt = bodyNow.length;
      let targetCellId: string | null = null;
      if (editorViewModeRef.current === 'cells') {
        const plan = planGhostInsertionInCells(cellsRef.current, skeleton, -1, -1);
        targetCellId = plan.cellId;
        insertAt = plan.utf16LineStart;
      } else if (!wasHiddenTextarea && el) {
        const rawCaret = el.selectionStart ?? bodyNow.length;
        if (rawCaret < bodyNow.length && bodyNow[rawCaret] !== '\n') {
          const nextNl = bodyNow.indexOf('\n', rawCaret);
          insertAt = nextNl >= 0 ? nextNl : bodyNow.length;
        } else {
          insertAt = rawCaret;
        }
      }
      playUiSound('pin_adopt');
      if (reducedMotion || !el) {
        commitGhostInsert(node.id, skeleton, insertAt);
        return;
      }
      const isTargetPrimaryCell = cellsRef.current[0]?.id === targetCellId;
      const targetCellEl =
        editorViewModeRef.current === 'cells' && targetCellId && !isTargetPrimaryCell
          ? (document.getElementById(`diary-cell-${targetCellId}`) as HTMLTextAreaElement | null)
          : null;
      const measureEl = targetCellEl ?? el;
      const targetPt = measureTextareaCaretPoint(
        measureEl,
        targetCellEl ? 0 : Math.min(measureEl.value.length, insertAt),
      );
      setGhostFlight({
        id: node.id,
        label: node.label,
        skeleton,
        insertAt,
        targetCellId,
        from: { x: fromRect.left, y: fromRect.top },
        to: targetPt,
      });
    };

    // 悬浮写作舱最小化或刚从节点聚焦面板切回草稿时，等待下一帧完成布局再定位光标并飞入
    if (wasHiddenTextarea) {
      if (!podExpandedRef.current) setPodExpanded(true);
      requestAnimationFrame(() => requestAnimationFrame(launch));
      return;
    }
    launch();
  }, [composing, scrubCkptId, comparePair, reducedMotion, commitGhostInsert, flashEditorSpan, thinking, setPodExpanded, requestCellFocus]);

  const scrubCkpt = useMemo(
    () =>
      scrubCkptId
        ? (thinking.checkpoints.find((c) => c.ckpt_id === scrubCkptId) ?? null)
        : null,
    [scrubCkptId, thinking.checkpoints],
  );

  const resolveCompareEndpointGraph = useCallback(
    (endpointId: string) => {
      if (endpointId === 'HEAD' || endpointId === thinking.activeCkptId) {
        return thinking.graph;
      }
      const found = thinking.checkpoints.find((c) => c.ckpt_id === endpointId);
      if (found && !found.summary_only) {
        return found.graph;
      }
      return null;
    },
    [thinking.activeCkptId, thinking.graph, thinking.checkpoints],
  );

  const branchDiffState = useMemo(() => {
    if (!comparePair) return null;
    const baseGraph = resolveCompareEndpointGraph(comparePair.baseCkptId);
    const targetGraph = resolveCompareEndpointGraph(comparePair.targetCkptId);
    if (!baseGraph || !targetGraph) {
      return {
        loading: true as const,
        result: null,
      };
    }
    return {
      loading: false as const,
      result: computeCheckpointGraphDiff(baseGraph, targetGraph),
    };
  }, [comparePair, resolveCompareEndpointGraph]);

  const branchDiffResult = branchDiffState?.result ?? null;

  const isComparingBranches = Boolean(comparePair);
  const isEditorReadOnly = Boolean(scrubCkpt) || isComparingBranches;
  const editorGraph =
    scrubCkpt && !scrubCkpt.summary_only ? scrubCkpt.graph : thinking.graph;
  const displayedGraph =
    scrubCkpt && !scrubCkpt.summary_only
      ? scrubCkpt.graph
      : branchDiffResult
        ? branchDiffResult.mergedGraph
        : thinking.graph;
  const displayedText = scrubCkpt && !scrubCkpt.summary_only ? scrubCkpt.diary_body_snapshot : text;

  useEffect(() => {
    const targetId = scrubCkptId ?? previewCkptId;
    if (targetId) {
      void thinking.ensureCheckpointHydrated(targetId);
    }
  }, [scrubCkptId, previewCkptId, thinking.ensureCheckpointHydrated]);

  useEffect(() => {
    if (!comparePair) return;
    if (comparePair.baseCkptId !== 'HEAD' && comparePair.baseCkptId !== thinking.activeCkptId) {
      void thinking.ensureCheckpointHydrated(comparePair.baseCkptId);
    }
    if (comparePair.targetCkptId !== 'HEAD' && comparePair.targetCkptId !== thinking.activeCkptId) {
      void thinking.ensureCheckpointHydrated(comparePair.targetCkptId);
    }
  }, [comparePair, thinking.activeCkptId, thinking.ensureCheckpointHydrated]);

  useEffect(() => {
    if (!branchDiffResult || diffFilter === 'all') return;
    if (branchDiffResult.counts[diffFilter] === 0) {
      setDiffFilter('all');
      setDiffStepIdx(0);
    }
  }, [branchDiffResult, diffFilter]);

  useEffect(() => {
    if (!comparePair) {
      setDiffAdoptedNotice(null);
    }
  }, [comparePair]);

  const prevDiffReadyKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (!comparePair || !branchDiffResult) {
      prevDiffReadyKeyRef.current = null;
      return;
    }
    const pairKey = `${comparePair.baseCkptId}->${comparePair.targetCkptId}`;
    if (prevDiffReadyKeyRef.current === pairKey) return;
    prevDiffReadyKeyRef.current = pairKey;
    setDiffAutoFitNonce((v) => v + 1);
    const firstDiffId = branchDiffResult.orderedDiffNodeIds[0];
    if (firstDiffId) {
      setSelectedNodeId(firstDiffId);
    }
  }, [comparePair, branchDiffResult]);

  useEscapeLayer(Boolean(comparePair), () => {
    setComparePair(null);
  });

  useEffect(() => {
    setScrubCkptId(null);
    setPreviewCkptId(null);
    setComparePair(null);
  }, [date, boardId]);

  // 支持从 ⌘K 全局命令面板带 ?focus_node=<id> 跨画板精准直达目标语义卡片（自动展开被折叠祖先并平滑推进镜头）
  useEffect(() => {
    if (!focusNodeId || thinking.graph.nodes.length === 0) return;
    const target = thinking.graph.nodes.find((n) => n.id === focusNodeId);
    if (!target) return;
    const toUnfold = collectCollapsedAncestorsToUnfold(
      thinking.graph,
      focusNodeId,
      thinking.collapsedNodeIds,
    );
    if (toUnfold.length > 0) {
      const nextCollapsed = new Set(thinking.collapsedNodeIds);
      for (const ancId of toUnfold) nextCollapsed.delete(ancId);
      thinking.setBatchCollapsedNodes(nextCollapsed);
    }
    setSelectedNodeId(target.id);
    const timer = window.setTimeout(() => {
      thinking.requestNodeFocus(target.id);
    }, 64);
    onConsumeFocusNode?.();
    return () => window.clearTimeout(timer);
  }, [
    focusNodeId,
    thinking.graph,
    thinking.collapsedNodeIds,
    thinking.setBatchCollapsedNodes,
    thinking.requestNodeFocus,
    onConsumeFocusNode,
  ]);

  // 切换日记或画板时清理临时会话态纯对话记录，防止跨画板串话
  useEffect(() => {
    if (qaDiaryRef.current !== thinkingDiaryId) {
      qaDiaryRef.current = thinkingDiaryId;
      qaAbortRef.current?.abort();
      qaAbortRef.current = null;
      setQaNodeId(null);
      setQaMessagesByNode({});
      setQaStreamingNodeId(null);
    }
  }, [thinkingDiaryId]);

  useEffect(() => {
    return () => {
      qaAbortRef.current?.abort();
      qaAbortRef.current = null;
    };
  }, []);

  // 动态测量 .tg-top-chrome（含顶栏、错误条与检查点时间轴）的真实渲染底边，确保右侧导读与提问轨道始终留出 10px 安全间隙，绝不压住检查点栏
  useLayoutEffect(() => {
    const stageEl = stageRef.current;
    if (!stageEl) return;
    const chromeEl = stageEl.querySelector<HTMLElement>('.tg-top-chrome');
    if (!chromeEl) {
      setRailTopPx(null);
      return;
    }
    const measure = () => {
      const stageRect = stageEl.getBoundingClientRect();
      const chromeRect = chromeEl.getBoundingClientRect();
      if (chromeRect.height <= 0) return;
      const nextTop = Math.max(56, Math.ceil(chromeRect.bottom - stageRect.top + 10));
      setRailTopPx((prev) => (prev === nextTop ? prev : nextTop));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(chromeEl);
    ro.observe(stageEl);
    window.addEventListener('resize', measure);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [thinking.checkpoints.length, thinking.telemetry.errorMessage, comparePair]);

  useEffect(() => {
    if (comparePair && railTopPx !== null) {
      setDiffAutoFitNonce((v) => v + 1);
    }
  }, [comparePair, railTopPx]);

  useLayoutEffect(() => {
    if (!scrubCkptId) {
      setScrubBarBottomPx(null);
      return;
    }
    const stageEl = stageRef.current;
    if (!stageEl) return;
    let ro: ResizeObserver | null = null;
    let observedBar: HTMLElement | null = null;
    const measure = () => {
      const barEl = stageEl.querySelector<HTMLElement>('.tg-scrub-live-bar');
      if (!barEl) return;
      if (observedBar !== barEl && typeof ResizeObserver !== 'undefined') {
        ro?.disconnect();
        observedBar = barEl;
        ro = new ResizeObserver(measure);
        ro.observe(barEl);
      }
      const stageRect = stageEl.getBoundingClientRect();
      const barRect = barEl.getBoundingClientRect();
      if (barRect.height <= 0) return;
      const nextBottom = Math.ceil(barRect.bottom - stageRect.top);
      setScrubBarBottomPx((prev) => (prev === nextBottom ? prev : nextBottom));
    };
    measure();
    const rafId = window.requestAnimationFrame(measure);
    window.addEventListener('resize', measure);
    return () => {
      window.cancelAnimationFrame(rafId);
      ro?.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [scrubCkptId]);

  const hydratedScrubCkptId =
    scrubCkpt && !scrubCkpt.summary_only ? scrubCkpt.ckpt_id : null;
  useEffect(() => {
    if (!hydratedScrubCkptId) return;
    setScrubAutoFitNonce((v) => v + 1);
  }, [hydratedScrubCkptId, scrubBarBottomPx]);

  const handleEnsureNodesVisible = useCallback(
    (nodeIds: string[]) => {
      const collapsed = thinking.collapsedNodeIds;
      if (collapsed.size === 0 || nodeIds.length === 0) return;
      const byId = new Map(thinking.graph.nodes.map((n) => [n.id, n]));
      const toExpand = new Set<string>();
      for (const nid of nodeIds) {
        const seen = new Set<string>([nid]);
        let cursor = byId.get(nid)?.parent_id ?? null;
        while (cursor && !seen.has(cursor)) {
          seen.add(cursor);
          if (collapsed.has(cursor)) {
            toExpand.add(cursor);
          }
          cursor = byId.get(cursor)?.parent_id ?? null;
        }
      }
      for (const ancId of toExpand) {
        thinking.toggleCollapseNode(ancId);
      }
    },
    [thinking.collapsedNodeIds, thinking.graph.nodes, thinking.toggleCollapseNode],
  );

  const tour = useThinkingTour({
    diaryId: thinkingDiaryId,
    body: displayedText,
    graph: displayedGraph,
    windowActive,
    onEnsureNodesVisible: handleEnsureNodesVisible,
  });

  const tourHighlightedSet = useMemo<ReadonlySet<string>>(
    () => new Set(tour.highlightedNodeIds),
    [tour.highlightedNodeIds],
  );

  const qaNode = useMemo<ThinkingNode | null>(
    () => (qaNodeId ? (displayedGraph.nodes.find((n) => n.id === qaNodeId) ?? null) : null),
    [qaNodeId, displayedGraph.nodes],
  );

  const handleOpenAskNode = useCallback((node: ThinkingNode) => {
    qaReturnFocusRef.current = captureActiveTriggerElement();
    setSelectedNodeId(node.id);
    setReaderState({ docId: null, highlight: null, parentNodeId: null });
    setRightRailTab('qa');
    setQaNodeId(node.id);
  }, []);

  const handleOpenAskNodeById = useCallback(
    (nodeId: string) => {
      const target = displayedGraph.nodes.find((n) => n.id === nodeId);
      if (!target) return;
      handleOpenAskNode(target);
      thinking.requestNodeFocus(nodeId);
    },
    [displayedGraph.nodes, handleOpenAskNode, thinking],
  );

  const handleStopQaStreaming = useCallback(() => {
    qaSeqRef.current += 1;
    qaAbortRef.current?.abort();
    qaAbortRef.current = null;
    setQaStreamingNodeId(null);
    if (!qaNodeId) return;
    setQaMessagesByNode((prev) => {
      const list = prev[qaNodeId];
      if (!list) return prev;
      return {
        ...prev,
        [qaNodeId]: list.map((msg) => (msg.streaming ? { ...msg, streaming: false } : msg)),
      };
    });
  }, [qaNodeId]);

  const handleSendQaQuestion = useCallback(
    (question: string, engineTier: EngineTier) => {
      if (!qaNode) return;
      const targetId = qaNode.id;
      const cleanQuestion = truncateCodePoints(question.trim(), CARD_CHAT_MAX_QUESTION_CHARS).trim();
      if (!cleanQuestion) return;

      qaAbortRef.current?.abort();
      const nextSeq = qaSeqRef.current + 1;
      qaSeqRef.current = nextSeq;
      const controller = new AbortController();
      qaAbortRef.current = controller;

      const existingHistory = (qaMessagesByNode[targetId] ?? [])
        .filter((m) => !m.error && m.content.trim().length > 0)
        .slice(-CARD_CHAT_MAX_HISTORY_TURNS)
        .map((m) => ({
          role: m.role,
          content: truncateCodePoints(m.content.trim(), CARD_CHAT_MAX_TURN_CHARS),
        }))
        .filter((m) => m.content.length > 0);

      const userMsgId = `q_${nextSeq}_u`;
      const assistantMsgId = `q_${nextSeq}_a`;
      setQaStreamingNodeId(targetId);
      setQaMessagesByNode((prev) => {
        const currentList = prev[targetId] ?? [];
        return {
          ...prev,
          [targetId]: [
            ...currentList,
            { id: userMsgId, role: 'user', content: cleanQuestion },
            {
              id: assistantMsgId,
              role: 'assistant',
              content: '',
              streaming: true,
              meta: {
                tierUsed: engineTier === 'deep_api' ? 'deep_api' : 'local',
                fallback: false,
                chunkHits: 0,
                tokPerSec: null,
              },
            },
          ],
        };
      });

      const patchAssistant = (updater: (msg: CardChatMessage) => CardChatMessage) => {
        setQaMessagesByNode((prev) => {
          const list = prev[targetId];
          if (!list) return prev;
          return {
            ...prev,
            [targetId]: list.map((m) => (m.id === assistantMsgId ? updater(m) : m)),
          };
        });
      };

      void streamCardChat(
        {
          diary_id: thinkingDiaryId,
          target_node_id: targetId,
          question: cleanQuestion,
          body: displayedText,
          graph: {
            nodes: displayedGraph.nodes.map((n) => ({
              id: n.id,
              kind: n.kind,
              label: n.label,
              parent_id: n.parent_id,
              evidence: n.evidence,
              insert_skeleton: n.insert_skeleton,
              pinned: n.pinned,
              x: n.x,
              y: n.y,
              origin: n.origin,
              stage: n.stage,
              collapsed: n.collapsed,
              note: n.note,
              ai_review: n.ai_review,
              latex: n.latex,
              ref_doc_ids: n.ref_doc_ids,
              personal_eligible: n.personal_eligible,
            })),
            edges: displayedGraph.edges.map((e) => ({
              id: e.id,
              from: e.from,
              to: e.to,
              relation: e.relation,
              edge_kind: e.edge_kind,
            })),
          },
          history: existingHistory,
          engine_tier: engineTier,
          seq: nextSeq,
        },
        {
          onMeta: (payload) => {
            if (qaSeqRef.current !== nextSeq) return;
            patchAssistant((m) => ({
              ...m,
              meta: {
                tierUsed: payload.tier_used,
                fallback: payload.fallback,
                chunkHits: payload.chunk_hits,
                citations: payload.citations,
                tokPerSec: m.meta?.tokPerSec ?? null,
              },
            }));
          },
          onDelta: (payload) => {
            if (qaSeqRef.current !== nextSeq) return;
            patchAssistant((m) => ({
              ...m,
              content: m.content + payload.delta,
              meta: m.meta
                ? { ...m.meta, tokPerSec: payload.tok_per_sec || m.meta.tokPerSec }
                : undefined,
            }));
          },
          onError: (payload) => {
            if (qaSeqRef.current !== nextSeq) return;
            patchAssistant((m) => ({
              ...m,
              content: m.content || payload.message,
              streaming: false,
              error: true,
            }));
          },
          onDone: (payload) => {
            if (qaSeqRef.current !== nextSeq) return;
            patchAssistant((m) => ({
              ...m,
              streaming: false,
              meta: m.meta
                ? {
                    ...m.meta,
                    tierUsed: payload.tier_used ?? m.meta.tierUsed,
                    fallback: payload.fallback ?? m.meta.fallback,
                    tokPerSec: payload.tok_per_sec ?? m.meta.tokPerSec,
                  }
                : undefined,
            }));
            setQaStreamingNodeId((cur) => (cur === targetId ? null : cur));
          },
        },
        controller.signal,
      )
        .catch((err: unknown) => {
          if (controller.signal.aborted || qaSeqRef.current !== nextSeq) return;
          patchAssistant((m) => ({
            ...m,
            content: m.content || (err instanceof Error ? err.message : '卡片问答请求失败'),
            streaming: false,
            error: true,
          }));
          setQaStreamingNodeId((cur) => (cur === targetId ? null : cur));
        })
        .finally(() => {
          if (qaAbortRef.current === controller) {
            qaAbortRef.current = null;
          }
        });
    },
    [qaNode, qaMessagesByNode, thinkingDiaryId, displayedText, displayedGraph],
  );

  const handleClearQaHistory = useCallback(() => {
    if (!qaNodeId || qaStreamingNodeId === qaNodeId) return;
    setQaMessagesByNode((prev) => {
      if (!prev[qaNodeId]) return prev;
      const next = { ...prev };
      delete next[qaNodeId];
      return next;
    });
  }, [qaNodeId, qaStreamingNodeId]);

  const freshGhostNodeId = !isEditorReadOnly ? (freshInsertSpan?.ghostNodeId ?? null) : null;
  const ghostSlots = useMemo(
    () =>
      resolveGhostInputSlots(displayedText, editorGraph.nodes, {
        caretUtf16: isEditorReadOnly ? null : editorCaret,
        editorFocused: !isEditorReadOnly && editorFocused,
        freshGhostNodeId,
      }),
    [displayedText, editorGraph.nodes, isEditorReadOnly, editorCaret, editorFocused, freshGhostNodeId],
  );

  const activeSpotlight = useMemo<EditorSpotlightSpan | null>(() => {
    if (!isEditorReadOnly && freshInsertSpan && freshInsertSpan.end <= displayedText.length) {
      if (
        freshInsertSpan.ghostNodeId
        && ghostSlots.some((slot) => slot.nodeId === freshInsertSpan.ghostNodeId)
      ) {
        return null;
      }
      return { start: freshInsertSpan.start, end: freshInsertSpan.end, fresh: true };
    }
    const focusNodeId = hoveredNodeId ?? selectedNodeId;
    if (!focusNodeId) return null;
    const target = editorGraph.nodes.find((n) => n.id === focusNodeId);
    if (!target?.evidence) return null;
    const verified = verifyCodePointEvidence(displayedText, target.evidence);
    if (!verified) return null;
    return { start: verified.utf16Start, end: verified.utf16End, fresh: false };
  }, [isEditorReadOnly, freshInsertSpan, ghostSlots, hoveredNodeId, selectedNodeId, editorGraph.nodes, displayedText]);

  const backdropSegments = useMemo(
    () => buildEditorBackdropSegments(displayedText, activeSpotlight, ghostSlots),
    [displayedText, activeSpotlight, ghostSlots],
  );

  // 思考格区间映射与卡片双向归属索引
  const displayedCells = useMemo(
    () =>
      scrubCkpt
        ? restoreCellsForBody(scrubCkpt.diary_body_snapshot, undefined, cacheKey)
        : cells,
    [scrubCkpt, cells, cacheKey],
  );
  const displayedCellSpans = useMemo(
    () => computeCellSpans(displayedCells),
    [displayedCells],
  );
  const displayedNodesById = useMemo(
    () => new Map(editorGraph.nodes.map((n) => [n.id, n])),
    [editorGraph.nodes],
  );
  const { nodeIdsByCellId, cellIdByNodeId } = useMemo(
    () => buildCellNodeIndex(editorGraph, displayedCellSpans, thinking.cellOwnerMap),
    [editorGraph, displayedCellSpans, thinking.cellOwnerMap],
  );
  const linkedCellId = useMemo(() => {
    const focusNodeId = hoveredNodeId ?? selectedNodeId;
    if (!focusNodeId) return null;
    return cellIdByNodeId.get(focusNodeId) ?? null;
  }, [hoveredNodeId, selectedNodeId, cellIdByNodeId]);
  const hoverRevealTarget = useMemo<CellHoverRevealTarget | null>(() => {
    if (!hoveredNodeId || !linkedCellId || !activeSpotlight) return null;
    const span = displayedCellSpans.find((s) => s.id === linkedCellId);
    if (!span) return null;
    const overlapStart = Math.max(span.utf16Start, activeSpotlight.start);
    const overlapEnd = Math.min(span.utf16End, activeSpotlight.end);
    if (overlapEnd <= overlapStart) return null;
    return {
      nodeId: hoveredNodeId,
      cellId: linkedCellId,
      localUtf16Start: overlapStart - span.utf16Start,
    };
  }, [hoveredNodeId, linkedCellId, activeSpotlight, displayedCellSpans]);
  useEffect(() => {
    if (editorViewMode !== 'full' || !hoveredNodeId || !activeSpotlight || composing) {
      return;
    }
    let rafId = 0;
    const timerId = window.setTimeout(() => {
      rafId = window.requestAnimationFrame(() => {
        const el = textarea.current;
        if (!el) return;
        syncSpotlightScroll(el);
        const mark = spotlightBackdropRef.current?.querySelector<HTMLElement>('.editor-spotlight-mark');
        if (!mark || el.scrollHeight <= el.clientHeight + 2) return;
        const elRect = el.getBoundingClientRect();
        const markRect = mark.getBoundingClientRect();
        const nextTop = computeScrollTopToRevealRect({
          containerTop: elRect.top,
          containerHeight: elRect.height,
          scrollTop: el.scrollTop,
          scrollHeight: el.scrollHeight,
          targetTop: markRect.top,
          targetHeight: markRect.height,
          padding: 28,
        });
        if (nextTop !== null) {
          el.scrollTo({ top: nextTop, behavior: reducedMotion ? 'auto' : 'smooth' });
        }
      });
    }, 70);
    return () => {
      window.clearTimeout(timerId);
      if (rafId) window.cancelAnimationFrame(rafId);
    };
  }, [editorViewMode, hoveredNodeId, activeSpotlight, composing, reducedMotion, syncSpotlightScroll]);
  const highlightedNodeIds = useMemo<ReadonlySet<string> | undefined>(() => {
    if (!hoveredCellId || editorViewMode !== 'cells') return undefined;
    const ids = nodeIdsByCellId.get(hoveredCellId);
    if (!ids || ids.length === 0) return undefined;
    return new Set(ids);
  }, [hoveredCellId, editorViewMode, nodeIdsByCellId]);
  const { dirtyCellIds, syncedCellIds } = useMemo(() => {
    const dirty = new Set<string>();
    const synced = new Set<string>();
    for (const cell of cells) {
      const hasText = cell.text.trim().length > 0;
      const prevSyncedText = syncedCellTexts[cell.id];
      if (prevSyncedText !== undefined && cell.text === prevSyncedText && hasText) {
        synced.add(cell.id);
      } else if (
        hasText &&
        ((prevSyncedText !== undefined && cell.text !== prevSyncedText) ||
          (editorSyncMode === 'manual' && prevSyncedText === undefined))
      ) {
        dirty.add(cell.id);
      }
    }
    return { dirtyCellIds: dirty, syncedCellIds: synced };
  }, [cells, syncedCellTexts, editorSyncMode]);
  const residualProtectedInfo = useMemo(() => {
    if (
      isEditorReadOnly ||
      !hadNonEmptyProse ||
      text.trim().length > 0 ||
      thinking.graph.nodes.length === 0
    ) {
      return null;
    }
    const protectedNodes = thinking.graph.nodes.filter((n) => isNonBodyOriginNode(n));
    if (protectedNodes.length === 0) return null;
    const hasSources = protectedNodes.some((n) => n.kind === 'source');
    const hasNonSources = protectedNodes.some((n) => n.kind !== 'source');
    return {
      count: protectedNodes.length,
      hasSources,
      hasNonSources,
    };
  }, [hadNonEmptyProse, isEditorReadOnly, text, thinking.graph.nodes]);

  const handleProseChange = useCallback(
    (nextBody: string, caret: number) => {
      if (isEditorReadOnly) return;
      const prevBody = current.current.body;
      setEditorCaret(caret);
      if (!composingRef.current && nextBody.trim() && nextBody !== prevBody) {
        thinking.reanchorEvidenceForFullTextLocal({ prevBody, nextBody });
      }
      change(nextBody);
      setSelectedNodeId(null);
    },
    [isEditorReadOnly, thinking, change],
  );

  const handleCellChange = useCallback(
    (cellId: string, nextCellText: string, caretInCell: number) => {
      if (scrubCkpt || comparePair) return;
      const prevCells = cellsRef.current;
      const prevCell = prevCells.find((c) => c.id === cellId);
      if (!prevCell) return;
      const prevSpans = computeCellSpans(prevCells);
      const nextCells = prevCells.map((c) =>
        c.id === cellId ? { ...c, text: nextCellText } : c,
      );
      const nextSpans = computeCellSpans(nextCells);
      const nextBody = serializeCells(nextCells);
      const targetNextSpan = nextSpans.find((s) => s.id === cellId);
      setActiveCellId(cellId);
      setEditorCaret((targetNextSpan?.utf16Start ?? 0) + caretInCell);

      if (composingRef.current) {
        applyCellsState(nextCells);
        change(nextBody, undefined, nextCells);
        return;
      }

      if (!nextBody.trim()) {
        applyCellsState(nextCells);
        change('', undefined, nextCells);
        setSelectedNodeId(null);
        return;
      }

      if (!nextCellText.trim()) {
        thinking.applyCellPruneLocal({
          prevSpans,
          nextSpans,
          nextBody,
          changedCellId: cellId,
          action: 'clear',
          prevBody: serializeCells(prevCells),
        });
      } else if (detectTextDeletion(prevCell.text, nextCellText).hasRemovalOrEdit) {
        thinking.applyCellPruneLocal({
          prevSpans,
          nextSpans,
          nextBody,
          changedCellId: cellId,
          action: 'replace',
          prevBody: serializeCells(prevCells),
        });
      } else {
        thinking.shiftEvidenceForCellEditLocal({
          prevSpans,
          nextSpans,
          nextBody,
        });
      }

      applyCellsState(nextCells);
      change(nextBody, undefined, nextCells);
      setSelectedNodeId(null);
    },
    [scrubCkpt, comparePair, applyCellsState, change, thinking],
  );

  const handleCellFocus = useCallback((cellId: string, caretInCell: number) => {
    setEditorFocused(true);
    setActiveCellId(cellId);
    const span = computeCellSpans(cellsRef.current).find((s) => s.id === cellId);
    setEditorCaret((span?.utf16Start ?? 0) + caretInCell);
  }, []);

  const handleCellSelect = useCallback(
    (cellId: string, caretInCell: number) => {
      setActiveCellId(cellId);
      const span = computeCellSpans(cellsRef.current).find((s) => s.id === cellId);
      const globalUtf16 = (span?.utf16Start ?? 0) + caretInCell;
      setEditorCaret(globalUtf16);
      const body = current.current.body;
      if (!body || !thinking.graph.nodes.length) {
        setCursorMatchedNodeId(null);
        return;
      }
      const cpOffset = span
        ? span.cpStart + utf16OffsetToCodePoint(span.text, caretInCell)
        : utf16OffsetToCodePoint(body, globalUtf16);

      let matched: string | null = null;
      let bestSpanLen = Number.POSITIVE_INFINITY;
      for (const node of thinking.graph.nodes) {
        if (node.kind === 'ghost_question' || !node.evidence || node.evidence.source_type === 'inbox_doc') {
          continue;
        }
        const ev = node.evidence;
        const spanLen = ev.end - ev.start;
        if (cpOffset < ev.start || cpOffset > ev.end || spanLen >= bestSpanLen) {
          continue;
        }
        const verifiedLocal =
          span && ev.start >= span.cpStart && ev.end <= span.cpEnd
            ? verifyCodePointEvidence(span.text, {
                start: ev.start - span.cpStart,
                end: ev.end - span.cpStart,
                quote: ev.quote,
              }) !== null
            : verifyCodePointEvidence(body, ev) !== null;
        if (verifiedLocal) {
          matched = node.id;
          bestSpanLen = spanLen;
        }
      }
      setCursorMatchedNodeId(matched);
    },
    [thinking.graph.nodes],
  );

  const handleLocateCellNodes = useCallback(
    (cellId: string) => {
      const ids = nodeIdsByCellId.get(cellId);
      if (!ids || ids.length === 0) return;
      const nextIdx =
        cellLocateCycleRef.current.cellId === cellId
          ? (cellLocateCycleRef.current.index + 1) % ids.length
          : 0;
      cellLocateCycleRef.current = { cellId, index: nextIdx };
      const targetNodeId = ids[nextIdx];
      if (!targetNodeId) return;
      const toUnfold = collectCollapsedAncestorsToUnfold(
        thinking.graph,
        targetNodeId,
        thinking.collapsedNodeIds,
      );
      if (toUnfold.length > 0) {
        const nextCollapsed = new Set(thinking.collapsedNodeIds);
        for (const aid of toUnfold) nextCollapsed.delete(aid);
        thinking.setBatchCollapsedNodes(nextCollapsed);
      }
      setSelectedNodeId(targetNodeId);
      thinking.requestNodeFocus(targetNodeId);
      playUiSound('pill');
    },
    [nodeIdsByCellId, thinking],
  );

  const handleClearCell = useCallback(
    (cellId: string) => {
      if (scrubCkpt || comparePair) return;
      const prevCells = cellsRef.current;
      const target = prevCells.find((c) => c.id === cellId);
      if (!target || !target.text) return;
      const prevSpans = computeCellSpans(prevCells);
      const nextCells = prevCells.map((c) => (c.id === cellId ? { ...c, text: '' } : c));
      const nextSpans = computeCellSpans(nextCells);
      const nextBody = serializeCells(nextCells);
      if (!nextBody.trim()) {
        applyCellsState(nextCells);
        change('', undefined, nextCells);
        requestCellFocus(cellId, 0);
        return;
      }
      thinking.applyCellPruneLocal({
        prevSpans,
        nextSpans,
        nextBody,
        changedCellId: cellId,
        action: 'clear',
        prevBody: serializeCells(prevCells),
      });
      applyCellsState(nextCells);
      rememberCellLayoutSnapshot(cacheKey, nextBody, nextCells);
      change(nextBody, undefined, nextCells);
      requestCellFocus(cellId, 0);
    },
    [scrubCkpt, comparePair, applyCellsState, change, thinking, requestCellFocus, cacheKey],
  );

  const handleDeleteCell = useCallback(
    (cellId: string) => {
      if (scrubCkpt || comparePair) return;
      const prevCells = cellsRef.current;
      if (prevCells.length <= 1) {
        handleClearCell(cellId);
        return;
      }
      const idx = prevCells.findIndex((c) => c.id === cellId);
      if (idx < 0) return;
      const prevSpans = computeCellSpans(prevCells);
      const nextCells = prevCells.filter((c) => c.id !== cellId);
      const nextSpans = computeCellSpans(nextCells);
      const nextBody = serializeCells(nextCells);
      const focusTarget = nextCells[Math.max(0, idx - 1)]!;
      if (!nextBody.trim()) {
        applyCellsState(nextCells);
        change('', undefined, nextCells);
        requestCellFocus(focusTarget.id, focusTarget.text.length);
        return;
      }
      thinking.applyCellPruneLocal({
        prevSpans,
        nextSpans,
        nextBody,
        changedCellId: cellId,
        action: 'delete',
        prevBody: serializeCells(prevCells),
      });
      applyCellsState(nextCells);
      rememberCellLayoutSnapshot(cacheKey, nextBody, nextCells);
      change(nextBody, undefined, nextCells);
      requestCellFocus(focusTarget.id, focusTarget.text.length);
    },
    [scrubCkpt, comparePair, applyCellsState, change, thinking, handleClearCell, requestCellFocus, cacheKey],
  );

  const handleInsertCellBelow = useCallback(
    (cellId: string) => {
      if (scrubCkpt || comparePair) return;
      const prevCells = cellsRef.current;
      const idx = prevCells.findIndex((c) => c.id === cellId);
      const prevSpans = computeCellSpans(prevCells);
      const newCell = createThinkingCell('');
      const nextCells =
        idx >= 0
          ? [...prevCells.slice(0, idx + 1), newCell, ...prevCells.slice(idx + 1)]
          : [...prevCells, newCell];
      const nextSpans = computeCellSpans(nextCells);
      const nextBody = serializeCells(nextCells);
      // 在中间插入空白思考格会为下游格增加 \n\n（+2 码点），立即局部平移下游证据区间避免引文与高亮消失。
      thinking.shiftEvidenceForCellEditLocal({
        prevSpans,
        nextSpans,
        nextBody,
      });
      applyCellsState(nextCells);
      rememberCellLayoutSnapshot(cacheKey, nextBody, nextCells);
      change(nextBody, undefined, nextCells);
      requestCellFocus(newCell.id, 0);
    },
    [scrubCkpt, comparePair, applyCellsState, change, thinking, requestCellFocus, cacheKey],
  );

  const handleAppendCell = useCallback(() => {
    if (scrubCkpt || comparePair) return;
    const newCell = createThinkingCell('');
    const nextCells = [...cellsRef.current, newCell];
    const nextBody = serializeCells(nextCells);
    applyCellsState(nextCells);
    rememberCellLayoutSnapshot(cacheKey, nextBody, nextCells);
    change(nextBody, undefined, nextCells);
    requestCellFocus(newCell.id, 0);
  }, [scrubCkpt, comparePair, applyCellsState, change, requestCellFocus, cacheKey]);

  const handleRunCell = useCallback(
    (cellId: string, mode: 'stay' | 'advance' | 'insert-below') => {
      if (scrubCkpt || comparePair) return;
      const prevCells = cellsRef.current;
      const idx = prevCells.findIndex((c) => c.id === cellId);
      const currentCell = idx >= 0 ? prevCells[idx] : undefined;
      let nextCells = prevCells;
      let focusId: string | null = null;
      let focusOffset = 0;

      if (mode === 'insert-below') {
        const newCell = createThinkingCell('');
        nextCells =
          idx >= 0
            ? [...prevCells.slice(0, idx + 1), newCell, ...prevCells.slice(idx + 1)]
            : [...prevCells, newCell];
        focusId = newCell.id;
        focusOffset = 0;
      } else if (mode === 'advance') {
        if (idx >= 0 && idx < prevCells.length - 1) {
          focusId = prevCells[idx + 1]!.id;
          focusOffset = prevCells[idx + 1]!.text.length;
        } else if (currentCell && currentCell.text.trim().length > 0) {
          const newCell = createThinkingCell('');
          nextCells = [...prevCells, newCell];
          focusId = newCell.id;
          focusOffset = 0;
        }
      }

      const nextBody = serializeCells(nextCells);
      if (nextCells !== prevCells) {
        if (mode === 'insert-below') {
          thinking.shiftEvidenceForCellEditLocal({
            prevSpans: computeCellSpans(prevCells),
            nextSpans: computeCellSpans(nextCells),
            nextBody,
          });
        }
        applyCellsState(nextCells);
        change(nextBody, undefined, nextCells);
      }
      if (currentCell && currentCell.text.trim().length > 0) {
        thinking.runSyncNow({ targetCellId: cellId, bodyOverride: nextBody });
      }
      if (focusId) {
        requestCellFocus(focusId, focusOffset);
      }
    },
    [scrubCkpt, comparePair, applyCellsState, change, thinking, requestCellFocus],
  );

  const handleRunAllPending = useCallback(() => {
    if (scrubCkpt || comparePair) return;
    const bodyNow = current.current.body;
    if (!bodyNow.trim()) return;
    const targetId =
      activeCellId ??
      cellsRef.current.find((c) => dirtyCellIds.has(c.id))?.id ??
      cellsRef.current[cellsRef.current.length - 1]?.id ??
      null;
    thinking.runSyncNow({ targetCellId: targetId, bodyOverride: bodyNow });
  }, [scrubCkpt, comparePair, activeCellId, dirtyCellIds, thinking]);

  const handleResetAllCells = useCallback(async () => {
    if (scrubCkpt || comparePair) return;
    const bodySnapshot = current.current.body;
    if (bodySnapshot) {
      rememberCellLayoutSnapshot(cacheKey, bodySnapshot, cellsRef.current);
    }
    await thinking.archiveAndResetCanvas({ keepSources: true, bodySnapshot });
    const fresh = createThinkingCell('');
    const nextCells = [fresh];
    setSyncedCellTexts({});
    applyCellsState(nextCells);
    change('', [], nextCells);
    setSelectedNodeId(null);
    setHoveredNodeId(null);
    requestCellFocus(fresh.id, 0);
  }, [scrubCkpt, comparePair, thinking, applyCellsState, change, requestCellFocus, cacheKey]);

  const syncBackdropMetrics = useCallback(() => {
    const el = textarea.current;
    const backdrop = spotlightBackdropRef.current;
    if (!el || !backdrop) return;
    syncSpotlightScroll(el);
    const cw = el.clientWidth;
    if (cw > 0) {
      setEditorClientWidth((prev) => (prev === cw ? prev : cw));
    }
    const anchors = backdrop.querySelectorAll<HTMLElement>('.editor-ghost-slot--empty');
    if (anchors.length === 0) return;
    const bRect = backdrop.getBoundingClientRect();
    const padRight = parseFloat(window.getComputedStyle(backdrop).paddingRight) || 18;
    const usableRight = (cw > 0 ? bRect.left + cw : bRect.right) - padRight;
    for (const anchor of anchors) {
      const aRect = anchor.getBoundingClientRect();
      const avail = Math.max(0, usableRight - aRect.left);
      const clampedW = Math.max(16, Math.min(104, Math.floor(avail)));
      anchor.style.setProperty('--tg-ghost-empty-w', `${clampedW}px`);
    }
  }, [syncSpotlightScroll]);

  useLayoutEffect(() => {
    syncBackdropMetrics();
  }, [syncBackdropMetrics, editorViewMode, displayedText, ghostSlots, editorClientWidth, activeSpotlight]);

  useEffect(() => {
    const el = textarea.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => syncBackdropMetrics());
    ro.observe(el);
    return () => ro.disconnect();
  }, [syncBackdropMetrics, editorViewMode]);

  const { previewDimmedNodeIds, previewTargetNodeIds } = useMemo<{
    previewDimmedNodeIds: ReadonlySet<string>;
    previewTargetNodeIds: ReadonlySet<string>;
  }>(() => {
    if (scrubCkpt || comparePair || !previewCkptId) {
      return { previewDimmedNodeIds: EMPTY_STRING_SET, previewTargetNodeIds: EMPTY_STRING_SET };
    }
    const target = thinking.checkpoints.find((c) => c.ckpt_id === previewCkptId);
    if (!target || target.summary_only) {
      return { previewDimmedNodeIds: EMPTY_STRING_SET, previewTargetNodeIds: EMPTY_STRING_SET };
    }
    const kept = new Set(target.graph.nodes.map((n) => n.id));
    const dimmed = new Set<string>();
    const keptInCurrent = new Set<string>();
    for (const node of thinking.graph.nodes) {
      if (!kept.has(node.id)) dimmed.add(node.id);
      else keptInCurrent.add(node.id);
    }
    return { previewDimmedNodeIds: dimmed, previewTargetNodeIds: keptInCurrent };
  }, [scrubCkpt, previewCkptId, thinking.checkpoints, thinking.graph.nodes]);

  const handleRollbackWithCollapse = useCallback(
    async (targetCkptId: string, archiveNote?: string) => {
      const target = thinking.checkpoints.find((c) => c.ckpt_id === targetCkptId);
      const keptIds = new Set(target?.graph.nodes.map((n) => n.id) ?? []);
      const departing: CollapsingNodePhantom[] = thinking.graph.nodes
        .filter((n) => !keptIds.has(n.id))
        .map((n) => ({ id: n.id, label: n.label, kind: n.kind }));

      const res = await thinking.rollbackTo(targetCkptId, archiveNote);
      if (res && departing.length > 0 && !reducedMotion) {
        setCollapsingNodes(departing);
        if (collapseTimerRef.current !== null) {
          window.clearTimeout(collapseTimerRef.current);
        }
        collapseTimerRef.current = window.setTimeout(() => {
          setCollapsingNodes([]);
          collapseTimerRef.current = null;
        }, 480);
      }
      return res;
    },
    [thinking, reducedMotion],
  );

  const handleScrubCommit = useCallback(
    async (targetCkptId: string, options?: ScrubCommitOptions) => {
      if (options?.preserveUnsavedDraft) {
        await thinking.saveCheckpointNow();
      }
      return handleRollbackWithCollapse(targetCkptId);
    },
    [thinking, handleRollbackWithCollapse],
  );

  const openSourceDocumentInReader = useCallback(
    (docId: string, highlightQuote?: string) => {
      const cleanQ = (highlightQuote ?? '').trim();
      readerReturnFocusRef.current = captureActiveTriggerElement();
      setRightRailTab('reader');
      setReaderState({
        docId,
        highlight: cleanQ ? { start: -1, end: -1, quote: cleanQ } : null,
        parentNodeId: thinking.focusedNodeId,
      });
    },
    [thinking.focusedNodeId],
  );

  const renderSidecarBadge = useCallback(
    (nodeId: string, hints: RagHintItem[]) => (
      <SidecarReferencePopover
        nodeId={nodeId}
        hints={hints}
        pinnedRefIds={thinking.pinnedRefIds}
        pinnedRelations={thinking.pinnedRelations}
        onDismiss={(hint) => thinking.dismissSidecarHint(hint, nodeId)}
        onPin={(hint, relation) => thinking.pinSidecarHint(hint, { nodeId, relation })}
        onOpenSourceDoc={openSourceDocumentInReader}
        reducedMotion={reducedMotion}
      />
    ),
    [
      thinking.pinnedRefIds,
      thinking.pinnedRelations,
      thinking.dismissSidecarHint,
      thinking.pinSidecarHint,
      openSourceDocumentInReader,
      reducedMotion,
    ],
  );

  const focusedNode = useMemo(
    () =>
      thinking.focusedNodeId
        ? thinking.graph.nodes.find((n) => n.id === thinking.focusedNodeId) ?? null
        : null,
    [thinking.focusedNodeId, thinking.graph.nodes],
  );

  const selectedGraphNode = useMemo(
    () =>
      selectedNodeId
        ? displayedGraph.nodes.find((n) => n.id === selectedNodeId) ?? null
        : null,
    [selectedNodeId, displayedGraph.nodes],
  );

  const handleToggleCompareCheckpoint = useCallback(
    (ckptId: string) => {
      setComparePair((prev) => {
        if (prev && prev.targetCkptId === ckptId) {
          return null;
        }
        const baseId = thinking.activeCkptId ?? 'HEAD';
        return { baseCkptId: baseId, targetCkptId: ckptId };
      });
      setDiffFilter('all');
      setDiffStepIdx(0);
      setDiffAdoptedNotice(null);
      setPreviewCkptId(null);
      setScrubCkptId(null);
      thinking.setFocusedNodeId(null);
      playUiSound('pill');
    },
    [thinking],
  );

  const filteredDiffIds = useMemo(() => {
    if (!branchDiffResult) return [];
    if (diffFilter === 'all') return branchDiffResult.orderedDiffNodeIds;
    return branchDiffResult.orderedDiffNodeIds.filter(
      (id) => branchDiffResult.diffByNodeId.get(id)?.status === diffFilter,
    );
  }, [branchDiffResult, diffFilter]);

  const clampedDiffIdx = useMemo(() => {
    if (filteredDiffIds.length === 0) return 0;
    const selectedPos = selectedNodeId ? filteredDiffIds.indexOf(selectedNodeId) : -1;
    if (selectedPos >= 0) return selectedPos;
    return Math.min(diffStepIdx, filteredDiffIds.length - 1);
  }, [filteredDiffIds, selectedNodeId, diffStepIdx]);

  const handleStepBranchDiff = useCallback(
    (delta: -1 | 1) => {
      if (filteredDiffIds.length === 0) return;
      const nextIdx = (clampedDiffIdx + delta + filteredDiffIds.length) % filteredDiffIds.length;
      setDiffStepIdx(nextIdx);
      const targetId = filteredDiffIds[nextIdx];
      if (!targetId) return;
      setSelectedNodeId(targetId);
      thinking.requestNodeFocus(targetId);
      playUiSound('pill');
    },
    [filteredDiffIds, clampedDiffIdx, thinking],
  );

  useEffect(() => {
    if (!comparePair || filteredDiffIds.length === 0) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      const target = ev.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.isContentEditable)
      ) {
        return;
      }
      if (ev.key === '[') {
        ev.preventDefault();
        handleStepBranchDiff(-1);
      } else if (ev.key === ']') {
        ev.preventDefault();
        handleStepBranchDiff(1);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [comparePair, filteredDiffIds.length, handleStepBranchDiff]);

  const compareEndpointLabels = useMemo(() => {
    if (!comparePair) return { baseLabel: '', targetLabel: '' };
    const byId = new Map(thinking.checkpoints.map((c) => [c.ckpt_id, c]));
    const activeChain = resolveActiveChain(thinking.checkpoints, thinking.activeCkptId, byId);
    const { groups } = buildArchivedBranchesModel(thinking.checkpoints, activeChain, byId);
    const describeEndpoint = (id: string): string => {
      if (id === 'HEAD' || (thinking.activeCkptId && id === thinking.activeCkptId)) {
        return `当前主线 (#${Math.max(1, activeChain.length)})`;
      }
      const actIdx = activeChain.findIndex((c) => c.ckpt_id === id);
      if (actIdx >= 0) {
        return `历史主线 #${actIdx + 1}`;
      }
      for (const g of groups) {
        const sIdx = g.items.findIndex((c) => c.ckpt_id === id);
        if (sIdx >= 0) {
          return `${g.forkRelationLabel} · ${truncateCodePoints(g.headline, 14)}`;
        }
      }
      const raw = byId.get(id);
      return raw ? `检查点 ${formatCheckpointTime(raw.created_at)}` : '历史分支';
    };
    return {
      baseLabel: describeEndpoint(comparePair.baseCkptId),
      targetLabel: describeEndpoint(comparePair.targetCkptId),
    };
  }, [comparePair, thinking.checkpoints, thinking.activeCkptId]);

  const handleCherryPickSelectedDiffNode = useCallback(async () => {
    if (!comparePair || !branchDiffResult || !selectedGraphNode || cherryPickingRef.current) return;
    const diffInfo = branchDiffResult.diffByNodeId.get(selectedGraphNode.id);
    if (diffInfo?.status !== 'added' || selectedGraphNode.kind === 'ghost_question') return;
    const prevBaseCkptId = comparePair.baseCkptId;
    const targetCkptId = comparePair.targetCkptId;
    const shouldFollowHead =
      prevBaseCkptId === 'HEAD' || prevBaseCkptId === thinking.activeCkptId;
    const liveIds = new Set(thinking.graph.nodes.map((n) => n.id));
    const attachParentId =
      selectedGraphNode.parent_id && liveIds.has(selectedGraphNode.parent_id)
        ? selectedGraphNode.parent_id
        : (thinking.graph.nodes.find((n) => !n.parent_id)?.id ?? null);
    cherryPickingRef.current = true;
    try {
      markEdited();
      const adoptedLabel = selectedGraphNode.label;
      const createdId = await thinking.addManualChildNode({
        parentNodeId: attachParentId,
        kind: selectedGraphNode.kind === 'source' ? 'fact' : selectedGraphNode.kind,
        tag: selectedGraphNode.tag,
        icon: selectedGraphNode.icon,
        label: adoptedLabel,
        latex: selectedGraphNode.latex,
        note: selectedGraphNode.note,
        relation: '分支采纳',
        preferredNodeId: selectedGraphNode.id,
      });
      if (createdId) {
        if (shouldFollowHead) {
          setComparePair((prev) =>
            prev && prev.baseCkptId === prevBaseCkptId && prev.targetCkptId === targetCkptId
              ? { baseCkptId: 'HEAD', targetCkptId: prev.targetCkptId }
              : prev,
          );
        }
        setDiffAdoptedNotice(`已并入「${truncateCodePoints(adoptedLabel, 14)}」`);
        setSelectedNodeId(createdId);
        playUiSound('pill');
      }
    } finally {
      cherryPickingRef.current = false;
    }
  }, [comparePair, branchDiffResult, selectedGraphNode, thinking, markEdited]);

  // 未进入局部发散栏、只读分支对比或时间轴预演态时，若用户选中含 >= 2 个已确认个人 option 的 issue/option 节点，在画布底部弹出轻量拍板倾向条
  const canvasWeighableContext = useMemo(
    () =>
      resolveCanvasWeighableContext({
        graph: thinking.graph,
        selectedNode: selectedGraphNode,
        focusedNode,
        isComparingBranches: Boolean(comparePair),
        isScrubbingTimeline: Boolean(scrubCkpt),
      }),
    [thinking.graph, selectedGraphNode, focusedNode, comparePair, scrubCkpt],
  );

  // 已在当前会话标为主选倾向的 option 节点集合（用于卡片头部轻量 ★ 已倾向 标识）
  const weighedOptionNodeIds = useMemo(() => {
    const ids = new Set<string>();
    for (const sel of Object.values(thinking.weighedIssueSelections)) {
      const raw = sel.selectedOptionId;
      ids.add(raw);
      if (raw.startsWith('opt_')) ids.add(raw.slice(4));
    }
    return ids;
  }, [thinking.weighedIssueSelections]);

  // 保持 focused → selected 双向联动：通过面包屑、轮盘、快捷深挖或文献挂载切换聚焦节点时，画布选中态与键盘快捷键始终对齐当前聚焦节点
  useEffect(() => {
    if (thinking.focusedNodeId) {
      setSelectedNodeId(thinking.focusedNodeId);
    }
  }, [thinking.focusedNodeId]);

  const collapsePromoteRef = useRef({
    collapsedNodeIds: thinking.collapsedNodeIds,
    nodes: thinking.graph.nodes,
    selectedNodeId,
    focusedNodeId: thinking.focusedNodeId,
  });
  collapsePromoteRef.current = {
    collapsedNodeIds: thinking.collapsedNodeIds,
    nodes: thinking.graph.nodes,
    selectedNodeId,
    focusedNodeId: thinking.focusedNodeId,
  };

  const handleToggleCollapseNode = useCallback(
    (nodeId: string) => {
      const snap = collapsePromoteRef.current;
      const willCollapse = !snap.collapsedNodeIds.has(nodeId);
      if (willCollapse) {
        const nodeById = new Map(snap.nodes.map((n) => [n.id, n]));
        const isStrictDescendant = (candId: string | null | undefined): boolean => {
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
        if (isStrictDescendant(snap.selectedNodeId)) {
          setSelectedNodeId(nodeId);
        }
        if (isStrictDescendant(snap.focusedNodeId)) {
          thinking.setFocusedNodeId(nodeId);
        }
      }
      thinking.toggleCollapseNode(nodeId);
    },
    [thinking.toggleCollapseNode, thinking.setFocusedNodeId],
  );

  const handleFocusDivergeNode = useCallback(
    (node: ThinkingNode) => {
      setSelectedNodeId(node.id);
      setFocusEntry((prev) => ({ target: 'diverge', nonce: prev.nonce + 1 }));
      thinking.setFocusedNodeId(node.id);
      const childIds = thinking.graph.nodes
        .filter((n) => n.parent_id === node.id && !thinking.collapsedNodeIds.has(node.id))
        .slice(0, 4)
        .map((n) => n.id);
      thinking.requestNodeFocus(node.id, childIds, true);
      if (!podExpandedRef.current) {
        setPodExpanded(true);
      }
    },
    [thinking, setPodExpanded],
  );

  const handleQuickDivergeNode = useCallback(
    (node: ThinkingNode, mode: DivergeMode) => {
      setSelectedNodeId(node.id);
      setFocusEntry((prev) => ({ target: 'diverge', nonce: prev.nonce + 1, divergeMode: mode }));
      thinking.setFocusedNodeId(node.id);
      void thinking.divergeNode({
        targetNodeId: node.id,
        mode,
        userPrompt: '',
        engineTier: 'local',
        autoCommit: false,
      });
    },
    [thinking],
  );

  const hasReader = Boolean(readerState.docId);
  const hasQa = Boolean(qaNode);
  const hasTour = tour.isTourOpen;
  const hasRightRail = hasReader || hasQa || hasTour;
  const hasReaderConflict = hasReader && (hasQa || hasTour);
  const effectiveRightRailTab: 'reader' | 'qa' | 'tour' =
    rightRailTab === 'reader' && hasReader
      ? 'reader'
      : rightRailTab === 'qa' && hasQa
        ? 'qa'
        : rightRailTab === 'tour' && hasTour
          ? 'tour'
          : hasReader
            ? 'reader'
            : hasQa
              ? 'qa'
              : 'tour';
  const isReaderSplit = hasReaderConflict && rightRailMode === 'split';
  const readerVisible =
    hasReader && (!hasReaderConflict || isReaderSplit || effectiveRightRailTab === 'reader');
  const qaVisible =
    hasQa && (!hasReaderConflict || isReaderSplit || effectiveRightRailTab === 'qa');
  const tourVisible =
    hasTour &&
    (!hasReaderConflict ||
      (isReaderSplit && !hasQa) ||
      (!isReaderSplit && effectiveRightRailTab === 'tour'));
  const readerEscapeActive =
    hasReader && (!hasReaderConflict || isReaderSplit || effectiveRightRailTab === 'reader');
  const qaEscapeActive =
    hasQa && (!hasReaderConflict || (!isReaderSplit && effectiveRightRailTab === 'qa'));
  const tourEscapeActive =
    hasTour && (!hasReaderConflict || (!isReaderSplit && effectiveRightRailTab === 'tour'));

  useLayoutEffect(() => {
    const railEl = rightRailRef.current;
    if (!hasRightRail || !railEl) {
      setMeasuredRightRailWidth(null);
      return;
    }
    const measure = () => {
      const nextWidth = Math.round(railEl.getBoundingClientRect().width);
      if (nextWidth > 0) {
        setMeasuredRightRailWidth((prev) => (prev === nextWidth ? prev : nextWidth));
      }
    };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(railEl);
    window.addEventListener('resize', measure);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, [hasRightRail, hasReader]);

  const rightRailReservePx = useMemo(() => {
    if (!hasRightRail) return 0;
    const stageW =
      stageRef.current?.clientWidth ??
      (typeof window !== 'undefined' ? window.innerWidth : 1360);
    return resolveRightRailReservePx({
      hasReader,
      stageWidth: stageW,
      measuredRailWidth: measuredRightRailWidth,
    });
  }, [hasRightRail, hasReader, measuredRightRailWidth]);

  const effectiveSafeInsets = useMemo<ViewportSafeInsets>(() => {
    const stageH =
      stageRef.current?.clientHeight ??
      (typeof window !== 'undefined' ? window.innerHeight : 900);
    const scrubSafeTop =
      scrubBarBottomPx !== null
        ? Math.min(scrubBarBottomPx + 20, Math.round(stageH * 0.45))
        : 0;
    const topWithChrome = Math.max(
      safeInsets.top,
      railTopPx !== null ? railTopPx + 8 : 0,
      scrubSafeTop,
    );
    if (!hasRightRail) {
      return topWithChrome === safeInsets.top
        ? safeInsets
        : { ...safeInsets, top: topWithChrome };
    }
    const stageW =
      stageRef.current?.clientWidth ??
      (typeof window !== 'undefined' ? window.innerWidth : 1360);
    const maxRight = Math.max(36, stageW - safeInsets.left - 280);
    return {
      ...safeInsets,
      top: topWithChrome,
      right: Math.max(safeInsets.right, Math.min(rightRailReservePx, maxRight)),
    };
  }, [safeInsets, railTopPx, scrubBarBottomPx, hasRightRail, rightRailReservePx]);

  const handleOpenAttachDialog = useCallback((node: ThinkingNode | null) => {
    setAttachDialogState({ open: true, targetNode: node });
  }, []);

  const handleOpenReferenceReader = useCallback(
    (docId: string, highlight?: ReferenceHighlightSpan, trigger?: HTMLElement | null) => {
      const parentId =
        thinking.focusedNodeId ??
        selectedNodeId ??
        thinking.graph.nodes.find((n) => n.ref_doc_ids?.includes(docId))?.id ??
        null;
      readerReturnFocusRef.current = trigger ?? captureActiveTriggerElement();
      setRightRailTab('reader');
      setReaderState({
        docId,
        highlight: highlight ?? null,
        parentNodeId: parentId,
      });
    },
    [thinking.focusedNodeId, selectedNodeId, thinking.graph.nodes],
  );

  const handleInsertNodeToBody = useCallback(
    (node: ThinkingNode) => {
      if (composing || scrubCkpt || comparePair) return;
      const formatted = formatNodeForBodyInsertion(node);
      if (!formatted) return;

      const before = current.current.body;
      const existingIdx = before.indexOf(formatted);
      if (existingIdx >= 0) {
        if (!podExpandedRef.current) setPodExpanded(true);
        thinking.setFocusedNodeId(null);
        setFreshInsertSpan({ start: existingIdx, end: existingIdx + formatted.length });
        if (freshInsertTimerRef.current !== null) {
          window.clearTimeout(freshInsertTimerRef.current);
        }
        freshInsertTimerRef.current = window.setTimeout(() => {
          setFreshInsertSpan(null);
          freshInsertTimerRef.current = null;
        }, 620);
        setMessage('该条目已在日记正文中，已为你高亮定位。');
        return;
      }

      const el = textarea.current;
      const rawAt =
        el && el.selectionStart === el.selectionEnd && el.selectionStart > 0
          ? el.selectionStart
          : before.length;
      const safeAt = Math.max(0, Math.min(before.length, rawAt));
      const needsLeadNewline = safeAt > 0 && before[safeAt - 1] !== '\n';
      const insertion = `${needsLeadNewline ? '\n' : ''}${formatted}`;
      const priorSpans = [...current.current.spans];
      const after = before.slice(0, safeAt) + insertion + before.slice(safeAt);
      const delta = insertion.length;
      const shifted = priorSpans.map((span) =>
        span.start >= safeAt
          ? { ...span, start: span.start + delta, end: span.end + delta }
          : span,
      );

      thinking.acknowledgeBodyFromGraph(after);
      change(after, shifted);
      setUndo({ before, after, spans: priorSpans });
      if (!podExpandedRef.current) setPodExpanded(true);
      thinking.setFocusedNodeId(null);
      setFreshInsertSpan({ start: safeAt, end: safeAt + insertion.length });
      if (freshInsertTimerRef.current !== null) {
        window.clearTimeout(freshInsertTimerRef.current);
      }
      freshInsertTimerRef.current = window.setTimeout(() => {
        setFreshInsertSpan(null);
        freshInsertTimerRef.current = null;
      }, 620);
      setMessage(
        `已写入正文：${formatted.slice(0, 32)}${formatted.length > 32 ? '…' : ''}`,
      );
      requestAnimationFrame(() => {
        textarea.current?.focus();
        textarea.current?.setSelectionRange(safeAt + insertion.length, safeAt + insertion.length);
      });
    },
    [composing, scrubCkpt, comparePair, thinking, change, setPodExpanded],
  );

  const handlePreferOptionNode = useCallback(
    async (node: ThinkingNode, options?: { toggle?: boolean }) => {
      const res = await thinking.preferOptionNode(node.id, {
        toggle: options?.toggle ?? true,
      });
      if (res.selected) {
        if (!thinking.focusedNodeId && res.issueNodeId) {
          setSelectedNodeId(res.issueNodeId);
        }
        setMessage(
          res.captured
            ? '已将该备选方案设为主选倾向，并暂存至右下角校准待审池。'
            : '已将该备选方案标记为当前倾向。',
        );
      } else if (options?.toggle ?? true) {
        setMessage('已取消该方案的倾向标记。');
      }
    },
    [thinking],
  );

  const handleWeighIssueNode = useCallback(
    (node: ThinkingNode) => {
      if (comparePair || scrubCkpt) return;
      thinking.setFocusedNodeId(null);
      setSelectedNodeId(node.id);
    },
    [thinking, comparePair, scrubCkpt],
  );

  const handleAdoptCandidate = useCallback(
    async (node: ThinkingNode, continueDiverge: boolean) => {
      await thinking.adoptCandidateNodes({
        adoptIds: [node.id],
        focusNodeId: node.parent_id,
        dismissSiblings: false,
      });
      if (continueDiverge) {
        thinking.setFocusedNodeId(node.id);
        if (!podExpandedRef.current) setPodExpanded(true);
        await thinking.divergeNode({
          targetNodeId: node.id,
          mode: 'drill_down',
          userPrompt: '',
          engineTier: 'local',
          autoCommit: false,
        });
      }
    },
    [thinking, setPodExpanded],
  );

  const handleCandidateAction = useCallback(
    async (node: ThinkingNode, intent: CandidateActionIntent) => {
      if (intent.type === 'open_reference') {
        const docId =
          (node.evidence?.source_type === 'inbox_doc' ? node.evidence.source_id : undefined) ??
          node.ref_doc_ids?.[0];
        if (docId) {
          handleOpenReferenceReader(
            docId,
            node.evidence?.source_type === 'inbox_doc'
              ? {
                  start: node.evidence.start,
                  end: node.evidence.end,
                  quote: node.evidence.quote,
                }
              : undefined,
          );
        }
        return;
      }

      await thinking.adoptCandidateNodes({
        adoptIds: [node.id],
        focusNodeId: node.parent_id,
        dismissSiblings: false,
      });

      if (intent.type === 'adopt_only') {
        return;
      }
      if (intent.type === 'adopt_and_prefer_option') {
        await handlePreferOptionNode(node, { toggle: false });
        return;
      }
      if (intent.type === 'adopt_and_insert_body') {
        handleInsertNodeToBody(node);
        return;
      }
      if (intent.type === 'adopt_and_diverge') {
        thinking.setFocusedNodeId(node.id);
        if (!podExpandedRef.current) setPodExpanded(true);
        await thinking.divergeNode({
          targetNodeId: node.id,
          mode: intent.mode,
          userPrompt: '',
          engineTier: 'local',
          autoCommit: false,
        });
      }
    },
    [
      thinking,
      setPodExpanded,
      handleOpenReferenceReader,
      handlePreferOptionNode,
      handleInsertNodeToBody,
    ],
  );

  const handleLoadSampleBoard = useCallback(async () => {
    if (seedingSampleBoard || !isApiAvailable()) return;
    setSeedingSampleBoard(true);
    let createdBoardId: string | null = null;
    try {
      const sample = buildSampleShowcaseBoard();
      const created = await createThinkingBoard({
        title: sample.title,
        body: sample.finalBody,
      });
      createdBoardId = created.board_id;
      const ckpt1 = await saveManualCheckpoint({
        diary_id: created.board_id,
        parent_ckpt_id: null,
        diary_body_snapshot: sample.stage1Body,
        graph: sample.stage1Graph,
      });
      await saveManualCheckpoint({
        diary_id: created.board_id,
        parent_ckpt_id: ckpt1.ckpt_id,
        diary_body_snapshot: sample.finalBody,
        graph: sample.finalGraph,
      });
      if (!alive.current) return;
      const route = `/write?board=${encodeURIComponent(created.board_id)}`;
      recordLastEditedThinkingRoute(route);
      notifyDiaryChangedSoon();
      const notice = `已载入交互式示例画板「${created.title}」：悬停卡片可双向反查原文，顶部标尺可拖动回退两步检查点。`;
      if (onQueueFlashMessage) onQueueFlashMessage(created.board_id, notice);
      else setMessage(notice);
      navigate(route);
    } catch (err: unknown) {
      if (createdBoardId) {
        void deleteThinkingBoard(createdBoardId).catch(() => {});
      }
      if (alive.current) {
        setMessage(err instanceof Error ? err.message : '载入示例推演画板失败');
      }
    } finally {
      if (alive.current) {
        setSeedingSampleBoard(false);
      }
    }
  }, [seedingSampleBoard, navigate, notifyDiaryChangedSoon, onQueueFlashMessage]);

  const handleOpenDesktopModelSettings = useMemo(() => {
    if (!isLocalDesktop || typeof window === 'undefined') return undefined;
    const openFn = window.pensieveWorkspace?.openModelSettings;
    if (typeof openFn !== 'function') return undefined;
    return () => openFn();
  }, []);

  const handleImportBoardFile = useCallback(
    async (filePayload: ReadImportFileResult) => {
      if (boardIoBusy || !isApiAvailable()) return;
      setBoardIoBusy(true);
      try {
        const res = await importThinkingBoard({
          filename: filePayload.filename,
          format: filePayload.format,
          content_text: filePayload.contentText,
          content_base64: filePayload.contentBase64,
        });
        notifyDiaryChangedSoon();
        const notice =
          `已导入为新思考画板「${res.board.title}」（${res.node_count} 张语义卡片）` +
          (res.suggest_ai_extract ? '；检测到为报告型 Markdown，可在画板内触发 AI 提炼。' : '');
        if (onQueueFlashMessage) onQueueFlashMessage(res.board.board_id, notice);
        else setMessage(notice);
        navigate(`/write?board=${encodeURIComponent(res.board.board_id)}`);
      } catch (err: unknown) {
        const errorMessage = err instanceof Error ? err.message : '导入思考画板失败';
        if (alive.current) {
          setMessage(errorMessage);
        }
        throw err instanceof Error ? err : new Error(errorMessage);
      } finally {
        if (alive.current) {
          setBoardIoBusy(false);
        }
      }
    },
    [boardIoBusy, navigate, notifyDiaryChangedSoon, onQueueFlashMessage],
  );

  const materializeGraphWithPinnedPositions = useCallback(() => {
    const pinned = thinking.pinnedPositions;
    if (!pinned || Object.keys(pinned).length === 0) return thinking.graph;
    return {
      ...thinking.graph,
      nodes: thinking.graph.nodes.map((node) => {
        const p = pinned[node.id];
        return p ? { ...node, x: p.x, y: p.y } : node;
      }),
    };
  }, [thinking.graph, thinking.pinnedPositions]);

  const handleExportBoardFormat = useCallback(
    async (
      format: BoardExportFormat,
      includeCandidates: boolean,
      svgTheme: SvgExportTheme = 'adaptive',
    ) => {
      if (boardIoBusy) return;
      setBoardIoBusy(true);
      const displayTitle = isBoardMode ? boardTitle : `${date} 思考图谱`;
      try {
        if (format === 'svg' || format === 'png') {
          const isDark =
            document.documentElement.dataset.theme === 'dark' ||
            document.documentElement.classList.contains('dark');
          const exportMeta = await exportGraphAsSvgOrPng(format, {
            graph: displayedGraph,
            title: displayTitle,
            pinnedPositions: thinking.pinnedPositions,
            layoutMode,
            includeCandidates,
            dark: isDark,
            svgTheme,
            nodeReferences: thinking.nodeReferences,
          });
          setMessage(
            format === 'png' && exportMeta.downscaled
              ? `已导出 PNG 图像（画板较大，已缩放至 ${Math.round(exportMeta.scale * 100)}%，如需无损放大建议导出 SVG）`
              : `已导出 ${format.toUpperCase()} 图像`,
          );
          return;
        }
        if (isApiAvailable()) {
          const { blob, filename } = await exportLiveThinkingGraphFile({
            format,
            diaryId: thinkingDiaryId,
            title: displayTitle,
            body: current.current.body,
            graph: materializeGraphWithPinnedPositions(),
            mood,
            energy,
            includeCandidates,
            svgTheme,
          });
          triggerBlobDownload(blob, filename);
          setMessage(`已导出 ${filename}`);
          return;
        }
        if (format === 'dossier') {
          const md = buildClientResearchDossier({
            title: displayTitle,
            body: current.current.body,
            graph: thinking.graph,
            includeCandidates,
          });
          const fname = `${sanitizeFileStem(displayTitle)}.dossier.md`;
          triggerBlobDownload(new Blob([md], { type: 'text/markdown;charset=utf-8' }), fname);
          setMessage(`已导出 ${fname}`);
          return;
        }
        if (format === 'json') {
          const payload = JSON.stringify(
            {
              schema_version: 1,
              format: 'pensieve-board',
              exported_at: new Date().toISOString(),
              title: displayTitle,
              body: current.current.body,
              graph: materializeGraphWithPinnedPositions(),
            },
            null,
            2,
          );
          triggerBlobDownload(
            new Blob([payload], { type: 'application/json;charset=utf-8' }),
            `${sanitizeFileStem(displayTitle)}.pensieve-board.json`,
          );
          setMessage('已导出原生思考图谱 JSON');
          return;
        }
        if (boardId) {
          const { blob, filename } = await exportThinkingBoardFile(boardId, {
            format,
            includeCandidates,
            svgTheme,
          });
          triggerBlobDownload(blob, filename);
          setMessage(`已导出 ${filename}`);
          return;
        }
      } catch (err: unknown) {
        const errorMessage = err instanceof Error ? err.message : '导出失败';
        setMessage(errorMessage);
        throw err instanceof Error ? err : new Error(errorMessage);
      } finally {
        setBoardIoBusy(false);
      }
    },
    [
      boardId,
      boardIoBusy,
      boardTitle,
      date,
      displayedGraph,
      energy,
      isBoardMode,
      layoutMode,
      materializeGraphWithPinnedPositions,
      mood,
      thinking.graph,
      thinking.nodeReferences,
      thinking.pinnedPositions,
      thinkingDiaryId,
    ],
  );

  const handlePreviewBoardExport = useCallback(
    async (
      format: PreviewableExportFormat,
      opts: { includeCandidates: boolean; svgTheme: SvgExportTheme },
    ): Promise<ExportPreviewPayload> => {
      const displayTitle = isBoardMode ? boardTitle : `${date} 思考图谱`;
      const stem = sanitizeFileStem(displayTitle);
      if (format === 'svg') {
        const isDark =
          document.documentElement.dataset.theme === 'dark' ||
          document.documentElement.classList.contains('dark');
        const { svg } = buildGraphSvgMarkup({
          graph: displayedGraph,
          title: displayTitle,
          pinnedPositions: thinking.pinnedPositions,
          layoutMode,
          includeCandidates: opts.includeCandidates,
          dark: isDark,
          svgTheme: opts.svgTheme,
          nodeReferences: thinking.nodeReferences,
        });
        return {
          format: 'svg',
          filename: `${stem}.svg`,
          mimeType: 'image/svg+xml;charset=utf-8',
          content: svg,
        };
      }
      if (isApiAvailable()) {
        const { blob, filename } = await exportLiveThinkingGraphFile({
          format,
          diaryId: thinkingDiaryId,
          title: displayTitle,
          body: current.current.body,
          graph: materializeGraphWithPinnedPositions(),
          mood,
          energy,
          includeCandidates: opts.includeCandidates,
          svgTheme: opts.svgTheme,
        });
        return {
          format,
          filename,
          mimeType: blob.type || 'text/markdown;charset=utf-8',
          content: await blob.text(),
        };
      }
      return {
        format: 'dossier',
        filename: `${stem}.dossier.md`,
        mimeType: 'text/markdown;charset=utf-8',
        content: buildClientResearchDossier({
          title: displayTitle,
          body: current.current.body,
          graph: thinking.graph,
          includeCandidates: opts.includeCandidates,
        }),
      };
    },
    [
      boardTitle,
      date,
      displayedGraph,
      energy,
      isBoardMode,
      layoutMode,
      materializeGraphWithPinnedPositions,
      mood,
      thinking.graph,
      thinking.nodeReferences,
      thinking.pinnedPositions,
      thinkingDiaryId,
    ],
  );

  const handleSynthesizeToDiary = useCallback(async () => {
    if (synthesizing || !isApiAvailable()) return;
    setSynthesizing(true);
    try {
      const res = await thinking.synthesizeToMarkdown(true);
      if (!res.markdown.trim()) {
        setMessage('画布中暂无已采纳的个人思考节点可供汇编（纯外部文献与待确认候选已自动隔离）。');
        return;
      }
      const before = current.current.body;
      const after = before.trim()
        ? `${before.trimEnd()}\n\n---\n\n${res.markdown}`
        : res.markdown;
      setUndo({ before, after, spans: [...current.current.spans] });
      change(after, [...current.current.spans]);
      thinking.setFocusedNodeId(null);
      if (!podExpandedRef.current) setPodExpanded(true);
      setMessage(
        `已按拓扑汇编 ${res.included_node_ids.length} 张个人思考卡到正文` +
          (res.excluded_reference_count > 0
            ? `（已隔离 ${res.excluded_reference_count} 条外部文献摘录）`
            : ''),
      );
    } catch (err: unknown) {
      setMessage(err instanceof Error ? err.message : '汇编正文失败');
    } finally {
      setSynthesizing(false);
    }
  }, [synthesizing, thinking, change, setPodExpanded]);

  useEffect(() => {
    if (!ready || !attachDocId || !isApiAvailable()) return;
    if (handledAttachDocRef.current === attachDocId) return;
    handledAttachDocRef.current = attachDocId;
    onConsumeAttachDoc?.();
    void (async () => {
      try {
        markEdited();
        const res = await thinking.attachReference({
          parent_node_id: null,
          doc_id: attachDocId,
          role: 'source_node',
          create_source_node: true,
        });
        const createdSourceOp = res.ops.find(
          (op): op is Extract<typeof op, { op: 'upsert_node' }> =>
            op.op === 'upsert_node' && op.kind === 'source',
        );
        if (createdSourceOp) {
          thinking.setFocusedNodeId(createdSourceOp.id);
          if (!podExpandedRef.current) setPodExpanded(true);
        }
        setMessage('已从资料库挂载文献源节点，可直接围绕该资料发散拆解。');
      } catch (err: unknown) {
        setMessage(err instanceof Error ? err.message : '挂载资料库文献失败');
      }
    })();
  }, [ready, attachDocId, onConsumeAttachDoc, markEdited, thinking, setPodExpanded]);

  useEffect(() => {
    if (isBoardMode || !ready || !isApiAvailable()) {
      setRevisions([]);
      setRevisionsOpen(false);
      setExpandedRevisionId(null);
      return;
    }
    const diaryId = current.current.diaryId;
    if (!diaryId) {
      setRevisions([]);
      setExpandedRevisionId(null);
      return;
    }
    const controller = new AbortController();
    void listDiaryRevisions(diaryId, controller.signal)
      .then((items) => {
        if (!controller.signal.aborted) setRevisions(items);
      })
      .catch(() => {});
    return () => controller.abort();
  }, [isBoardMode, ready, date, jobId, jobSucceeded]);

  const handleToggleRevisionPreview = useCallback(
    async (revisionId: string) => {
      if (expandedRevisionId === revisionId) {
        setExpandedRevisionId(null);
        return;
      }
      setExpandedRevisionId(revisionId);
      if (revisionBodies[revisionId] !== undefined) return;
      const diaryId = current.current.diaryId;
      if (!diaryId || !isApiAvailable()) return;
      setRevisionLoadingId(revisionId);
      try {
        const detail = await getDiaryRevisionDetail(diaryId, revisionId);
        setRevisionBodies((prev) => ({ ...prev, [revisionId]: detail.raw_text }));
      } catch (err: unknown) {
        setMessage(err instanceof Error ? err.message : '读取历史修订原文失败');
      } finally {
        setRevisionLoadingId((prev) => (prev === revisionId ? null : prev));
      }
    },
    [expandedRevisionId, revisionBodies],
  );

  const flush = useCallback(async (): Promise<void> => {
    while (inFlight.current) { await inFlight.current; }
    if (blocked.current || !isApiAvailable()) return;
    if (boardId) {
      const runBoard = async () => {
        while (
          alive.current &&
          !blocked.current &&
          (current.current.body !== current.current.baseBody ||
            (current.current.title ?? DEFAULT_BOARD_TITLE) !== (current.current.baseTitle ?? DEFAULT_BOARD_TITLE))
        ) {
          const body = current.current.body;
          const prevBaseTitle = current.current.baseTitle ?? DEFAULT_BOARD_TITLE;
          const sentTitleDirty = (current.current.title ?? DEFAULT_BOARD_TITLE) !== prevBaseTitle;
          const nextTitle = (current.current.title ?? '').trim() || DEFAULT_BOARD_TITLE;
          setSaveState('saving');
          try {
            const payload: {
              title?: string;
              body: string;
              mood: string | null;
              energy: string | null;
            } = {
              body,
              mood: current.current.mood ?? null,
              energy: current.current.energy ?? null,
            };
            if (sentTitleDirty) {
              payload.title = nextTitle;
            }
            const saved = await updateThinkingBoard(boardId, payload);
            if (!alive.current) return;
            current.current.baseBody = saved.body;
            const userEditedTitleDuringSave =
              !sentTitleDirty &&
              (current.current.title ?? DEFAULT_BOARD_TITLE) !== prevBaseTitle;
            const titleChangedOnServer = saved.title !== prevBaseTitle;
            current.current.baseTitle = saved.title;
            if (!userEditedTitleDuringSave) {
              current.current.title = saved.title;
              setBoardTitle(saved.title);
            }
            stateDirtyRef.current = false;
            if (persist()) {
              const clean = current.current.body === saved.body && (current.current.title ?? '') === saved.title;
              setSaveState(clean ? 'saved' : 'dirty');
            }
            if (titleChangedOnServer) {
              onDiaryReadyRef.current?.();
            } else {
              notifyDiaryChangedSoon();
            }
          } catch {
            setSaveState(!isLocalDesktop && !isApiAvailable() ? 'offline' : 'error');
            return;
          }
        }
      };
      const promise = runBoard();
      inFlight.current = promise;
      try { await promise; } finally { if (inFlight.current === promise) inFlight.current = null; }
      return;
    }
    const run = async () => {
      while (alive.current && !blocked.current && current.current.body !== current.current.baseBody) {
        const body = current.current.body;
        setSaveState('saving');
        try {
          if (!current.current.diaryId) {
            const diary = await ensureDiary(date);
            if (!alive.current) return;
            if (!diary.draft) throw new Error('未能读取日记草稿，请重试');
            acceptServerDraft(diary.id, diary.draft);
            continue;
          }
          const draft = await saveDraft(current.current.diaryId!, body, current.current.version);
          current.current.version = draft.draft_version;
          current.current.baseBody = body;
          if (persist()) setSaveState(current.current.body === body ? 'saved' : 'dirty');
          if (stateDirtyRef.current && current.current.diaryId) {
            void saveDiaryState(current.current.diaryId, {
              mood: current.current.mood ?? null,
              energy: current.current.energy ?? null,
            })
              .then(() => {
                stateDirtyRef.current = false;
              })
              .catch(() => {});
          }
          notifyDiaryChangedSoon();
        } catch (error) {
          const err = error as ConflictError;
          if (err.status === 409) {
            // 409 一律按冲突暂停自动同步：即使未附带服务器草稿，也不能静默覆盖它
            blocked.current = true; setSaveState('conflict');
            if (err.serverDraft) {
              setConflict(err.serverDraft);
            } else {
              setMessage('服务器草稿版本已变化但未能取得其内容，请刷新页面获取最新草稿后再继续。');
            }
            return;
          }
          // 区分网络中断与其他失败：断网显示“离线”，其余给出明确的失败状态与重试入口
          setSaveState(!isLocalDesktop && (err.status === 0 || !isApiAvailable()) ? 'offline' : 'error');
          return;
        }
      }
    };
    const promise = run(); inFlight.current = promise;
    try { await promise; } finally { if (inFlight.current === promise) inFlight.current = null; }
  }, [boardId, date, persist, acceptServerDraft, onDiaryReady]);

  useEffect(() => {
    alive.current = true;
    let cancelled = false;
    const connect = async () => {
      if (boardId) {
        try {
          const detail = await fetchThinkingBoard(boardId);
          if (cancelled) return;
          setBoardMissing(false);
          const local = current.current;
          const bodyDirty = local.body !== local.baseBody;
          const titleDirty = (local.title ?? '') !== (local.baseTitle ?? '');
          local.diaryId = detail.board_id;
          if (!bodyDirty) {
            local.body = detail.body;
            setText(detail.body);
            syncCellsFromBody(detail.body, local.cells);
          }
          if (!titleDirty) {
            local.title = detail.title;
            setBoardTitle(detail.title);
          }
          local.baseBody = detail.body;
          local.baseTitle = detail.title;
          if (detail.mood !== null || detail.energy !== null || (!local.mood && !local.energy)) {
            local.mood = detail.mood;
            local.energy = detail.energy;
            setMood(detail.mood);
            setEnergy(detail.energy);
          }
          if (persist()) {
            const clean = local.body === detail.body && (local.title ?? '') === detail.title;
            setSaveState(clean ? 'saved' : 'dirty');
          }
          setReady(true);
        } catch (err: unknown) {
          if (cancelled) return;
          const status = err && typeof err === 'object' && 'status' in err ? Number((err as { status?: unknown }).status) : 0;
          if (status === 404) {
            blocked.current = true;
            setBoardMissing(true);
            setSaveState('error');
            setReady(true);
            return;
          }
          if (persist()) {
            setSaveState('offline');
            setReady(true);
          }
        }
        return;
      }
      try {
        const today = await getTodayDiary(date);
        if (cancelled) return;
        if (today.state) {
          const serverMood = today.state.mood ?? null;
          const serverEnergy = today.state.energy ?? null;
          if (serverMood !== null || serverEnergy !== null || (!current.current.mood && !current.current.energy)) {
            current.current.mood = serverMood;
            current.current.energy = serverEnergy;
            setMood(serverMood);
            setEnergy(serverEnergy);
          }
        }
        if (today.diary && today.draft) {
          acceptServerDraft(today.diary.id, today.draft);
        } else {
          // Opening an empty day must leave a new database available for backup restore.
          const local = current.current;
          local.diaryId = today.diary?.id ?? null;
          local.version = null; local.baseBody = '';
          if (persist()) setSaveState(local.body ? 'dirty' : 'saved');
        }
        setReady(true);
      } catch { if (!cancelled && persist()) { setSaveState('offline'); setReady(true); } }
    };
    void connect();
    const onOnline = () => { setOnline(true); void connect().then(() => flush()); };
    const onOffline = () => { setOnline(false); if (!isApiAvailable() && persist()) setSaveState('offline'); };
    window.addEventListener('online', onOnline); window.addEventListener('offline', onOffline);
    return () => { cancelled = true; alive.current = false; window.removeEventListener('online', onOnline); window.removeEventListener('offline', onOffline); };
  }, [boardId, date, flush, persist, acceptServerDraft, onDiaryReady]);

  useEffect(() => {
    if (!ready || !isApiAvailable()) return;
    let refreshTimer: number | null = null;
    const events = openEventStream();
    const onSyncNotify = () => {
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      refreshTimer = window.setTimeout(() => {
        refreshTimer = null;
        if (blocked.current || submitting || inFlight.current) return;
        const local = current.current;
        if (local.body !== local.baseBody) return;
        if (boardId) {
          void fetchThinkingBoard(boardId)
            .then((detail) => {
              if (!alive.current || local.body !== local.baseBody) return;
              local.body = detail.body;
              local.baseBody = detail.body;
              local.title = detail.title;
              local.baseTitle = detail.title;
              setText(detail.body);
              syncCellsFromBody(detail.body);
              setBoardTitle(detail.title);
              persist();
              onDiaryReady?.();
            })
            .catch(() => {});
          return;
        }
        void getTodayDiary(date)
          .then((today) => {
            if (!alive.current || local.body !== local.baseBody) return;
            if (today.diary && today.draft) {
              acceptServerDraft(today.diary.id, today.draft);
              onDiaryReady?.();
            }
          })
          .catch(() => {});
      }, 420);
    };
    events.addEventListener('sync_changed', onSyncNotify);
    events.addEventListener('resync_required', onSyncNotify);
    return () => {
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      events.close();
    };
  }, [ready, boardId, date, submitting, persist, acceptServerDraft, onDiaryReady]);

  useEffect(() => {
    if (!ready || !isApiAvailable() || blocked.current || submitting || composing) return;
    const timer = window.setTimeout(() => void flush(), 1200);
    return () => window.clearTimeout(timer);
  }, [text, boardTitle, ready, online, submitting, composing, flush, conflict]);

  useEffect(() => {
    if (!jobId) return;
    let stopped = false;
    let timer: number;
    const check = async () => {
      try {
        const job = await getJob(jobId);
        if (stopped) return;
        if (['succeeded', 'failed', 'stale', 'cancelled'].includes(job.status)) {
          setMessage(job.status === 'succeeded' ? '整理完成，可以去答题确认结果' : job.error_detail ?? '原文已更新，请重新整理最新记录');
          setJobFailed(job.status === 'failed');
          setJobSucceeded(job.status === 'succeeded');
          if (job.status !== 'failed') { current.current.jobId = null; persist(); setJobId(null); }
          return;
        }
        setMessage('记录已保存，正在整理');
      } catch { if (!stopped) setMessage('记录已保存，连接恢复后继续查看整理结果'); }
      if (!stopped) timer = window.setTimeout(() => void check(), 2500);
    };
    const events = openEventStream();
    const onEvent = () => { window.clearTimeout(timer); void check(); };
    events.addEventListener('job', onEvent);
    void check();
    return () => { stopped = true; window.clearTimeout(timer); events.close(); };
  }, [jobId, persist]);

  async function submit() {
    if (!ready || submitting || scrubCkpt || comparePair) return;
    if (isBoardMode) {
      if (boardMissing) return;
      setSubmitting(true);
      try {
        await flush();
        await thinking.saveCheckpointNow();
        setMessage('思考画板正文与当前检查点已保存');
        onDiaryReady?.();
      } catch (err: unknown) {
        setMessage(err instanceof Error ? err.message : '保存检查点失败，请重试');
      } finally {
        setSubmitting(false);
      }
      return;
    }
    if (blocked.current) { setMessage('存在两个版本，请先在下方处理冲突，再完成记录。'); return; }
    if (!text.trim()) { setValidationShown(true); setMessage(''); return; }
    setValidationShown(false); setJobSucceeded(false);
    if (!isApiAvailable()) { setMessage('内容已留在此设备，联网后再完成记录'); return; }
    setSubmitting(true); setMessage('正在保存记录…');
    try {
      await flush();
      if (blocked.current) { setMessage('存在两个版本，请先处理冲突，再完成记录。'); return; }
      if (!current.current.diaryId || current.current.body !== current.current.baseBody) { setMessage('同步失败，本次尚未提交。内容已留在此设备，请检查网络后再试。'); return; }
      const requiresNetworkModel =
        isLocalDesktop &&
        !navigator.onLine &&
        thinking.capabilities.primary_is_local === false &&
        !thinking.capabilities.mock_mode;
      if (requiresNetworkModel) { setMessage('已保存到本机，联网后再整理'); return; }
      const result = await submitDiary(
        current.current.diaryId,
        current.current.body,
        current.current.version,
        current.current.spans,
        'freeform',
      );
      current.current.version = result.draft.draft_version;
      current.current.baseBody = result.draft.body;
      current.current.jobId = result.job_id; persist();
      setJobFailed(false); setJobId(result.job_id); setMessage('记录已保存，正在整理');
      playUiSound('milestone');
    } catch (error) {
      const err = error as ConflictError;
      if (err.status === 409 && err.serverDraft) { blocked.current = true; setConflict(err.serverDraft); setSaveState('conflict'); }
      const problems = (error as { problems?: string[] }).problems;
      setMessage(problems?.length ? `暂时无法整理：${problems.join('；')}` : err.message ?? '提交失败，请重试');
    } finally { setSubmitting(false); }
  }

  const handleMergeBoardToTodayDiary = useCallback(async () => {
    if (!isBoardMode || mergingToDiary || !isApiAvailable()) return;
    setMergingToDiary(true);
    try {
      await flush();
      let synthesized = '';
      if (thinking.graph.nodes.length > 0) {
        try {
          const syn = await thinking.synthesizeToMarkdown(true);
          synthesized = syn.markdown.trim();
        } catch {
          synthesized = '';
        }
      }
      const rawBoardBody = current.current.body.trim();
      const titleLine = `### ${(current.current.title ?? boardTitle).trim() || '思考画板'}`;
      const bodyPart =
        rawBoardBody && synthesized && !rawBoardBody.includes(synthesized)
          ? `${rawBoardBody}\n\n${synthesized}`
          : rawBoardBody || synthesized;
      if (!bodyPart) {
        setMessage('当前思考画板尚无正文或已确认的个人节点可供汇入今日日记。');
        return;
      }
      const block = `${titleLine}\n\n${bodyPart}`;
      const todayStr = localDate();
      const ensured = await ensureDiary(todayStr);
      const prevBody = (ensured.draft?.body ?? ensured.content ?? '').trimEnd();
      const nextBody = prevBody ? `${prevBody}\n\n---\n\n${block}` : block;
      const saved = await saveDraft(
        ensured.id,
        nextBody,
        ensured.draft?.draft_version ?? 0,
      );
      try {
        const targetKey = writingDraftKey(todayStr);
        const existingLocal = readLocal(targetKey);
        localStorage.setItem(
          targetKey,
          JSON.stringify({
            body: saved.body,
            baseBody: saved.body,
            version: saved.draft_version,
            diaryId: ensured.id,
            spans: existingLocal?.spans ?? [],
            jobId: existingLocal?.jobId ?? null,
            mood: existingLocal?.mood ?? null,
            energy: existingLocal?.energy ?? null,
          }),
        );
      } catch {
        // localStorage 不可写时导航后仍会从服务端恢复最新草稿
      }
      recordLastEditedThinkingRoute(`/write?date=${todayStr}`);
      onDiaryReady?.();
      navigate(`/write?date=${encodeURIComponent(todayStr)}`);
    } catch (err: unknown) {
      setMessage(err instanceof Error ? err.message : '汇入今日日记失败，请重试');
    } finally {
      setMergingToDiary(false);
    }
  }, [isBoardMode, mergingToDiary, flush, thinking, boardTitle, onDiaryReady, navigate]);

  const { resetAllPins } = thinking;
  const handleResetAllPins = useCallback(() => {
    markEdited();
    resetAllPins();
  }, [markEdited, resetAllPins]);

  function resolve(loadServer: boolean) {
    if (!conflict) return;
    // Keep both original copies before the user explicitly resolves the conflict.
    try { localStorage.setItem(`${cacheKey}:conflict:${Date.now()}`, JSON.stringify({ local: current.current.body, server: conflict })); }
    catch { setMessage('无法保存冲突副本，请先复制正文'); return; }
    if (!loadServer && !merging) { mergeStartBody.current = current.current.body; setMerging(true); return; }
    if (!loadServer && current.current.body === mergeStartBody.current) {
      // 二次点击即覆盖服务器草稿：要求用户确实把需要保留的内容合并进正文
      setMessage('正文尚未改动：请先把服务器副本中需要保留的内容合并进正文，再确认保存。');
      return;
    }
    mergeStartBody.current = null;
    current.current.version = conflict.draft_version;
    current.current.baseBody = conflict.body;
    if (loadServer) change(conflict.body, []);
    blocked.current = false; setMerging(false); setConflict(null);
    if (persist()) setSaveState(loadServer ? 'saved' : 'dirty');
    if (!loadServer) void flush();
  }

  function submitLabel(): string {
    if (!ready) return '正在恢复记录…';
    if (submitting) return '正在保存…';
    return isBoardMode ? '保存检查点' : '完成记录';
  }
  const labels: Record<SaveState, string> = { loading: '正在恢复记录', dirty: '已保存到此设备，等待同步', saving: '正在同步', saved: isLocalDesktop ? '已保存到本机' : '已保存', offline: '已保存到此设备，联网后同步', conflict: '存在两个版本，自动同步已暂停', error: '同步失败，内容已留在此设备，请重试', 'storage-error': '本地保存失败，请保持页面打开并复制正文' };
  const submitKey = `${navigator.platform.includes('Mac') ? '⌘' : 'Ctrl'} ↵`;
  const podToggleKey = `${navigator.platform.includes('Mac') ? '⌘' : 'Ctrl'}\\`;
  const wordCount = useMemo(() => countDisplayWords(displayedText), [displayedText]);
  const stateHeaderChipNode = (
    <button
      type="button"
      className={`floating-pod-state-chip-trigger nodrag${mood || energy ? ' is-filled' : ''}${statePickerOpen ? ' is-open' : ''}`}
      aria-expanded={statePickerOpen}
      aria-label="记录此刻心情与精力状态"
      title="可选：记录此刻心情与精力（不污染正文）"
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => {
        e.stopPropagation();
        setStatePickerOpen((open) => !open);
      }}
    >
      {mood || energy
        ? [mood ? `心情·${mood}` : '', energy ? `精力·${energy}` : ''].filter(Boolean).join(' ')
        : '+ 状态'}
    </button>
  );

  const stateBarNode = statePickerOpen ? (
    <div className="floating-pod-state-bar" aria-label="今日状态记录">
      <div className="floating-pod-state-picker">
        <div className="floating-pod-state-group" role="group" aria-label="心情选择">
          <span className="floating-pod-state-label">心情</span>
          {MOOD_OPTIONS.map((opt) => {
            const selected = mood === opt;
            return (
              <button
                key={opt}
                type="button"
                className={`floating-pod-state-chip${selected ? ' is-selected' : ''}`}
                aria-pressed={selected}
                onClick={() => updateDiaryState(selected ? null : opt, energy)}
              >
                {opt}
              </button>
            );
          })}
        </div>
        <div className="floating-pod-state-group" role="group" aria-label="精力选择">
          <span className="floating-pod-state-label">精力</span>
          {ENERGY_OPTIONS.map((opt) => {
            const selected = energy === opt;
            return (
              <button
                key={opt}
                type="button"
                className={`floating-pod-state-chip${selected ? ' is-selected' : ''}`}
                aria-pressed={selected}
                onClick={() => updateDiaryState(mood, selected ? null : opt)}
              >
                {opt}
              </button>
            );
          })}
          {(mood || energy) ? (
            <button
              type="button"
              className="floating-pod-state-clear"
              onClick={() => updateDiaryState(null, null)}
            >
              清空
            </button>
          ) : null}
        </div>
      </div>
    </div>
  ) : null;
  const conflictNode = conflict ? (
    <div className="conflict-panel conflict-panel--floating" role="alert">
      <p>另一台设备保存了不同内容。两个副本都会保留，选择后才继续同步。</p>
      <details open={merging}><summary>查看服务器副本</summary><pre>{conflict.body}</pre></details>
      <div className="conflict-actions">
        <button onClick={() => resolve(false)}>{merging ? '确认合并并保存' : '保留当前副本并手动合并'}</button>
        <button onClick={() => resolve(true)}>加载服务器版本并保留本地副本</button>
      </div>
    </div>
  ) : null;

  return (
    <div
      ref={stageRef}
      className={`write-page thinking-stage${podExpanded ? '' : ' thinking-stage--pod-minimized'}${hasRightRail ? ' thinking-stage--has-right-rail' : ''}`}
      style={
        hasRightRail
          ? ({ '--tg-right-rail-reserve': `${rightRailReservePx}px` } as CSSProperties)
          : undefined
      }
    >
      <ThinkingGraphPane
        fullScreenStage
        safeViewportInsets={effectiveSafeInsets}
        graph={displayedGraph}
        rawText={displayedText}
        telemetry={thinking.telemetry}
        capabilities={thinking.capabilities}
        layoutMode={layoutMode}
        onLayoutModeChange={handleLayoutModeChange}
        pinnedPositions={thinking.pinnedPositions}
        onPinPosition={comparePair ? () => {} : thinking.pinPosition}
        onUnlockPin={comparePair ? () => {} : thinking.unlockPin}
        onResetAllPins={comparePair ? undefined : handleResetAllPins}
        hoveredNodeId={hoveredNodeId}
        onHoverNode={setHoveredNodeId}
        selectedNodeId={selectedNodeId}
        onClearSelection={() => setSelectedNodeId(null)}
        onExitFocusNode={() => thinking.setFocusedNodeId(null)}
        cursorMatchedNodeId={cursorMatchedNodeId}
        highlightedNodeIds={highlightedNodeIds}
        onSelectNode={handleSelectGraphNode}
        onEditNode={comparePair ? undefined : handleEditGraphNode}
        onAcceptGhost={handleAcceptGhost}
        focusedNodeId={comparePair ? null : thinking.focusedNodeId}
        generationFocus={thinking.generationFocus}
        diverging={thinking.diverging}
        collapsedNodeIds={comparePair ? EMPTY_STRING_SET : thinking.collapsedNodeIds}
        nodeReferences={thinking.nodeReferences}
        onFocusDiverge={handleFocusDivergeNode}
        onQuickDiverge={handleQuickDivergeNode}
        onAttachReference={handleOpenAttachDialog}
        onAskNode={handleOpenAskNode}
        onStartTour={() => {
          if (tour.isTourOpen) {
            tour.stopTour();
          } else {
            tour.startTour();
          }
        }}
        tourActive={tour.isTourOpen}
        tourFocusRequest={tour.focusRequest}
        tourHighlightedNodeIds={tourHighlightedSet}
        onTourUserPan={tour.pauseForUserPan}
        onOpenReference={handleOpenReferenceReader}
        onNavigateBoardPortal={(route) => navigate(route)}
        onToggleCollapse={handleToggleCollapseNode}
        onSetCollapsedNodes={thinking.setBatchCollapsedNodes}
        onAddManualNode={
          comparePair
            ? undefined
            : async (input) => {
                markEdited();
                const createdId = await thinking.addManualChildNode(input);
                if (createdId) {
                  setSelectedNodeId(createdId);
                }
                return createdId;
              }
        }
        onAdoptCandidate={(node, cont) => {
          markEdited();
          void handleAdoptCandidate(node, cont);
        }}
        onCandidateAction={(node, intent) => {
          markEdited();
          void handleCandidateAction(node, intent);
        }}
        onPreferOption={
          comparePair || scrubCkpt
            ? undefined
            : (node) => {
                markEdited();
                void handlePreferOptionNode(node);
              }
        }
        onWeighIssue={comparePair || scrubCkpt ? undefined : handleWeighIssueNode}
        onInsertNodeToBody={handleInsertNodeToBody}
        onDismissCandidate={(nodeId) => {
          markEdited();
          candidateDraftsRef.current.delete(nodeId);
          if (thinking.focusedNodeId === nodeId) {
            thinking.setFocusedNodeId(null);
          }
          thinking.dismissCandidateNode(nodeId);
        }}
        onDeleteNode={
          comparePair
            ? undefined
            : (nodeId, options) => {
                markEdited();
                const removed = computeDeleteNodeImpact(
                  thinking.graph,
                  nodeId,
                  Boolean(options?.cascade),
                ).removedIds;
                for (const rid of removed) candidateDraftsRef.current.delete(rid);
                setHoveredNodeId((prev) => (prev && removed.has(prev) ? null : prev));
                setSelectedNodeId((prev) => (prev && removed.has(prev) ? null : prev));
                void thinking.deleteNode(nodeId, options);
              }
        }
        weighedOptionNodeIds={weighedOptionNodeIds}
        onSynthesizeToDiary={() => void handleSynthesizeToDiary()}
        synthesizing={synthesizing}
        headerExtraSlot={
          <>
            {(() => {
              for (const nd of displayedGraph.nodes) {
                const back = extractBoardPortalLinks(nd.note).find(
                  (p) => p.direction === 'to_parent',
                );
                if (back) {
                  return (
                    <button
                      key={back.route}
                      type="button"
                      className="tg-board-portal-pill tg-board-portal-pill--to_parent"
                      data-testid="board-header-back-portal-btn"
                      title="一键返回拆分前的父画板对应入口节点"
                      onClick={() => navigate(back.route)}
                    >
                      <span>{back.label}</span>
                    </button>
                  );
                }
              }
              return null;
            })()}
            <BoardIoMenu
              hasNodes={thinking.graph.nodes.length > 0}
              hasCommittedNodes={thinking.graph.nodes.some(
                (n) => n.stage !== 'candidate' && n.kind !== 'ghost_question',
              )}
              busy={boardIoBusy}
              onImportFile={isApiAvailable() ? handleImportBoardFile : undefined}
              onExportFormat={handleExportBoardFormat}
              onPreviewFormat={handlePreviewBoardExport}
            />
          </>
        }
        previewDimmedNodeIds={previewDimmedNodeIds}
        previewTargetNodeIds={previewTargetNodeIds}
        branchDiffByNodeId={branchDiffResult?.diffByNodeId}
        branchDiffHudSlot={
          comparePair ? (
            <Suspense fallback={null}>
              <BranchDiffHud
                baseLabel={compareEndpointLabels.baseLabel}
                targetLabel={compareEndpointLabels.targetLabel}
                loading={Boolean(branchDiffState?.loading)}
                counts={
                  branchDiffResult?.counts ??
                  ({
                    totalDiffs: 0,
                    added: 0,
                    removed: 0,
                    modified: 0,
                    reparented: 0,
                    unchanged: 0,
                  } satisfies CheckpointGraphDiffSummaryCounts)
                }
                filter={diffFilter}
                filteredCount={filteredDiffIds.length}
                activeDiffIndex={clampedDiffIdx}
                selectedNode={selectedGraphNode}
                selectedDiffInfo={
                  selectedGraphNode && branchDiffResult
                    ? (branchDiffResult.diffByNodeId.get(selectedGraphNode.id) ?? null)
                    : null
                }
                canCherryPickSelected={Boolean(
                  (comparePair.baseCkptId === 'HEAD' ||
                    comparePair.baseCkptId === thinking.activeCkptId) &&
                    selectedGraphNode &&
                    selectedGraphNode.kind !== 'ghost_question',
                )}
                statusNotice={diffAdoptedNotice}
                onFilterChange={(next) => {
                  setDiffFilter(next);
                  setDiffStepIdx(0);
                }}
                onStepDiff={handleStepBranchDiff}
                onSwapPair={() => {
                  setComparePair((prev) =>
                    prev
                      ? { baseCkptId: prev.targetCkptId, targetCkptId: prev.baseCkptId }
                      : null,
                  );
                  setDiffAdoptedNotice(null);
                  setDiffStepIdx(0);
                }}
                onCherryPickSelected={() => void handleCherryPickSelectedDiffNode()}
                onRestoreTarget={
                  comparePair.targetCkptId !== 'HEAD' &&
                  comparePair.targetCkptId !== thinking.activeCkptId
                    ? () => {
                        const tid = comparePair.targetCkptId;
                        setComparePair(null);
                        void handleRollbackWithCollapse(tid);
                      }
                    : undefined
                }
                onClose={() => setComparePair(null)}
              />
            </Suspense>
          ) : null
        }
        collapsingNodes={collapsingNodes}
        sidecarHints={thinking.sidecarHints}
        renderSidecarBadge={renderSidecarBadge}
        timelineSlot={
          thinking.checkpoints.length > 0 ? (
            <Suspense fallback={null}>
              <CheckpointTimeline
                checkpoints={thinking.checkpoints}
                activeCkptId={thinking.activeCkptId}
                previewCkptId={previewCkptId}
                compareTargetCkptId={comparePair?.targetCkptId ?? null}
                currentBody={text}
                onPreviewChange={setPreviewCkptId}
                onCompareCheckpoint={handleToggleCompareCheckpoint}
                onScrubChange={(cid) => {
                  if (cid) setComparePair(null);
                  setScrubCkptId(cid);
                }}
                onRollback={async (tid, note) => {
                  setComparePair(null);
                  return handleRollbackWithCollapse(tid, note);
                }}
                onScrubCommit={handleScrubCommit}
                onSaveCheckpoint={() => {
                  markEdited();
                  void thinking.saveCheckpointNow().then(() => {
                    if (boardId) onDiaryReady?.();
                  });
                }}
                savingCheckpoint={thinking.savingCheckpoint}
                canSaveCheckpoint={thinking.graph.nodes.length > 0}
                rollingBack={thinking.rollingBack || thinking.savingCheckpoint}
                reducedMotion={reducedMotion}
              />
            </Suspense>
          ) : null
        }
        hasTimeline={thinking.checkpoints.length > 0}
        onSaveCheckpoint={() => {
          markEdited();
          void thinking.saveCheckpointNow().then(() => {
            if (boardId) onDiaryReady?.();
          });
        }}
        savingCheckpoint={thinking.savingCheckpoint}
        onOpenProfileDrawer={() => setProfileDrawerOpen(true)}
        onLoadSampleBoard={
          comparePair || !isApiAvailable() ? undefined : handleLoadSampleBoard
        }
        loadingSampleBoard={seedingSampleBoard}
        onOpenModelSettings={handleOpenDesktopModelSettings}
        profileEnabled={profileSummary.profileEnabled}
        contextKbCount={profileSummary.contextKbCount}
        onEvaluateFormulaEquivalences={evaluateFormulaEquivalencesLazy}
        fitViewNonce={thinking.fitViewNonce + dockFitNonce + diffAutoFitNonce + scrubAutoFitNonce}
        windowActive={windowActive}
        reducedMotion={reducedMotion}
      />

      <DeletionUndoToast
        undo={thinking.deletionUndo}
        onUndo={(token) => {
          markEdited();
          void thinking.undoDelete(token);
        }}
        onDismiss={thinking.dismissDeletionUndo}
        reducedMotion={reducedMotion}
      />

      {profileDrawerOpen ? (
        <Suspense fallback={null}>
          <PersonalProfileDrawer
            open={profileDrawerOpen}
            onClose={() => setProfileDrawerOpen(false)}
            hasDiaryText={text.trim().length > 0}
            activeKb={thinking.telemetry.activeKb}
            defaultPreviewTopic={
              focusedNode?.label ??
              selectedGraphNode?.label ??
              (isBoardMode && boardTitle ? boardTitle : null) ??
              text.trim().split('\n')[0]?.slice(0, 120) ??
              ''
            }
            currentDiaryId={thinkingDiaryId}
            currentDiaryDate={isBoardMode ? null : date}
            reducedMotion={reducedMotion}
            onProfileSummaryChange={setProfileSummary}
            onApplyToCurrentDiary={() => void thinking.reanalyzeWithFreshProfile()}
            onOpenSourceDoc={openSourceDocumentInReader}
            onSpawnRecalledCandidate={async (item) => {
              markEdited();
              const spec = buildCandidateCardFromSidecarPreview(item);
              const anchorParentId =
                focusedNode?.id ?? selectedGraphNode?.id ?? thinking.graph.nodes[0]?.id ?? null;
              await thinking.addManualChildNode({
                parentNodeId: anchorParentId,
                kind: spec.kind,
                tag: spec.tag,
                icon: spec.icon,
                label: spec.label,
                note: spec.note,
                stage: 'candidate',
                personalEligible: false,
              });
            }}
          />
        </Suspense>
      ) : null}

      {attachDialogState.open ? (
        <Suspense fallback={null}>
          <AttachReferenceDialog
            open={attachDialogState.open}
            targetNode={attachDialogState.targetNode}
            onClose={() => setAttachDialogState({ open: false, targetNode: null })}
            onSubmit={async (params) => {
              markEdited();
              const res = await thinking.attachReference(params);
              const createdSourceOp = res.ops.find(
                (op): op is Extract<typeof op, { op: 'upsert_node' }> =>
                  op.op === 'upsert_node' && op.kind === 'source',
              );
              if (createdSourceOp) {
                thinking.setFocusedNodeId(createdSourceOp.id);
                if (!podExpandedRef.current) setPodExpanded(true);
              }
            }}
          />
        </Suspense>
      ) : null}

      {hasRightRail ? (
        <div
          ref={rightRailRef}
          className={`tg-right-assistant-rail${thinking.checkpoints.length > 0 ? ' has-timeline' : ''}${hasReader ? ' has-reader' : ''}${hasReaderConflict ? ' has-rail-tabs' : ''}${isReaderSplit ? ' is-reader-split' : ''}${!hasReaderConflict && hasTour && hasQa ? ' is-split' : ''}`}
          style={railTopPx !== null ? { top: `${railTopPx}px` } : undefined}
        >
          {hasReaderConflict ? (
            <div className="tg-right-rail-tabs" role="tablist" aria-label="右侧辅助面板切换">
              <div className="tg-right-rail-tab-group">
                {hasReader ? (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={isReaderSplit || effectiveRightRailTab === 'reader'}
                    className={`tg-right-rail-tab${!isReaderSplit && effectiveRightRailTab === 'reader' ? ' is-active' : ''}`}
                    onClick={() => {
                      setRightRailMode('tabbed');
                      setRightRailTab('reader');
                    }}
                  >
                    文献原文
                  </button>
                ) : null}
                {hasQa ? (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={isReaderSplit || effectiveRightRailTab === 'qa'}
                    className={`tg-right-rail-tab${!isReaderSplit && effectiveRightRailTab === 'qa' ? ' is-active' : ''}`}
                    onClick={() => {
                      setRightRailMode('tabbed');
                      setRightRailTab('qa');
                    }}
                  >
                    卡片提问
                  </button>
                ) : null}
                {hasTour ? (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={
                      (isReaderSplit && !hasQa) ||
                      (!isReaderSplit && effectiveRightRailTab === 'tour')
                    }
                    className={`tg-right-rail-tab${!isReaderSplit && effectiveRightRailTab === 'tour' ? ' is-active' : ''}`}
                    onClick={() => {
                      setRightRailMode('tabbed');
                      setRightRailTab('tour');
                    }}
                  >
                    AI 导读
                  </button>
                ) : null}
              </div>
              <button
                type="button"
                className={`tg-right-rail-mode-btn${isReaderSplit ? ' is-active' : ''}`}
                aria-pressed={isReaderSplit}
                title={isReaderSplit ? '切换为单面板叠放视图' : '上下分栏同时查看文献原文与对话'}
                onClick={() => setRightRailMode((prev) => (prev === 'split' ? 'tabbed' : 'split'))}
              >
                {isReaderSplit ? '叠放' : '分栏'}
              </button>
            </div>
          ) : null}

          <Suspense fallback={null}>
            {readerState.docId ? (
              <ReferenceReaderDrawer
                docId={readerState.docId}
                highlight={readerState.highlight}
                parentNodeId={readerState.parentNodeId}
                active={readerVisible}
                escapeActive={readerEscapeActive}
                returnFocusRef={readerReturnFocusRef}
                availableReferences={(() => {
                  const seen = new Set<string>();
                  const list: ReferenceReaderDocOption[] = [];
                  for (const ref of thinking.nodeReferences) {
                    if (ref.doc_id && !seen.has(ref.doc_id)) {
                      seen.add(ref.doc_id);
                      list.push({ docId: ref.doc_id, title: ref.title });
                    }
                  }
                  return list;
                })()}
                onSelectDoc={(nextDocId) =>
                  setReaderState((prev) => ({
                    ...prev,
                    docId: nextDocId,
                    highlight: null,
                  }))
                }
                onClose={() => setReaderState({ docId: null, highlight: null, parentNodeId: null })}
                onSpawnFromSelection={async ({
                  docId,
                  quote,
                  start,
                  end,
                  parentNodeId,
                  targetKind,
                  spawnLabel,
                  spawnTag,
                  spawnLatex,
                }) => {
                  markEdited();
                  const res = await thinking.attachReference({
                    parent_node_id: parentNodeId,
                    doc_id: docId,
                    role: targetKind && targetKind !== 'source' ? 'attached_ref' : 'source_node',
                    create_source_node: true,
                    spawn_card_kind: targetKind ?? 'source',
                    spawn_label: spawnLabel ?? null,
                    spawn_tag: spawnTag ?? null,
                    spawn_latex: spawnLatex ?? null,
                    anchor_quote: quote,
                    anchor_start: start,
                    anchor_end: end,
                  });
                  const createdNodeOp = res.ops.find(
                    (op): op is Extract<typeof op, { op: 'upsert_node' }> => op.op === 'upsert_node',
                  );
                  if (createdNodeOp) {
                    thinking.setFocusedNodeId(createdNodeOp.id);
                    if (!podExpandedRef.current) setPodExpanded(true);
                  }
                }}
              />
            ) : null}

            <ThinkingTourHud
              status={tour.status}
              steps={tour.steps}
              activeStepIndex={tour.activeStepIndex}
              streamDone={tour.streamDone}
              meta={tour.meta}
              errorMessage={tour.errorMessage}
              pausedByUserPan={tour.pausedByUserPan}
              tokPerSec={tour.tokPerSec}
              fallbackUsed={tour.fallbackUsed}
              reducedMotion={reducedMotion}
              active={tourVisible}
              escapeActive={tourEscapeActive}
              onPrev={tour.prevStep}
              onNext={tour.nextStep}
              onTogglePlayPause={tour.togglePlayPause}
              onJumpToStep={(idx) => tour.goToStep(idx, { keepPaused: true })}
              onAskPrimaryNode={handleOpenAskNodeById}
              onRetry={() => tour.startTour()}
              onClose={tour.stopTour}
            />

            <CardQaPanel
              open={Boolean(qaNode)}
              node={qaNode}
              messages={qaNodeId ? (qaMessagesByNode[qaNodeId] ?? []) : []}
              streaming={Boolean(qaNodeId && qaStreamingNodeId === qaNodeId)}
              capabilities={thinking.capabilities}
              reducedMotion={reducedMotion}
              active={qaVisible}
              escapeActive={qaEscapeActive}
              returnFocusRef={qaReturnFocusRef}
              onSendQuestion={handleSendQaQuestion}
              onStopStreaming={handleStopQaStreaming}
              onClearHistory={handleClearQaHistory}
              onLocateNode={(nodeId) => {
                setSelectedNodeId(nodeId);
                thinking.requestNodeFocus(nodeId);
              }}
              onOpenCitation={(cit, trigger) => {
                readerReturnFocusRef.current = trigger ?? captureActiveTriggerElement();
                setRightRailTab('reader');
                setReaderState({
                  docId: cit.doc_id,
                  highlight: {
                    start: cit.char_start,
                    end: cit.char_end,
                    quote: cit.snippet,
                  },
                  parentNodeId: qaNode?.id ?? thinking.focusedNodeId ?? selectedNodeId ?? null,
                });
              }}
              onDistillCandidate={async ({ answer, question, citations }) => {
                if (!qaNode) return;
                markEdited();
                const spec = summarizeAssistantAnswerForCandidateCard(answer, question);
                await thinking.addManualChildNode({
                  parentNodeId: qaNode.id,
                  kind: spec.kind,
                  tag: spec.tag,
                  icon: spec.icon,
                  label: spec.label,
                  note: spec.note,
                  latex: spec.latex,
                  stage: 'candidate',
                  personalEligible: citations.length > 0 ? false : undefined,
                });
              }}
              onClose={() => {
                if (qaStreamingNodeId) handleStopQaStreaming();
                setQaNodeId(null);
              }}
            />
          </Suspense>
        </div>
      ) : null}

      <div className="thinking-stage-foreground">
        <FloatingEditorPod
          stageRef={stageRef}
          date={date}
          isToday={date === localDate()}
          boardTitle={isBoardMode ? boardTitle : undefined}
          onBoardTitleChange={isBoardMode ? handleBoardTitleChange : undefined}
          onBoardTitleCommit={isBoardMode ? () => void flush() : undefined}
          saveState={saveState}
          saveStateLabel={labels[saveState]}
          wordCount={wordCount}
          expanded={podExpanded}
          toggleShortcut={podToggleKey}
          hasTimeline={thinking.checkpoints.length > 0}
          isBoardMode={isBoardMode}
          isNodeFocused={Boolean(focusedNode)}
          rightRailActive={hasRightRail}
          onToggleExpanded={togglePodExpanded}
          onSafeInsetsChange={setSafeInsets}
          onDockPresetChange={() => setDockFitNonce((v) => v + 1)}
          headerExtraSlot={focusedNode ? null : stateHeaderChipNode}
          stateBarSlot={focusedNode ? null : stateBarNode}
          conflictSlot={conflictNode}
        >
          {focusedNode ? (
            <Suspense fallback={null}>
              <NodeFocusBar
                graph={thinking.graph}
                focusedNode={focusedNode}
                nodeReferences={thinking.nodeReferences}
                capabilities={thinking.capabilities}
                diverging={thinking.diverging}
                lastDivergeMeta={thinking.lastDivergeMeta}
                focusTarget={focusEntry.target}
                focusNonce={focusEntry.nonce}
                initialDivergeMode={focusEntry.divergeMode}
                candidateDrafts={candidateDraftsRef.current}
                onUpdateNode={(params) => {
                  markEdited();
                  return thinking.updateNode(params);
                }}
                onDeriveChildFormula={async (params) => {
                  markEdited();
                  await thinking.addManualChildNode({
                    parentNodeId: params.parentNodeId,
                    kind: 'formula',
                    label: params.label,
                    latex: params.latex,
                    relation: params.relation,
                    note: params.note,
                  });
                }}
                onExitFocus={() => thinking.setFocusedNodeId(null)}
                onSelectFocusNode={(id) => {
                  setSelectedNodeId(id);
                  setFocusEntry((prev) => ({ target: 'edit', nonce: prev.nonce + 1 }));
                  thinking.setFocusedNodeId(id);
                  thinking.requestNodeFocus(id);
                }}
                onDiverge={(params) => {
                  markEdited();
                  return thinking.divergeNode(params);
                }}
                onAttachReference={(n) => handleOpenAttachDialog(n)}
                onAskNode={handleOpenAskNode}
                onOpenReference={(did, trigger) => handleOpenReferenceReader(did, undefined, trigger)}
                onNavigateBoardPortal={(route) => navigate(route)}
                onSplitSubtree={
                  comparePair || !isApiAvailable()
                    ? undefined
                    : async ({ rootNodeId, title: subTitle, replaceWithPortal, enterAfterSplit }) => {
                        const res = await splitSubtreeToBoard({
                          source_diary_id: thinkingDiaryId,
                          root_node_id: rootNodeId,
                          ckpt_id: thinking.activeCkptId,
                          title: subTitle,
                          replace_with_portal: replaceWithPortal,
                        });
                        if (res.source_checkpoint) {
                          thinking.applyExternalCheckpoint(res.source_checkpoint);
                        }
                        notifyDiaryChangedSoon();
                        playUiSound('card_spawn');
                        if (enterAfterSplit) {
                          navigate(`/write?board=${encodeURIComponent(res.child_board.board_id)}`);
                        }
                      }
                }
                onAdoptAllCandidates={async (ids) => {
                  markEdited();
                  for (const cid of ids) candidateDraftsRef.current.delete(cid);
                  await thinking.adoptCandidateNodes({
                    adoptIds: ids,
                    focusNodeId: focusedNode.id,
                    dismissSiblings: false,
                  });
                }}
                onDismissAllCandidates={(ids) => {
                  markEdited();
                  for (const cid of ids) {
                    candidateDraftsRef.current.delete(cid);
                    thinking.dismissCandidateNode(cid);
                  }
                }}
                weighedIssueSelections={thinking.weighedIssueSelections}
                weighedOptionNodeIds={weighedOptionNodeIds}
                onPreferOption={(node) => void handlePreferOptionNode(node)}
                onInsertNodeToBody={handleInsertNodeToBody}
                onCaptureIbisWeighing={thinking.captureIbisWeighing}
                onAuthorizeIbisWeighing={thinking.authorizeIbisWeighing}
                reducedMotion={reducedMotion}
              />
            </Suspense>
          ) : null}

          <div className="write-editor glass-surface" hidden={Boolean(focusedNode)}>
            {scrubCkpt ? (
              <div className="editor-scrub-banner" role="status" aria-live="polite">
                <span>⏱ 正在实时预演历史检查点（松手切换到此步，拖回原位或按 Esc 取消）</span>
              </div>
            ) : isComparingBranches ? (
              <div
                className="editor-scrub-banner"
                role="status"
                aria-live="polite"
                data-testid="editor-compare-banner"
              >
                <span>⇄ 只读分支对比态：左舱已锁定保护活跃草稿（按 Esc 或点「退出对比」恢复编辑）</span>
              </div>
            ) : null}
            <div className="tg-cell-toolbar" role="toolbar" aria-label="输入舱模式与同步控制">
              <div className="tg-cell-toolbar-left">
                <div
                  ref={viewModeCapsule.trackRef}
                  className="tg-cell-seg"
                  role="group"
                  aria-label="输入视图模式"
                  data-slider-ready={viewModeCapsule.ready ? 'true' : 'false'}
                >
                  <SlidingCapsuleThumb
                    geometry={viewModeCapsule.geometry}
                    animate={viewModeCapsule.animate}
                    reducedMotion={reducedMotion}
                    className="tg-cell-seg-thumb"
                  />
                  <button
                    ref={(el) => viewModeCapsule.setItemRef('cells', el)}
                    type="button"
                    className={editorViewMode === 'cells' ? 'is-active' : ''}
                    aria-pressed={editorViewMode === 'cells'}
                    title="按思考格分块编辑与精确消卡"
                    onPointerDown={preventBlurWhileComposing}
                    onMouseDown={preventBlurWhileComposing}
                    onClick={() => handleToggleViewMode('cells')}
                  >
                    ▦ 思考格
                  </button>
                  <button
                    ref={(el) => viewModeCapsule.setItemRef('full', el)}
                    type="button"
                    className={editorViewMode === 'full' ? 'is-active' : ''}
                    aria-pressed={editorViewMode === 'full'}
                    title="切换为单一连续全文编辑"
                    onPointerDown={preventBlurWhileComposing}
                    onMouseDown={preventBlurWhileComposing}
                    onClick={() => handleToggleViewMode('full')}
                  >
                    ≡ 全文
                  </button>
                </div>
                <div
                  ref={syncModeCapsule.trackRef}
                  className="tg-cell-seg"
                  role="group"
                  aria-label="思考图谱同步方式"
                  data-slider-ready={syncModeCapsule.ready ? 'true' : 'false'}
                >
                  <SlidingCapsuleThumb
                    geometry={syncModeCapsule.geometry}
                    animate={syncModeCapsule.animate}
                    reducedMotion={reducedMotion}
                    className="tg-cell-seg-thumb"
                  />
                  <button
                    ref={(el) => syncModeCapsule.setItemRef('auto', el)}
                    type="button"
                    className={editorSyncMode === 'auto' ? 'is-active' : ''}
                    aria-pressed={editorSyncMode === 'auto'}
                    title="停笔后自动流式更新思考图谱"
                    onClick={() => handleToggleSyncMode('auto')}
                  >
                    自动
                  </button>
                  <button
                    ref={(el) => syncModeCapsule.setItemRef('manual', el)}
                    type="button"
                    className={editorSyncMode === 'manual' ? 'is-active' : ''}
                    aria-pressed={editorSyncMode === 'manual'}
                    title="打字期间静默不请求，按 Shift+Enter 或 ▶ 才同步更新图谱"
                    onClick={() => handleToggleSyncMode('manual')}
                  >
                    ▶ 手动
                  </button>
                </div>
              </div>
              {!isEditorReadOnly && !boardMissing ? (
                <div className="tg-cell-toolbar-right">
                  {editorSyncMode === 'manual' ? (
                    <button
                      type="button"
                      className="tg-cell-tool-btn tg-cell-tool-btn--run"
                      disabled={!text.trim()}
                      title="立即将当前草稿同步推演至思考图谱"
                      onClick={handleRunAllPending}
                    >
                      {dirtyCellIds.size > 0 ? `▶ 同步 (${dirtyCellIds.size})` : '▶ 同步'}
                    </button>
                  ) : null}
                  {editorViewMode === 'cells' ? (
                    <button
                      type="button"
                      className="tg-cell-tool-btn"
                      title="在末尾新建空白思考格"
                      onClick={handleAppendCell}
                    >
                      + 格
                    </button>
                  ) : null}
                  {text.trim() || thinking.graph.nodes.length > 0 ? (
                    <button
                      type="button"
                      className="tg-cell-tool-btn tg-cell-tool-btn--danger"
                      title="自动归档当前检查点，并清空所有思考格与正文/手改/发散卡片（保留文献源节点）"
                      onClick={() => void handleResetAllCells()}
                    >
                      清空重置
                    </button>
                  ) : null}
                </div>
              ) : null}
            </div>
            <label className="sr-only" htmlFor="diary-body">{isBoardMode ? '思考画板正文' : '日记正文'}</label>
            {editorViewMode === 'cells' ? (
              <ThinkingCellList
                cells={displayedCells}
                cellSpans={displayedCellSpans}
                nodesById={displayedNodesById}
                nodeIdsByCellId={nodeIdsByCellId}
                syncMode={editorSyncMode}
                runningCellId={thinking.runningCellId}
                dirtyCellIds={dirtyCellIds}
                syncedCellIds={syncedCellIds}
                activeCellId={activeCellId}
                linkedCellId={linkedCellId}
                selectedNodeId={selectedNodeId}
                isBoardMode={isBoardMode}
                readOnly={isEditorReadOnly || boardMissing}
                composing={composing}
                ghostSlots={ghostSlots}
                activeSpotlight={activeSpotlight}
                displayedText={displayedText}
                focusRequest={cellFocusRequest}
                scrollRequest={cellScrollRequest}
                hoverRevealTarget={hoverRevealTarget}
                reducedMotion={reducedMotion}
                primaryTextareaRef={textarea}
                onCellChange={handleCellChange}
                onCellFocus={handleCellFocus}
                onCellBlur={() => setEditorFocused(false)}
                onCellSelect={handleCellSelect}
                onCellHover={setHoveredCellId}
                onLocateCellNodes={handleLocateCellNodes}
                onRunCell={handleRunCell}
                onClearCell={handleClearCell}
                onDeleteCell={handleDeleteCell}
                onInsertCellBelow={handleInsertCellBelow}
                onAppendCell={handleAppendCell}
                onCompositionStart={handleCompositionStart}
                onCompositionEnd={handleCompositionEnd}
                onSubmitAll={() => void submit()}
              />
            ) : (
            <div className="editor-spotlight-wrap">
              <div
                ref={spotlightBackdropRef}
                className="editor-spotlight-backdrop"
                style={{ width: editorClientWidth ? `${editorClientWidth}px` : undefined }}
                aria-hidden="true"
              >
                <div
                  ref={spotlightInnerRef}
                  className="editor-spotlight-inner"
                  style={{ transform: `translateY(${-editorScrollTop}px)` }}
                >
                  {backdropSegments.map((seg) => {
                    if (seg.kind === 'ghost-empty-anchor') {
                      const cls = [
                        'editor-ghost-slot',
                        'editor-ghost-slot--empty',
                        seg.ghostActive ? 'editor-ghost-slot--active' : '',
                        seg.ghostFresh ? 'editor-ghost-slot--fresh' : '',
                      ].filter(Boolean).join(' ');
                      return (
                        <span
                          key={seg.key}
                          className={cls}
                          data-ghost-slot-id={seg.ghostNodeId}
                          data-ghost-slot-state="empty"
                          data-ghost-slot-active={seg.ghostActive ? 'true' : 'false'}
                        />
                      );
                    }
                    if (!seg.spotlight && !seg.ghostRole) {
                      return seg.text;
                    }
                    const classes = [
                      seg.spotlight ? 'editor-spotlight-mark' : '',
                      seg.spotlight === 'fresh' ? 'editor-spotlight-mark--fresh' : '',
                      seg.ghostRole === 'prefix' ? 'editor-ghost-prefix' : '',
                      seg.ghostRole === 'prefix' && seg.ghostActive ? 'editor-ghost-prefix--active' : '',
                      seg.ghostRole === 'prefix' && seg.ghostFresh ? 'editor-ghost-prefix--fresh' : '',
                      seg.ghostRole === 'slot' ? 'editor-ghost-slot editor-ghost-slot--filled' : '',
                      seg.ghostRole === 'slot' && seg.ghostActive ? 'editor-ghost-slot--active' : '',
                      seg.ghostRole === 'slot' && seg.ghostFresh ? 'editor-ghost-slot--fresh' : '',
                    ].filter(Boolean).join(' ');
                    if (seg.spotlight) {
                      return (
                        <mark
                          key={seg.key}
                          className={classes}
                          data-ghost-slot-id={seg.ghostRole === 'slot' ? (seg.ghostNodeId ?? undefined) : undefined}
                          data-ghost-slot-state={seg.ghostRole === 'slot' ? 'filled' : undefined}
                          data-ghost-slot-active={seg.ghostRole === 'slot' ? (seg.ghostActive ? 'true' : 'false') : undefined}
                        >
                          {seg.text}
                        </mark>
                      );
                    }
                    return (
                      <span
                        key={seg.key}
                        className={classes}
                        data-ghost-slot-id={seg.ghostRole === 'slot' ? (seg.ghostNodeId ?? undefined) : undefined}
                        data-ghost-slot-state={seg.ghostRole === 'slot' ? 'filled' : undefined}
                        data-ghost-slot-active={seg.ghostRole === 'slot' ? (seg.ghostActive ? 'true' : 'false') : undefined}
                      >
                        {seg.text}
                      </span>
                    );
                  })}
                  {'\n'}
                </div>
              </div>
              <textarea id="diary-body" ref={textarea} className="diary-input" value={displayedText}
                readOnly={isEditorReadOnly || boardMissing}
                data-scrub-preview={scrubCkpt ? 'true' : undefined}
                data-compare-readonly={isComparingBranches ? 'true' : undefined}
                placeholder={isBoardMode
                  ? '写下你想拆解的议题、思路或背景，停笔自动生长思考图谱…'
                  : '直接写下今天的进展、想法或纠结的事，停笔自动梳理脉络…'}
                onChange={e => {
                  handleProseChange(
                    e.target.value,
                    e.currentTarget.selectionStart ?? e.currentTarget.value.length,
                  );
                }}
                onScroll={e => syncSpotlightScroll(e.currentTarget)}
                onFocus={e => {
                  setEditorFocused(true);
                  setEditorCaret(e.currentTarget.selectionStart ?? 0);
                }}
                onBlur={() => setEditorFocused(false)}
                onSelect={syncCursorToGraph}
                onKeyUp={syncCursorToGraph}
                onClick={syncCursorToGraph}
                onCompositionStart={handleCompositionStart}
                onCompositionUpdate={handleCompositionStart}
                onCompositionEnd={handleCompositionEnd}
                onKeyDown={e => {
                  if (
                    isImeKeyEvent(e, {
                      composing: composingRef.current || composing,
                      lastCompositionEndAt: lastCompositionEndAtRef.current,
                    })
                  ) {
                    return;
                  }
                  if (isPrimaryModifierKey(e) && e.key === 'Enter') {
                    e.preventDefault();
                    if (isEditorReadOnly) return;
                    void submit();
                  }
                }}
                rows={12} spellCheck={false} />
            </div>
            )}
            {residualProtectedInfo ? (
              <div className="tg-residual-banner" role="status" aria-live="polite">
                <span>
                  草稿已清空，画布保留 {residualProtectedInfo.count} 张
                  {residualProtectedInfo.hasNonSources ? '手改/发散' : '文献源'}卡片
                </span>
                <button
                  type="button"
                  onClick={() => {
                    void thinking.archiveAndResetCanvas({
                      keepSources: residualProtectedInfo.hasNonSources && residualProtectedInfo.hasSources,
                    });
                    setSelectedNodeId(null);
                    setHoveredNodeId(null);
                  }}
                >
                  {residualProtectedInfo.hasNonSources ? '归档并清空画布' : '清空文献源'}
                </button>
              </div>
            ) : null}
            {boardMissing ? (
              <div className="submit-banner editor-feedback validation-feedback" role="alert">
                <span>该思考画板已不存在或已被删除。</span>
                <Link to="/write">返回今日思考图谱</Link>
              </div>
            ) : null}
            {undo && undo.after === text && (
              <button
                className="link-btn"
                onClick={() => {
                  change(undo.before, undo.spans, undo.beforeCells);
                  setSelectedNodeId(null);
                  setUndo(null);
                }}
              >
                撤销上次补全
              </button>
            )}
            {validationShown && !text.trim() && <div className="submit-banner editor-feedback validation-feedback" role="alert">
              <span>还没有正文，直接写下今天的想法、进展或纠结的事即可。</span>
            </div>}
            {message && <div className="submit-banner editor-feedback" role="status" aria-live="polite">{message}{jobSucceeded && <Link to="/answer">去答题确认</Link>}{jobFailed && jobId && <button onClick={() => {
              void retryJob(jobId).then(() => { setJobFailed(false); setJobId(null); window.setTimeout(() => setJobId(jobId), 0); }).catch((e: Error) => setMessage(e.message));
            }}>重新整理</button>}</div>}
            <div className="editor-footer">
              <div className="editor-meta">
                <span className={`save-indicator save-indicator--${saveState}`} role="status">{labels[saveState]}</span>
                {saveState === 'error' && <button className="link-btn" onClick={() => void flush()}>重试同步</button>}
                <button className="link-btn" onClick={() => handleOpenAttachDialog(null)}>文献起步</button>
                {isBoardMode ? (
                  <button
                    type="button"
                    className="link-btn"
                    disabled={mergingToDiary || !ready}
                    title="将当前画板结论与正文追加汇入今日日记草稿"
                    onClick={() => void handleMergeBoardToTodayDiary()}
                  >
                    {mergingToDiary ? '汇入中…' : '↗ 汇入今日日记'}
                  </button>
                ) : revisions.length > 0 ? (
                  <button
                    type="button"
                    className="link-btn"
                    aria-expanded={revisionsOpen}
                    onClick={() => setRevisionsOpen((prev) => !prev)}
                  >
                    历史修订（{revisions.length}）
                  </button>
                ) : null}
              </div>
              <button className="primary" disabled={!ready || submitting} onClick={() => void submit()}
                title={touch ? undefined : `在正文中按 ${submitKey} 也可完成记录`}>{submitLabel()}</button>
            </div>
            {!isBoardMode && revisionsOpen && revisions.length > 0 ? (
              <div className="editor-revisions-drawer" aria-label="已提交修订历史">
                <ul>
                  {[...revisions].reverse().slice(0, 8).map((rev) => {
                    const isOpen = expandedRevisionId === rev.id;
                    const bodyText = revisionBodies[rev.id];
                    const isLoading = revisionLoadingId === rev.id;
                    return (
                      <li key={rev.id} className={isOpen ? 'is-open' : undefined}>
                        <button
                          type="button"
                          className="editor-revision-row"
                          aria-expanded={isOpen}
                          onClick={() => void handleToggleRevisionPreview(rev.id)}
                        >
                          <strong>第 {rev.revision_no} 版</strong>
                          <span>{rev.submitted_at.replace('T', ' ').slice(0, 16)}</span>
                          <span>
                            {rev.chars.toLocaleString()} 字 {isOpen ? '▴' : '▾'}
                          </span>
                        </button>
                        {isOpen ? (
                          <div className="editor-revision-detail">
                            {isLoading ? (
                              <p className="muted">正在读取历史修订原文…</p>
                            ) : bodyText !== undefined ? (
                              <>
                                <pre className="editor-revision-preview">{bodyText || '（空白修订）'}</pre>
                                <div className="editor-revision-actions">
                                  <button
                                    type="button"
                                    className="link-btn"
                                    onClick={() => {
                                      void copyTextSafe(bodyText).then((ok) => {
                                        if (ok) {
                                          setRevisionCopiedId(rev.id);
                                          window.setTimeout(() => {
                                            setRevisionCopiedId((cur) => (cur === rev.id ? null : cur));
                                          }, 1500);
                                        } else {
                                          setMessage('剪贴板不可用，请手动选中复制历史原文。');
                                        }
                                      });
                                    }}
                                  >
                                    {revisionCopiedId === rev.id ? '已复制' : '复制原文'}
                                  </button>
                                  {bodyText !== text ? (
                                    <button
                                      type="button"
                                      className="link-btn"
                                      onClick={() => {
                                        const before = current.current.body;
                                        const priorSpans = [...current.current.spans];
                                        change(bodyText, []);
                                        setUndo({ before, after: bodyText, spans: priorSpans });
                                        setExpandedRevisionId(null);
                                        setRevisionsOpen(false);
                                        setMessage(`已恢复至第 ${rev.revision_no} 版正文，可按需撤销。`);
                                      }}
                                    >
                                      恢复到当前草稿
                                    </button>
                                  ) : null}
                                </div>
                              </>
                            ) : null}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              </div>
            ) : null}
          </div>
        </FloatingEditorPod>

        {canvasWeighableContext ? (
          <div
            className="tg-canvas-weigh-dock"
            style={
              podExpanded && safeInsets.bottom > 120
                ? { bottom: `${Math.max(52, safeInsets.bottom - 10)}px` }
                : undefined
            }
          >
            <IbisWeighingStrip
              context={canvasWeighableContext}
              savedSelection={thinking.weighedIssueSelections[canvasWeighableContext.issueNode.id]}
              onCapture={thinking.captureIbisWeighing}
              onAuthorize={thinking.authorizeIbisWeighing}
              reducedMotion={reducedMotion}
              compact
              onClose={() => setSelectedNodeId(null)}
            />
          </div>
        ) : null}

        <div className="floating-judgment-dock">
          <JudgmentPanel
            date={date}
            ready={ready && !submitting}
            routingOnly={isBoardMode}
            routingDiaryId={thinkingDiaryId}
            routingRefreshNonce={thinking.routingCasesVersion}
            reducedMotion={reducedMotion}
            prepare={
              isBoardMode
                ? undefined
                : async () => {
                    if (blocked.current) throw new Error('请先处理草稿版本冲突');
                    if (!current.current.body.trim()) throw new Error('请先写下今天的经历');
                    await flush();
                    const draft = current.current;
                    if (blocked.current || !draft.diaryId || draft.version === null || draft.body !== draft.baseBody) throw new Error('草稿尚未同步，请联网后重试');
                    const requiresNetworkModel =
                      isLocalDesktop &&
                      !navigator.onLine &&
                      thinking.capabilities.primary_is_local === false &&
                      !thinking.capabilities.mock_mode;
                    if (requiresNetworkModel) throw new Error('已保存到本机，联网后再整理');
                    return {
                      diary: draft.diaryId,
                      request: {
                        body: draft.body,
                        capture_mode: 'freeform',
                        expected_version: draft.version,
                        idempotency_key: crypto.randomUUID(),
                        accepted_spans: draft.spans,
                      },
                    };
                  }
            }
          />
        </div>
      </div>

      {ghostFlight ? (
        <motion.div
          key={`${ghostFlight.id}-${ghostFlight.insertAt}`}
          className="tg-ghost-flight"
          initial={{ x: ghostFlight.from.x, y: ghostFlight.from.y, scale: 1, opacity: 0.96 }}
          animate={{
            x: [ghostFlight.from.x, (ghostFlight.from.x + ghostFlight.to.x) / 2, ghostFlight.to.x],
            y: [ghostFlight.from.y, Math.min(ghostFlight.from.y, ghostFlight.to.y) - 22, ghostFlight.to.y],
            scale: [1, 1.03, 0.86],
            opacity: [0.96, 1, 0.2],
          }}
          transition={{ duration: 0.24, ease: [0.22, 1, 0.36, 1] }}
          onAnimationComplete={() => {
            const flight = ghostFlight;
            setGhostFlight(null);
            commitGhostInsert(flight.id, flight.skeleton, flight.insertAt);
          }}
          aria-hidden="true"
        >
          {ghostFlight.skeleton}
        </motion.div>
      ) : null}
    </div>
  );
}
