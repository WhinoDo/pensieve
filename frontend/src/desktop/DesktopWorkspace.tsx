import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { NavLink, useLocation, useNavigate } from 'react-router-dom';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { isApiAvailable } from '../api/base';
import { archiveDiary, listDiaries, purgeDiary, withdrawDiary } from '../api/client';
import {
  createThinkingBoard,
  deleteThinkingBoard,
  fetchThinkingBoards,
  fetchThinkingCapabilities,
  searchWorkspaceKnowledge,
  updateThinkingBoard,
  type ThinkingBoardSummary,
  type WorkspaceSearchHit,
} from '../features/thinking/api';
import { DEV_STATUS_META, type ThinkingCapabilities } from '../features/thinking/types';
import {
  LAST_EDITED_THINKING_EVENT,
  LAST_EDITED_THINKING_ROUTE_KEY,
  clearLastEditedThinkingRouteIfMatches,
  purgeBoardClientCache,
  purgeDiaryClientCache,
  readLastEditedThinkingRoute,
  recordLastEditedThinkingRoute,
  writingDraftKey,
} from '../features/writing/storageKeys';
import type { DiarySummary } from '../types/diary';
import type { DesktopUpdateState, WorkspaceCommand } from './workspace';
import { AuroraBackdrop } from '../features/writing/AuroraBackdrop';
import {
  DESKTOP_DOWNLOAD_TOAST_EVENT,
  type DesktopDownloadToastDetail,
} from '../ui/desktopDownload';
import { isImeKeyEvent, isPrimaryModifierKey, readImeTimestamp } from '../ui/ime';
import { BrandMark, ConfirmDialog, PILL_SPRING } from '../ui/motion';
import { SidebarRecordRow } from './SidebarRecordRow';
import './desktop-workspace.css';

const KnowledgeAtlasModal = lazy(() =>
  import('../features/thinking/KnowledgeAtlasModal').then((m) => ({
    default: m.KnowledgeAtlasModal,
  })),
);

type IconKind =
  | 'sidebar'
  | 'plus'
  | 'mindmap'
  | 'atlas'
  | 'trash'
  | 'focus'
  | 'editor'
  | 'write'
  | 'inbox'
  | 'more'
  | 'file'
  | 'search'
  | 'settings'
  | 'update'
  | 'chevronRight';

function SidebarToggleIcon({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className="desktop-panel-toggle-icon"
      data-expanded={expanded}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path
        className="desktop-panel-icon-pane"
        d="M5 4h4.5v16H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"
        fill="currentColor"
        stroke="none"
      />
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <line className="desktop-panel-icon-divider" x1="9.5" y1="4" x2="9.5" y2="20" />
      <path className="desktop-panel-icon-arrow" d="M15.75 9.75L13.25 12l2.5 2.25" />
    </svg>
  );
}

function Icon({ kind }: { kind: IconKind }) {
  const paths: Record<IconKind, string> = {
    sidebar: 'M3 4h18v16H3z M9 4v16',
    plus: 'M12 5v14 M5 12h14',
    mindmap: 'M5.5 12a2 2 0 1 0 0 .01 M18.5 6.5a2 2 0 1 0 0 .01 M18.5 17.5a2 2 0 1 0 0 .01 M7.4 11.2l9.2-4 M7.4 12.8l9.2 4',
    atlas: 'M12 12a2.2 2.2 0 1 0 0 .01 M5 6.5a1.8 1.8 0 1 0 0 .01 M19 6.5a1.8 1.8 0 1 0 0 .01 M5 17.5a1.8 1.8 0 1 0 0 .01 M19 17.5a1.8 1.8 0 1 0 0 .01 M6.5 7.6l3.8 3.1 M17.5 7.6l-3.8 3.1 M6.5 16.4l3.8-3.1 M17.5 16.4l-3.8-3.1 M6.8 6.5h10.4',
    trash: 'M4 7h16 M9 7V4h6v3 M7 7l1 13h8l1-13',
    focus: 'M8 3H3v5 M16 3h5v5 M3 16v5h5 M21 16v5h-5',
    editor: 'M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z M7 9h6 M7 13h10 M7 16h7',
    write: 'M6 6a2.5 2.5 0 1 0 0 .01 M18 6a2.5 2.5 0 1 0 0 .01 M12 18a2.5 2.5 0 1 0 0 .01 M8.2 7.4l7.6 0 M7.2 8.2l3.6 7.6 M16.8 8.2l-3.6 7.6',
    inbox: 'M4 4h16l2 11v5H2v-5z M2 15h6l2 3h4l2-3h6 M12 6v7 M9 10l3 3 3-3',
    more: 'M4 7c0 1.66 3.58 3 8 3s8-1.34 8-3-3.58-3-8-3-8 1.34-8 3z M4 7v10c0 1.66 3.58 3 8 3s8-1.34 8-3V7 M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3',
    file: 'M14 3H5v18h14V8z M14 3v5h5',
    search: 'M21 21l-5-5 M18 10a8 8 0 1 1-16 0a8 8 0 0 1 16 0',
    settings: 'M4 6h9 M17 6h3 M13 6a2 2 0 1 0 4 0a2 2 0 1 0 -4 0 M4 12h3 M11 12h9 M7 12a2 2 0 1 0 4 0a2 2 0 1 0 -4 0 M4 18h11 M19 18h1 M15 18a2 2 0 1 0 4 0a2 2 0 1 0 -4 0',
    update: 'M12 17V5 M7 10l5-5 5 5 M5 20h14',
    chevronRight: 'M9 6l6 6-6 6',
  };
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[kind]} /></svg>;
}

function formatBundleSize(bytes?: number): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

type RecentRecordItem =
  | {
      kind: 'board';
      key: string;
      to: string;
      sortMs: number;
      updatedAt: string;
      archivedAt: string | null;
      board: ThinkingBoardSummary;
    }
  | {
      kind: 'diary';
      key: string;
      to: string;
      sortMs: number;
      updatedAt: string;
      archivedAt: string | null;
      diary: DiarySummary;
    };

function parseTimestampMs(raw: string): number {
  const parsed = Date.parse(raw);
  return Number.isFinite(parsed) ? parsed : 0;
}

function hasPendingLocalDiaryDraft(diaryDate: string): boolean {
  try {
    const raw = localStorage.getItem(writingDraftKey(diaryDate));
    if (!raw) return false;
    const parsed = JSON.parse(raw) as { body?: unknown } | null;
    return typeof parsed?.body === 'string' && parsed.body.trim().length > 0;
  } catch {
    return false;
  }
}

const SIDEBAR_NAV = [
  { to: '/write', icon: 'write', label: '思考图谱' },
  { to: '/inbox', icon: 'inbox', label: '资料库' },
  { to: '/more', icon: 'more', label: '数据' },
] as const;

/**
 * 侧栏收起/展开动效参数（借鉴 OCULI 动效库 AI-TUFFUI-0008 / AI-TUFFUI-0055 与 ICO-ANIMATEUI-0638/0639）：
 * - 外壳走零回弹弹簧/强减速曲线裁切宽度（避免主画布在终点回弹抖动），收起速度略快于展开；
 * - 内层舞台锁定目标宽度并叠加水平视差位移与提前淡出，全程零文字折行挤压。
 */
const SIDEBAR_EASE_OUT = [0.23, 1, 0.32, 1] as const;
const SIDEBAR_EXPAND_SPRING = { type: 'spring' as const, duration: 0.28, bounce: 0 };
const SIDEBAR_COLLAPSE_SHELL = { duration: 0.22, ease: SIDEBAR_EASE_OUT };
const SIDEBAR_INSTANT = { duration: 0 };

export function DesktopWorkspace({ children, soundButton, themeButton, focused, onFocusChange, editorExpanded = true, onToggleEditor, diaryRevision, onDiariesChanged, authenticated = true }: {
  children: ReactNode; soundButton?: ReactNode; themeButton: ReactNode; focused: boolean; onFocusChange: (value: boolean) => void;
  editorExpanded?: boolean; onToggleEditor?: () => void; diaryRevision: number; onDiariesChanged?: () => void; authenticated?: boolean;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const writing = location.pathname === '/write' || location.pathname === '/';
  const reducedMotion = useReducedMotion();
  const [compactViewport, setCompactViewport] = useState(() => {
    try { return innerWidth <= 760; }
    catch { return false; }
  });
  const [sidebarOpen, setSidebarOpen] = useState(() => {
    try { return innerWidth > 760 && localStorage.getItem('pensieve-sidebar-open') !== 'false'; }
    catch { return innerWidth > 760; }
  });
  const [diaries, setDiaries] = useState<DiarySummary[]>([]);
  const [boards, setBoards] = useState<ThinkingBoardSummary[]>([]);
  const [boardsLoaded, setBoardsLoaded] = useState(false);
  const [lastEditedRoute, setLastEditedRoute] = useState<string | null>(() => readLastEditedThinkingRoute());
  const [creatingBoard, setCreatingBoard] = useState(false);
  const [boardError, setBoardError] = useState('');
  const [confirmDeleteBoardId, setConfirmDeleteBoardId] = useState<string | null>(null);
  const [deletingBoardId, setDeletingBoardId] = useState<string | null>(null);
  const [busyRecordKey, setBusyRecordKey] = useState<string | null>(null);
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [diaryActionTargetId, setDiaryActionTargetId] = useState<string | null>(null);
  const [diaryActionError, setDiaryActionError] = useState('');
  const [floatingTip, setFloatingTip] = useState<{
    text: string;
    x: number;
    y: number;
    placement: 'top' | 'bottom';
    align: 'center' | 'start' | 'end';
  } | null>(null);
  const tipAnchorRef = useRef<HTMLElement | null>(null);
  const tipTimerRef = useRef<number | null>(null);
  const [listState, setListState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [retry, setRetry] = useState(0);
  const [active, setActive] = useState(() => !document.hidden && document.hasFocus());
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  const [remoteHits, setRemoteHits] = useState<WorkspaceSearchHit[]>([]);
  const [remoteSearching, setRemoteSearching] = useState(false);
  const [visibleActiveLimit, setVisibleActiveLimit] = useState(40);
  const [visibleArchivedLimit, setVisibleArchivedLimit] = useState(40);
  const [atlasOpen, setAtlasOpen] = useState(false);
  const atlasTriggerRef = useRef<HTMLButtonElement>(null);
  const [updateState, setUpdateState] = useState<DesktopUpdateState | null>(null);
  const [runtimeCaps, setRuntimeCaps] = useState<ThinkingCapabilities | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const [downloadToast, setDownloadToast] = useState<DesktopDownloadToastDetail | null>(null);
  const downloadToastTimerRef = useRef<number | null>(null);
  const searchComposingRef = useRef(false);
  const searchLastCompEndRef = useRef(0);
  const sidebar = useRef<HTMLElement>(null);
  const main = useRef<HTMLElement>(null);
  const searchDialog = useRef<HTMLDialogElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const searchOrigin = useRef<HTMLElement | null>(null);
  const sidebarVisible = authenticated && sidebarOpen && !focused;
  const sidebarVisibleRef = useRef(sidebarVisible);
  sidebarVisibleRef.current = sidebarVisible;
  const instantSidebarMotion = Boolean(reducedMotion) || (typeof document !== 'undefined' && document.hidden);
  const sidebarTargetWidth = compactViewport ? 190 : 224;
  const [sidebarSettledCollapsed, setSidebarSettledCollapsed] = useState(() => !sidebarVisible);
  if (sidebarVisible && sidebarSettledCollapsed) {
    setSidebarSettledCollapsed(false);
  }
  const sidebarFullyCollapsed = !sidebarVisible && (instantSidebarMotion || sidebarSettledCollapsed);
  const sidebarState: 'expanded' | 'collapsing' | 'collapsed' = sidebarVisible
    ? 'expanded'
    : sidebarFullyCollapsed
      ? 'collapsed'
      : 'collapsing';
  const platform = navigator.platform.includes('Mac') ? 'mac' : navigator.platform.includes('Win') ? 'windows' : 'other';
  const searchParams = new URLSearchParams(location.search);
  const rawBoardParam = searchParams.get('board') ?? '';
  const activeBoardId = writing && /^board-[a-zA-Z0-9_-]{4,64}$/.test(rawBoardParam) ? rawBoardParam : null;
  const activeBoard = activeBoardId ? boards.find(item => item.board_id === activeBoardId) ?? null : null;
  const todayDate = new Date().toLocaleDateString('sv-SE');
  const date = searchParams.get('date') ?? todayDate;
  const pageTitle = writing
    ? (activeBoardId ? (activeBoard?.title || '思考画板') : date)
    : location.pathname === '/answer'
      ? '核对'
      : location.pathname === '/inbox'
        ? '资料库'
        : location.pathname === '/more'
          ? '数据'
          : location.pathname === '/atlas'
            ? '知识谱系'
            : '工作区';
  const shortcut = platform === 'mac' ? '⌘' : 'Ctrl+';
  const openModelSettings = window.pensieveWorkspace?.openModelSettings;
  const hasUpdateBridge = Boolean(window.pensieveWorkspace?.checkForUpdates && window.pensieveWorkspace?.applyUpdate);
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const boardMatches = useMemo(
    () =>
      boards.filter((board) =>
        `${board.title} ${board.preview}`.toLocaleLowerCase().includes(normalizedQuery),
      ),
    [boards, normalizedQuery],
  );
  const diaryMatches = useMemo(
    () =>
      diaries.filter((diary) =>
        `${diary.diary_date} ${diary.content_preview}`.toLocaleLowerCase().includes(normalizedQuery),
      ),
    [diaries, normalizedQuery],
  );
  useEffect(() => {
    if (!authenticated || !isApiAvailable() || normalizedQuery.length < 2) {
      setRemoteHits([]);
      setRemoteSearching(false);
      return;
    }
    const controller = new AbortController();
    setRemoteSearching(true);
    const timer = window.setTimeout(() => {
      void searchWorkspaceKnowledge(normalizedQuery, controller.signal, { limit: 24 })
        .then((hits) => {
          if (!controller.signal.aborted) {
            setRemoteHits(hits);
            setRemoteSearching(false);
          }
        })
        .catch(() => {
          if (!controller.signal.aborted) setRemoteSearching(false);
        });
    }, 110);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [authenticated, normalizedQuery]);

  const searchMatches = useMemo(
    () => {
      const items: Array<
        | { kind: 'board'; board: ThinkingBoardSummary }
        | { kind: 'diary'; diary: DiarySummary }
        | { kind: 'direct-date'; diaryDate: string }
        | { kind: 'remote'; hit: WorkspaceSearchHit }
      > = [
        ...remoteHits
          .filter((h) => h.kind === 'card')
          .map((hit) => ({ kind: 'remote' as const, hit })),
        ...boardMatches.map((board) => ({ kind: 'board' as const, board })),
        ...diaryMatches.map((diary) => ({ kind: 'diary' as const, diary })),
      ];
      const existingBoardIds = new Set(boardMatches.map((b) => b.board_id));
      const existingDiaryDates = new Set(diaryMatches.map((d) => d.diary_date));
      for (const hit of remoteHits) {
        if (hit.kind === 'card') continue;
        if (hit.kind === 'board' && hit.board_id && existingBoardIds.has(hit.board_id)) continue;
        if (hit.kind === 'diary' && hit.diary_date && existingDiaryDates.has(hit.diary_date)) continue;
        items.push({ kind: 'remote', hit });
      }
      const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(normalizedQuery);
      if (m) {
        const y = Number(m[1]);
        const mo = Number(m[2]);
        const d = Number(m[3]);
        const dt = new Date(Date.UTC(y, mo - 1, d));
        const validCal =
          mo >= 1 &&
          mo <= 12 &&
          d >= 1 &&
          d <= 31 &&
          dt.getUTCFullYear() === y &&
          dt.getUTCMonth() === mo - 1 &&
          dt.getUTCDate() === d;
        if (validCal && !diaries.some((item) => item.diary_date === normalizedQuery)) {
          items.push({ kind: 'direct-date', diaryDate: normalizedQuery });
        }
      }
      return items;
    },
    [remoteHits, boardMatches, diaryMatches, normalizedQuery, diaries],
  );
  const activeIndex = Math.min(selected, Math.max(0, searchMatches.length - 1));

  const recentRecords = useMemo<RecentRecordItem[]>(() => {
    const items: RecentRecordItem[] = [
      ...boards.map((board): RecentRecordItem => ({
        kind: 'board',
        key: `board:${board.board_id}`,
        to: `/write?board=${encodeURIComponent(board.board_id)}`,
        sortMs: parseTimestampMs(board.updated_at),
        updatedAt: board.updated_at,
        archivedAt: board.archived_at ?? null,
        board,
      })),
      ...diaries.map((diary): RecentRecordItem => ({
        kind: 'diary',
        key: `diary:${diary.id}`,
        to: `/write?date=${encodeURIComponent(diary.diary_date)}`,
        sortMs: parseTimestampMs(diary.updated_at),
        updatedAt: diary.updated_at,
        archivedAt: diary.archived_at ?? null,
        diary,
      })),
    ];
    return items.sort((a, b) => {
      if (b.sortMs !== a.sortMs) return b.sortMs - a.sortMs;
      const updatedCmp = b.updatedAt.localeCompare(a.updatedAt);
      if (updatedCmp !== 0) return updatedCmp;
      if (a.kind === 'diary' && b.kind === 'diary') {
        return b.diary.diary_date.localeCompare(a.diary.diary_date);
      }
      return a.key.localeCompare(b.key);
    });
  }, [boards, diaries]);

  const activeRecords = useMemo(
    () => recentRecords.filter((item) => !item.archivedAt),
    [recentRecords],
  );
  const archivedRecords = useMemo(
    () => recentRecords.filter((item) => Boolean(item.archivedAt)),
    [recentRecords],
  );
  const diaryActionTarget = useMemo(
    () => (diaryActionTargetId ? diaries.find((item) => item.id === diaryActionTargetId) ?? null : null),
    [diaries, diaryActionTargetId],
  );

  const writeNavTarget = useMemo(() => {
    if (lastEditedRoute) {
      const boardMatch = /^\/write\?board=(board-[a-zA-Z0-9_-]{4,64})$/.exec(lastEditedRoute);
      if (boardMatch) {
        if (!boardsLoaded || boards.some(item => item.board_id === boardMatch[1] && !item.archived_at)) {
          return lastEditedRoute;
        }
      } else {
        const dateMatch = /^\/write\?date=(\d{4}-\d{2}-\d{2})$/.exec(lastEditedRoute);
        const dateKey = dateMatch?.[1];
        if (
          dateKey &&
          (listState !== 'ready' ||
            diaries.some(item => item.diary_date === dateKey && !item.archived_at) ||
            hasPendingLocalDiaryDraft(dateKey))
        ) {
          return lastEditedRoute;
        }
      }
    }
    return activeRecords[0]?.to ?? '/write';
  }, [lastEditedRoute, boardsLoaded, boards, listState, diaries, activeRecords]);

  useEffect(() => {
    const bridge = window.pensieveWorkspace;
    if (!bridge?.getUpdateState) return;
    let cancelled = false;
    void bridge.getUpdateState().then(initial => {
      if (!cancelled && initial) setUpdateState(initial);
    }).catch(() => {});
    const unsubscribe = bridge.onUpdateState?.(next => {
      if (!cancelled) setUpdateState(next);
    });
    return () => {
      cancelled = true;
      unsubscribe?.();
    };
  }, []);

  function handleUpdateClick() {
    const bridge = window.pensieveWorkspace;
    if (!bridge) return;
    const phase = updateState?.phase;
    if (phase === 'checking' || phase === 'downloading' || phase === 'applying') return;
    if ((phase === 'available' || (phase === 'error' && updateState?.latestVersion)) && bridge.applyUpdate) {
      void bridge.applyUpdate().then(res => {
        if (res.state) setUpdateState(res.state);
      }).catch(() => {});
      return;
    }
    if (bridge.checkForUpdates) {
      void bridge.checkForUpdates().then(next => {
        if (next) setUpdateState(next);
      }).catch(() => {});
    }
  }

  const updateBusy = updateState?.phase === 'checking' || updateState?.phase === 'downloading' || updateState?.phase === 'applying';
  const showToolbarUpdatePill = Boolean(
    hasUpdateBridge && updateState &&
    (updateState.phase === 'available' || updateState.phase === 'downloading' || updateState.phase === 'applying' || updateState.phase === 'error'),
  );
  const bundleSizeLabel = formatBundleSize(updateState?.totalBytes);
  const updateTooltip = (() => {
    if (!updateState) return '检查 Pensieve 新版本';
    if (updateState.phase === 'available') {
      const actionDesc = updateState.updateMode === 'hot'
        ? `点击直接应用内热更新至 v${updateState.latestVersion}${bundleSizeLabel ? `（${bundleSizeLabel}）` : ''}，无需重装应用`
        : `点击下载 v${updateState.latestVersion} 安装包覆盖升级`;
      return updateState.notes ? `${actionDesc}\n\n${updateState.notes}` : actionDesc;
    }
    if (updateState.message) return updateState.message;
    if (updateState.hotUpdated) {
      return `当前生效版本 v${updateState.currentVersion}（已热更新，桌面宿主 v${updateState.shellVersion}）· 点击检查更新`;
    }
    return `当前版本 v${updateState.currentVersion} · 点击检查更新`;
  })();

  function openSearch() {
    if (!authenticated) return;
    if (!searchDialog.current?.open) {
      searchOrigin.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setQuery('');
      setSelected(0);
      setRetry(value => value + 1);
      searchDialog.current?.showModal();
    }
    searchInput.current?.focus();
  }
  function openDiary(diary: DiarySummary) {
    searchDialog.current?.close();
    closeCompactSidebar();
    navigate(`/write?date=${encodeURIComponent(diary.diary_date)}`);
  }
  function openBoard(board: ThinkingBoardSummary) {
    searchDialog.current?.close();
    closeCompactSidebar();
    navigate(`/write?board=${encodeURIComponent(board.board_id)}`);
  }
  function openSearchItem(
    entry:
      | { kind: 'board'; board: ThinkingBoardSummary }
      | { kind: 'diary'; diary: DiarySummary }
      | { kind: 'direct-date'; diaryDate: string }
      | { kind: 'remote'; hit: WorkspaceSearchHit },
  ) {
    if (entry.kind === 'board') openBoard(entry.board);
    else if (entry.kind === 'remote') {
      searchDialog.current?.close();
      closeCompactSidebar();
      navigate(entry.hit.route);
    } else if (entry.kind === 'direct-date') {
      searchDialog.current?.close();
      closeCompactSidebar();
      navigate(`/write?date=${encodeURIComponent(entry.diaryDate)}`);
    } else openDiary(entry.diary);
  }

  const closeCompactSidebar = useCallback(() => {
    if (innerWidth > 760) return;
    if (sidebar.current?.contains(document.activeElement)) main.current?.focus();
    setSidebarOpen(false);
  }, []);

  const toggleSidebar = useCallback(() => {
    const open = !sidebarVisible;
    if (!open && sidebar.current?.contains(document.activeElement)) {
      main.current?.focus();
    }
    if (focused) onFocusChange(false);
    setSidebarOpen(open);
    try { localStorage.setItem('pensieve-sidebar-open', String(open)); } catch { /* Layout remains usable without storage. */ }
  }, [sidebarVisible, focused, onFocusChange]);

  const handleCreateMindMap = useCallback(async () => {
    if (!authenticated || creatingBoard) return;
    setCreatingBoard(true);
    setBoardError('');
    try {
      const created = await createThinkingBoard();
      const boardRoute = `/write?board=${encodeURIComponent(created.board_id)}`;
      setBoards(prev => [created, ...prev.filter(item => item.board_id !== created.board_id)]);
      recordLastEditedThinkingRoute(boardRoute);
      setConfirmDeleteBoardId(null);
      searchDialog.current?.close();
      closeCompactSidebar();
      navigate(boardRoute);
    } catch (err: unknown) {
      setBoardError(err instanceof Error ? err.message : '新建思考画板失败');
    } finally {
      setCreatingBoard(false);
    }
  }, [authenticated, creatingBoard, closeCompactSidebar, navigate]);

  const handleDeleteMindMap = useCallback(async (boardId: string) => {
    if (deletingBoardId || busyRecordKey) return;
    setDeletingBoardId(boardId);
    setBusyRecordKey(`board:${boardId}`);
    setBoardError('');
    try {
      await deleteThinkingBoard(boardId);
      purgeBoardClientCache(boardId);
      setBoards(prev => prev.filter(item => item.board_id !== boardId));
      setConfirmDeleteBoardId(null);
      if (activeBoardId === boardId) {
        const nextTarget = activeRecords.find(item => item.key !== `board:${boardId}`)?.to ?? '/write';
        navigate(nextTarget);
      }
    } catch (err: unknown) {
      setBoardError(err instanceof Error ? err.message : '删除思考画板失败');
    } finally {
      setDeletingBoardId(null);
      setBusyRecordKey(null);
    }
  }, [deletingBoardId, busyRecordKey, activeBoardId, activeRecords, navigate]);

  const handleToggleArchiveBoard = useCallback(async (board: ThinkingBoardSummary) => {
    if (busyRecordKey) return;
    const recordKey = `board:${board.board_id}`;
    const nextArchived = !board.archived_at;
    setBusyRecordKey(recordKey);
    setBoardError('');
    setConfirmDeleteBoardId(null);
    try {
      const updated = await updateThinkingBoard(board.board_id, { archived: nextArchived });
      setBoards(prev => prev.map(item => (item.board_id === board.board_id ? updated : item)));
      if (nextArchived) {
        clearLastEditedThinkingRouteIfMatches(`/write?board=${board.board_id}`);
        if (activeBoardId === board.board_id) {
          const nextTarget = activeRecords.find(item => item.key !== recordKey)?.to;
          if (nextTarget) navigate(nextTarget);
        }
      }
    } catch (err: unknown) {
      setBoardError(err instanceof Error ? err.message : nextArchived ? '归档思考画板失败' : '取消归档失败');
    } finally {
      setBusyRecordKey(null);
    }
  }, [busyRecordKey, activeBoardId, activeRecords, navigate]);

  const handleToggleArchiveDiary = useCallback(async (diary: DiarySummary) => {
    if (busyRecordKey) return;
    const recordKey = `diary:${diary.id}`;
    const nextArchived = !diary.archived_at;
    setBusyRecordKey(recordKey);
    setBoardError('');
    setDiaryActionError('');
    try {
      const res = await archiveDiary(diary.id, nextArchived);
      setDiaries(prev =>
        prev.map(item => (item.id === diary.id ? { ...item, archived_at: res.archived_at } : item)),
      );
      onDiariesChanged?.();
      if (nextArchived) {
        clearLastEditedThinkingRouteIfMatches(`/write?date=${diary.diary_date}`);
        if (writing && !activeBoardId && date === diary.diary_date) {
          const nextTarget = activeRecords.find(item => item.key !== recordKey)?.to;
          if (nextTarget) navigate(nextTarget);
        }
      }
      return true;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : nextArchived ? '归档日记失败' : '取消归档失败';
      if (diaryActionTargetId === diary.id) setDiaryActionError(msg);
      else setBoardError(msg);
      return false;
    } finally {
      setBusyRecordKey(null);
    }
  }, [busyRecordKey, diaryActionTargetId, onDiariesChanged, writing, activeBoardId, date, activeRecords, navigate]);

  const handleWithdrawDiary = useCallback(async (target: DiarySummary) => {
    if (busyRecordKey) return;
    setBusyRecordKey(`diary:${target.id}`);
    setDiaryActionError('');
    try {
      await withdrawDiary(target.id, target.version);
      setDiaries(prev =>
        prev.map(item =>
          item.id === target.id ? { ...item, withdrawn: true, version: item.version + 1 } : item,
        ),
      );
      setDiaryActionTargetId(null);
      setRetry(v => v + 1);
      onDiariesChanged?.();
    } catch (err: unknown) {
      setRetry(v => v + 1);
      setDiaryActionError(err instanceof Error ? err.message : '撤回来源失败');
    } finally {
      setBusyRecordKey(null);
    }
  }, [busyRecordKey, onDiariesChanged]);

  const handlePurgeDiary = useCallback(async (target: DiarySummary) => {
    if (busyRecordKey) return;
    const recordKey = `diary:${target.id}`;
    setBusyRecordKey(recordKey);
    setDiaryActionError('');
    try {
      await purgeDiary(target.id, target.version, 'all');
      purgeDiaryClientCache(target.diary_date);
      setDiaries(prev => prev.filter(item => item.id !== target.id));
      setDiaryActionTargetId(null);
      onDiariesChanged?.();
      if (writing && !activeBoardId && date === target.diary_date) {
        const nextTarget = activeRecords.find(item => item.key !== recordKey)?.to ?? '/write';
        navigate(nextTarget);
      }
    } catch (err: unknown) {
      setRetry(v => v + 1);
      setDiaryActionError(err instanceof Error ? err.message : '永久清除日记失败');
    } finally {
      setBusyRecordKey(null);
    }
  }, [busyRecordKey, onDiariesChanged, writing, activeBoardId, date, activeRecords, navigate]);

  useEffect(() => {
    const onLastEditedChange = () => {
      setLastEditedRoute(readLastEditedThinkingRoute());
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === LAST_EDITED_THINKING_ROUTE_KEY) {
        setLastEditedRoute(readLastEditedThinkingRoute());
      }
    };
    window.addEventListener(LAST_EDITED_THINKING_EVENT, onLastEditedChange);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(LAST_EDITED_THINKING_EVENT, onLastEditedChange);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  useEffect(() => {
    const command = (value: WorkspaceCommand) => {
      if (!authenticated) return;
      const openModalEl = document.querySelector('dialog[open], [role="dialog"]');
      if (value === 'search') {
        if (openModalEl && openModalEl !== searchDialog.current) return;
        openSearch();
      } else if (value === 'focus') {
        if (openModalEl) return;
        if (writing && !searchDialog.current?.open) onFocusChange(!focused);
      } else {
        const routes = { 'navigate:write': writeNavTarget, 'navigate:answer': '/answer', 'navigate:more': '/more', 'navigate:inbox': '/inbox' };
        searchDialog.current?.close();
        closeCompactSidebar();
        navigate(routes[value]);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        isImeKeyEvent(event) ||
        event.repeat ||
        !isPrimaryModifierKey(event, platform) ||
        !authenticated
      ) {
        return;
      }
      const key = event.key.toLowerCase();
      const openModalEl = document.querySelector('dialog[open], [role="dialog"]');
      const blocked = Boolean(openModalEl && openModalEl !== searchDialog.current);
      const isAtlas = openModalEl?.getAttribute('data-testid') === 'knowledge-atlas-modal';
      if (key === 'g' && event.shiftKey && (!blocked || isAtlas)) {
        event.preventDefault();
        searchDialog.current?.close();
        setAtlasOpen((prev) => !prev);
        return;
      }
      if (blocked) return;
      if (key === 'k' && !event.shiftKey) { event.preventDefault(); command('search'); return; }
      if (searchDialog.current?.open) return;
      if (key === 'b' && !event.shiftKey) { event.preventDefault(); toggleSidebar(); }
      if (key === 'n' && event.shiftKey) { event.preventDefault(); void handleCreateMindMap(); }
      if (key === 'f' && event.shiftKey && writing) { event.preventDefault(); command('focus'); }
    };
    const unsubscribe = window.pensieveWorkspace?.onCommand(command);
    window.addEventListener('keydown', onKeyDown);
    return () => { unsubscribe?.(); window.removeEventListener('keydown', onKeyDown); };
  }, [authenticated, focused, writing, writeNavTarget, platform, onFocusChange, navigate, closeCompactSidebar, toggleSidebar, handleCreateMindMap]);

  useEffect(() => {
    if (searchDialog.current?.open) document.getElementById(`desktop-search-result-${activeIndex}`)?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex, query]);

  useEffect(() => {
    const update = () => setActive(!document.hidden && document.hasFocus());
    update();
    document.addEventListener('visibilitychange', update);
    window.addEventListener('focus', update);
    window.addEventListener('blur', update);
    return () => {
      document.removeEventListener('visibilitychange', update);
      window.removeEventListener('focus', update);
      window.removeEventListener('blur', update);
    };
  }, []);

  useEffect(() => {
    const media = matchMedia('(max-width: 760px)');
    setCompactViewport(media.matches);
    const collapse = () => {
      setCompactViewport(media.matches);
      if (!media.matches) return;
      if (sidebar.current?.contains(document.activeElement)) main.current?.focus();
      setSidebarOpen(false);
    };
    media.addEventListener('change', collapse);
    return () => media.removeEventListener('change', collapse);
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    let cancelled = false;
    setListState('loading');
    void listDiaries().then(items => {
      if (cancelled) return;
      setDiaries(items.sort((a, b) => b.diary_date.localeCompare(a.diary_date)));
      setListState('ready');
    }).catch(() => { if (!cancelled) setListState('error'); });
    return () => { cancelled = true; };
  }, [authenticated, location.pathname, location.search, diaryRevision, retry]);

  useEffect(() => {
    if (!authenticated || !isApiAvailable()) return;
    const controller = new AbortController();
    void fetchThinkingBoards(controller.signal)
      .then(items => {
        if (!controller.signal.aborted) {
          setBoards(items);
          setBoardsLoaded(true);
        }
      })
      .catch(() => {
        // 读取失败不阻断侧栏主导航与最近记录
      });
    return () => controller.abort();
  }, [authenticated, location.pathname, location.search, diaryRevision, retry]);

  useEffect(() => {
    if (!confirmDeleteBoardId) return;
    const timer = window.setTimeout(() => setConfirmDeleteBoardId(null), 4000);
    return () => window.clearTimeout(timer);
  }, [confirmDeleteBoardId]);

  useEffect(() => {
    if (!authenticated || !isApiAvailable()) return;
    let activeController: AbortController | null = null;
    const refreshCaps = () => {
      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;
      void fetchThinkingCapabilities(controller.signal)
        .then((caps) => {
          if (!controller.signal.aborted) setRuntimeCaps(caps);
        })
        .catch(() => {});
    };
    refreshCaps();
    const unsubscribeModelConfig = window.pensieveWorkspace?.onModelConfigChanged?.(() => {
      refreshCaps();
      window.dispatchEvent(new CustomEvent('pensieve:model-config-changed'));
    });
    return () => {
      activeController?.abort();
      unsubscribeModelConfig?.();
    };
  }, [authenticated]);

  useEffect(() => {
    const bridge = window.pensieveWorkspace;
    if (!bridge) return;
    let cancelled = false;
    void bridge.isFullscreen?.().then((val) => {
      if (!cancelled) setFullscreen(Boolean(val));
    }).catch(() => {});
    const unsubFs = bridge.onFullscreenChange?.((val) => {
      if (!cancelled) setFullscreen(Boolean(val));
    });
    return () => {
      cancelled = true;
      unsubFs?.();
    };
  }, []);

  useEffect(() => {
    if (!authenticated || !writing) return;
    const setLastDiary = window.pensieveWorkspace?.setLastDiary;
    if (!setLastDiary) return;
    const params = new URLSearchParams(location.search);
    const route = activeBoardId
      ? `/write?board=${encodeURIComponent(activeBoardId)}`
      : params.get('date')
        ? `/write?date=${encodeURIComponent(date)}`
        : '';
    if (route) {
      void setLastDiary(route).catch(() => {});
    } else if (location.pathname === '/write' && !location.search) {
      void setLastDiary('').catch(() => {});
    }
  }, [authenticated, writing, activeBoardId, date, location.pathname, location.search]);

  useEffect(() => {
    const onDragOver = (event: DragEvent) => {
      if (event.dataTransfer?.types?.includes('Files')) {
        event.preventDefault();
      }
    };
    const onDrop = (event: DragEvent) => {
      if (!event.defaultPrevented && event.dataTransfer?.types?.includes('Files')) {
        event.preventDefault();
      }
    };
    window.addEventListener('dragover', onDragOver);
    window.addEventListener('drop', onDrop);
    return () => {
      window.removeEventListener('dragover', onDragOver);
      window.removeEventListener('drop', onDrop);
    };
  }, []);

  useEffect(() => {
    const showToast = (detail: DesktopDownloadToastDetail) => {
      setDownloadToast(detail);
      if (downloadToastTimerRef.current !== null) {
        window.clearTimeout(downloadToastTimerRef.current);
      }
      downloadToastTimerRef.current = window.setTimeout(() => {
        setDownloadToast(null);
        downloadToastTimerRef.current = null;
      }, 6500);
    };
    const onCustomDownload = (event: Event) => {
      const detail = (event as CustomEvent<DesktopDownloadToastDetail>).detail;
      if (detail) showToast(detail);
    };
    window.addEventListener(DESKTOP_DOWNLOAD_TOAST_EVENT, onCustomDownload);
    const unsubNative = window.pensieveWorkspace?.onDownloadFinished?.((payload) => {
      showToast({
        ok: payload.ok,
        filename: payload.filename || '导出文件',
        path: payload.path,
        error: payload.ok ? undefined : '文件下载失败',
      });
    });
    return () => {
      window.removeEventListener(DESKTOP_DOWNLOAD_TOAST_EVENT, onCustomDownload);
      unsubNative?.();
      if (downloadToastTimerRef.current !== null) {
        window.clearTimeout(downloadToastTimerRef.current);
      }
    };
  }, []);

  const runtimeStatusLabel = useMemo(() => {
    if (!runtimeCaps?.runtime_mode) return '本机离线可写';
    if (runtimeCaps.runtime_mode === 'local_sglang') return '本地 SGLang · 离线可写';
    if (runtimeCaps.runtime_mode === 'hybrid') return '本地实时 + 云端深推';
    if (runtimeCaps.runtime_mode === 'cloud_api') {
      return runtimeCaps.primary_is_local ? '本机兼容引擎 · 离线可写' : '本机离线可写 · 云端推理';
    }
    return '本机离线可写';
  }, [runtimeCaps]);

  const clearFloatingTip = useCallback(() => {
    if (tipTimerRef.current !== null) {
      window.clearTimeout(tipTimerRef.current);
      tipTimerRef.current = null;
    }
    tipAnchorRef.current = null;
    setFloatingTip(null);
  }, []);

  const showFloatingTipFor = useCallback((el: HTMLElement, immediate = false) => {
    const text = el.getAttribute('data-tip')?.trim();
    if (!text) {
      clearFloatingTip();
      return;
    }
    if (tipTimerRef.current !== null) {
      window.clearTimeout(tipTimerRef.current);
      tipTimerRef.current = null;
    }
    const commit = () => {
      if (!el.isConnected) return;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      const placement: 'top' | 'bottom' = rect.top > 52 ? 'top' : 'bottom';
      const y = placement === 'top' ? rect.top - 7 : rect.bottom + 7;
      const vw = window.innerWidth || 1024;
      let align: 'center' | 'start' | 'end' = 'center';
      let x = rect.left + rect.width / 2;
      if (rect.left < 120) {
        align = 'start';
        x = Math.max(8, rect.left);
      } else if (rect.right > vw - 140) {
        align = 'end';
        x = Math.min(vw - 8, rect.right);
      }
      tipAnchorRef.current = el;
      setFloatingTip({ text, x, y, placement, align });
    };
    if (immediate || tipAnchorRef.current !== null) {
      commit();
    } else {
      tipTimerRef.current = window.setTimeout(commit, 70);
    }
  }, [clearFloatingTip]);

  useEffect(() => {
    return () => {
      if (tipTimerRef.current !== null) window.clearTimeout(tipTimerRef.current);
    };
  }, []);

  useEffect(() => {
    clearFloatingTip();
  }, [location.pathname, location.search, diaryActionTargetId, confirmDeleteBoardId, sidebarVisible, clearFloatingTip]);

  function renderRecordRow(item: RecentRecordItem, archivedSection: boolean) {
    if (item.kind === 'board') {
      const { board } = item;
      const isCurrentBoard = writing && activeBoardId === board.board_id;
      const confirming = confirmDeleteBoardId === board.board_id;
      const busy = busyRecordKey === item.key || deletingBoardId === board.board_id;
      return (
        <SidebarRecordRow
          key={item.key}
          kind="board"
          to={item.to}
          title={board.title}
          tooltip={board.preview ? `${board.title} — ${board.preview}` : board.title}
          active={isCurrentBoard}
          archived={archivedSection}
          badgeText={board.node_count > 0 ? String(board.node_count) : null}
          badgeAriaLabel={board.node_count > 0 ? `${board.node_count} 个节点` : undefined}
          confirmingDelete={confirming}
          busy={busy}
          archiveAriaLabel={archivedSection ? `取消归档思考画板 ${board.title}` : `归档思考画板 ${board.title}`}
          archiveTitle={archivedSection ? '取消归档，恢复到最近记录' : '归档此思考画板（保留全部内容与节点）'}
          deleteAriaLabel={`删除思考画板 ${board.title}`}
          deleteTitle="删除此思考画板"
          confirmDeleteAriaLabel={`确认删除思考画板 ${board.title}`}
          onNavigate={closeCompactSidebar}
          onToggleArchive={() => void handleToggleArchiveBoard(board)}
          onRequestDelete={() => setConfirmDeleteBoardId(board.board_id)}
          onConfirmDelete={() => void handleDeleteMindMap(board.board_id)}
          onCancelConfirmDelete={() => setConfirmDeleteBoardId(null)}
        />
      );
    }
    const { diary } = item;
    const currentDiary = writing && !activeBoardId && date === diary.diary_date;
    const busy = busyRecordKey === item.key;
    return (
      <SidebarRecordRow
        key={item.key}
        kind="diary"
        to={item.to}
        title={diary.diary_date}
        tooltip={diary.content_preview || diary.diary_date}
        active={currentDiary}
        archived={archivedSection}
        badgeText={diary.withdrawn ? '已撤回' : null}
        badgeAriaLabel={diary.withdrawn ? '已撤回来源' : undefined}
        badgeTone="muted"
        busy={busy}
        archiveAriaLabel={archivedSection ? `取消归档日记 ${diary.diary_date}` : `归档日记 ${diary.diary_date}`}
        archiveTitle={archivedSection ? '取消归档，恢复到最近记录' : '归档此日记（保留原文与数据集）'}
        deleteAriaLabel={`清除日记 ${diary.diary_date}`}
        deleteTitle="撤回或永久清除此日记"
        onNavigate={closeCompactSidebar}
        onToggleArchive={() => void handleToggleArchiveDiary(diary)}
        onRequestDelete={() => {
          setDiaryActionError('');
          setDiaryActionTargetId(diary.id);
        }}
      />
    );
  }

  return <div className={`app-layout desktop-workspace${writing ? ' app-layout--writing' : ''}`}
    data-platform={platform} data-fullscreen={fullscreen ? 'true' : undefined} data-focused={focused} data-editor-open={writing && editorExpanded} data-sidebar-open={sidebarVisible} data-active={active}
    onPointerOver={event => {
      const target = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-tip]') : null;
      if (!target) {
        if (tipAnchorRef.current) clearFloatingTip();
        return;
      }
      if (target !== tipAnchorRef.current) {
        showFloatingTipFor(target);
      }
    }}
    onPointerLeave={clearFloatingTip}
    onPointerDown={clearFloatingTip}
    onScrollCapture={clearFloatingTip}
    onFocusCapture={event => {
      const target = event.target instanceof HTMLElement ? event.target.closest<HTMLElement>('[data-tip]') : null;
      if (target && target.matches(':focus-visible')) {
        showFloatingTipFor(target, true);
      }
    }}
    onBlurCapture={clearFloatingTip}>
    <AuroraBackdrop />
    <header className="desktop-titlebar" data-tauri-drag-region="deep">
      <div className="desktop-titlebar-leading">
        {authenticated ? (
          <>
            <button
              type="button"
              className="desktop-sidebar-toggle-btn"
              data-sidebar-state={sidebarVisible ? 'expanded' : 'collapsed'}
              aria-label={sidebarVisible ? '收起侧栏' : '展开侧栏'}
              data-tip={`${sidebarVisible ? '收起侧栏' : '展开侧栏'}（${shortcut}B）`}
              aria-controls="desktop-sidebar"
              aria-expanded={sidebarVisible}
              aria-keyshortcuts={platform === 'mac' ? 'Meta+B' : 'Control+B'}
              onClick={toggleSidebar}
            >
              <SidebarToggleIcon expanded={sidebarVisible} />
            </button>
            <span className="desktop-titlebar-sep" aria-hidden="true" />
          </>
        ) : null}
        <div className="desktop-breadcrumb"><strong>Pensieve</strong><span aria-hidden="true">/</span><span>{authenticated ? pageTitle : '本机工作区'}</span></div>
      </div>
      <div className="desktop-toolbar-actions">
        {showToolbarUpdatePill && updateState ? (
          <button
            type="button"
            className="desktop-update-pill"
            data-phase={updateState.phase}
            disabled={updateState.phase === 'downloading' || updateState.phase === 'applying'}
            title={updateTooltip}
            onClick={handleUpdateClick}
          >
            <Icon kind="update" />
            <span>
              {updateState.phase === 'available'
                ? (updateState.updateMode === 'hot'
                  ? `热更新 v${updateState.latestVersion}`
                  : `新版 v${updateState.latestVersion} · 下载`)
                : updateState.phase === 'downloading'
                  ? `正在热更新 ${updateState.progressPercent ?? 0}%…`
                  : updateState.phase === 'applying'
                    ? '正在切换服务…'
                    : '更新失败 · 重试'}
            </span>
          </button>
        ) : null}
        {authenticated && (
          <button
            ref={atlasTriggerRef}
            type="button"
            data-testid="desktop-open-atlas-btn"
            aria-label="跨画板知识谱系"
            data-tip={`跨画板知识谱系与共引网络（${shortcut}⇧G）`}
            aria-keyshortcuts={platform === 'mac' ? 'Meta+Shift+G' : 'Control+Shift+G'}
            aria-pressed={atlasOpen || location.pathname === '/atlas'}
            onClick={() => {
              if (location.pathname !== '/atlas') setAtlasOpen(true);
            }}
          >
            <Icon kind="atlas" />
          </button>
        )}
        {authenticated && <button type="button" aria-label="搜索日记" data-tip={`搜索日记（${shortcut}K）`} aria-keyshortcuts={platform === 'mac' ? 'Meta+K' : 'Control+K'} onClick={openSearch}><Icon kind="search" /></button>}
        {authenticated && writing && onToggleEditor && <button type="button" aria-label={editorExpanded ? '收起悬浮输入框' : '展开悬浮输入框'} data-tip={`${editorExpanded ? '收起悬浮输入框' : '展开悬浮输入框'}（${shortcut}\\）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+\\' : 'Control+\\'}
          aria-pressed={editorExpanded} onClick={onToggleEditor}><Icon kind="editor" /></button>}
        {authenticated && writing && <button type="button" aria-label={focused ? '退出专注模式' : '进入专注模式'} data-tip={`${focused ? '退出专注模式' : '进入专注模式'}（${shortcut}Shift+F）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+Shift+F' : 'Control+Shift+F'}
          aria-pressed={focused} onClick={() => onFocusChange(!focused)}><Icon kind="focus" /></button>}
        {openModelSettings && <button type="button" aria-label="模型设置" data-tip={`模型设置与 API Key（${shortcut},）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+,' : 'Control+,'}
          onClick={() => openModelSettings()}><Icon kind="settings" /></button>}
        {soundButton}
        {themeButton}
      </div>
    </header>
    <div className="desktop-body">
      <motion.aside
        ref={sidebar}
        className="desktop-sidebar"
        id="desktop-sidebar"
        aria-label="工作区侧栏"
        aria-hidden={!sidebarVisible || undefined}
        inert={!sidebarVisible}
        data-state={sidebarState}
        initial={false}
        animate={{ width: sidebarVisible ? sidebarTargetWidth : 0 }}
        transition={
          instantSidebarMotion
            ? SIDEBAR_INSTANT
            : sidebarVisible
              ? SIDEBAR_EXPAND_SPRING
              : SIDEBAR_COLLAPSE_SHELL
        }
        onAnimationComplete={() => {
          if (!sidebarVisibleRef.current) {
            setSidebarSettledCollapsed(true);
          }
        }}
      >
        <motion.div
          className="desktop-sidebar-inner"
          initial={false}
          animate={{
            x: sidebarVisible ? 0 : -28,
            opacity: sidebarVisible ? 1 : 0,
          }}
          transition={
            instantSidebarMotion
              ? SIDEBAR_INSTANT
              : sidebarVisible
                ? {
                    x: SIDEBAR_EXPAND_SPRING,
                    opacity: { duration: 0.18, ease: SIDEBAR_EASE_OUT },
                  }
                : {
                    x: SIDEBAR_COLLAPSE_SHELL,
                    opacity: { duration: 0.14, ease: SIDEBAR_EASE_OUT },
                  }
          }
        >
        <div className="desktop-workspace-name">
          <BrandMark size={20} />
          <strong>Pensieve</strong>
          <span className="desktop-workspace-badge">本机</span>
        </div>
        <nav className="desktop-nav" aria-label="主导航" onClick={closeCompactSidebar}>
          {SIDEBAR_NAV.map(item => {
            const isWriteNav = item.to === '/write';
            const targetTo = isWriteNav ? writeNavTarget : item.to;
            const isActive = isWriteNav ? writing : location.pathname === item.to;
            const navLinkClass = [isActive ? 'active' : '', isWriteNav ? 'desktop-nav-link--with-action' : ''].filter(Boolean).join(' ') || undefined;
            const navLink = (
              <NavLink key={isWriteNav ? undefined : item.to} to={targetTo} className={navLinkClass}>
                {isActive ? (
                  <motion.span
                    layoutId="desktop-nav-pill"
                    className="desktop-nav-pill"
                    transition={PILL_SPRING}
                    aria-hidden="true"
                  />
                ) : null}
                <span className="desktop-nav-inner">
                  <Icon kind={item.icon} />
                  <span>{item.label}</span>
                </span>
              </NavLink>
            );
            if (!isWriteNav) return navLink;
            return (
              <div key={item.to} className={`desktop-nav-row${isActive ? ' is-active' : ''}`}>
                {navLink}
                <button
                  type="button"
                  className="desktop-nav-add-btn"
                  disabled={creatingBoard}
                  aria-label={creatingBoard ? '正在新建思考画板' : '新建思考画板'}
                  aria-keyshortcuts={platform === 'mac' ? 'Meta+Shift+N' : 'Control+Shift+N'}
                  data-tip={`新建思考画板（${shortcut}⇧N）`}
                  onClick={event => {
                    event.stopPropagation();
                    void handleCreateMindMap();
                  }}
                >
                  <Icon kind="plus" />
                </button>
              </div>
            );
          })}
          {boardError ? <p className="desktop-sidebar-inline-error" role="alert">{boardError}</p> : null}
        </nav>
        <div className="desktop-sidebar-lists">
          <section className="desktop-recents" aria-label="最近记录">
            <h2 className="desktop-section-label">
              <span>最近记录</span>
              <span className="desktop-section-label-actions">
                {activeRecords.length > 0 ? <small>{activeRecords.length}</small> : null}
                <button
                  type="button"
                  className="desktop-atlas-mini-btn"
                  data-tip={`打开跨画板知识谱系（${shortcut}⇧G）`}
                  aria-label="打开跨画板知识谱系"
                  onClick={() => {
                    if (location.pathname !== '/atlas') setAtlasOpen(true);
                  }}
                >
                  ⬡ 谱系
                </button>
              </span>
            </h2>
            {listState === 'loading' && recentRecords.length === 0 && <p role="status">正在读取记录…</p>}
            {listState === 'error' && recentRecords.length === 0 && <p role="alert">记录列表读取失败 <button onClick={() => setRetry(value => value + 1)}>重试</button></p>}
            {listState === 'ready' && activeRecords.length === 0 && (
              <p>
                {archivedRecords.length > 0
                  ? '最近记录均已收纳至下方「已归档」，也可点击上方 + 新建。'
                  : '写下第一篇记录或点击上方 + 新建思考画板后，会显示在这里。'}
              </p>
            )}
            <ul>
              <AnimatePresence initial={false}>
                {activeRecords.slice(0, visibleActiveLimit).map(item => renderRecordRow(item, false))}
              </AnimatePresence>
            </ul>
            {activeRecords.length > visibleActiveLimit ? (
              <button
                type="button"
                className="desktop-archived-toggle"
                onClick={() => setVisibleActiveLimit((prev) => prev + 50)}
              >
                <span>展开更多记录</span>
                <small>+{activeRecords.length - visibleActiveLimit}</small>
              </button>
            ) : null}
          </section>

          {archivedRecords.length > 0 ? (
            <section className="desktop-recents desktop-recents--archived" aria-label="已归档记录">
              <button
                type="button"
                className="desktop-archived-toggle"
                aria-expanded={archivedOpen}
                onClick={() => setArchivedOpen(prev => !prev)}
              >
                <span className={`desktop-archived-chevron${archivedOpen ? ' is-open' : ''}`} aria-hidden="true">
                  <Icon kind="chevronRight" />
                </span>
                <span>已归档</span>
                <small>{archivedRecords.length}</small>
              </button>
              {archivedOpen ? (
                <>
                  <ul>
                    <AnimatePresence initial={false}>
                      {archivedRecords.slice(0, visibleArchivedLimit).map(item => renderRecordRow(item, true))}
                    </AnimatePresence>
                  </ul>
                  {archivedRecords.length > visibleArchivedLimit ? (
                    <button
                      type="button"
                      className="desktop-archived-toggle"
                      onClick={() => setVisibleArchivedLimit((prev) => prev + 50)}
                    >
                      <span>展开更多归档</span>
                      <small>+{archivedRecords.length - visibleArchivedLimit}</small>
                    </button>
                  ) : null}
                </>
              ) : null}
            </section>
          ) : null}
        </div>
        <div className="desktop-sidebar-footer">
          {openModelSettings ? (
            <button
              type="button"
              className="desktop-sidebar-action desktop-sidebar-action--engine"
              onClick={() => openModelSettings()}
              title={`打开模型设置窗口，配置本地 SGLang 或云端 API Key（${shortcut},）`}
            >
              <Icon kind="settings" />
              <span className="desktop-sidebar-engine-copy">
                <strong>模型与 API Key</strong>
                <small>
                  <i className="desktop-status-dot" aria-hidden="true" />
                  {runtimeStatusLabel}
                </small>
              </span>
              <kbd>{shortcut},</kbd>
            </button>
          ) : (
            <span className="desktop-status-pill"><i aria-hidden="true" />{runtimeStatusLabel}</span>
          )}
          {hasUpdateBridge ? (
            <button
              type="button"
              className={`desktop-sidebar-action desktop-sidebar-action--compact${
                updateState?.phase === 'available'
                  ? ' desktop-sidebar-action--accent'
                  : updateState?.phase === 'error'
                    ? ' desktop-sidebar-action--error'
                    : ''
              }`}
              disabled={updateBusy}
              onClick={handleUpdateClick}
              title={updateTooltip}
            >
              <Icon kind="update" />
              <span>
                {updateState?.phase === 'available'
                  ? (updateState.updateMode === 'hot'
                    ? `立即热更新 v${updateState.latestVersion}`
                    : `下载新版 v${updateState.latestVersion}`)
                  : updateState?.phase === 'checking'
                    ? '正在检查更新…'
                    : updateState?.phase === 'downloading'
                      ? `正在下载 ${updateState.progressPercent ?? 0}%…`
                      : updateState?.phase === 'applying'
                        ? '正在重启本地服务…'
                        : updateState?.phase === 'up-to-date'
                          ? '已是最新版本'
                          : updateState?.phase === 'applied'
                            ? '已完成热更新'
                            : updateState?.phase === 'offline'
                              ? '离线模式'
                              : updateState?.phase === 'error'
                                ? '更新失败 · 点击重试'
                                : '检查更新'}
              </span>
              <kbd>
                {updateState?.phase === 'available' && bundleSizeLabel
                  ? bundleSizeLabel
                  : updateState?.currentVersion
                    ? `v${updateState.currentVersion}`
                    : '更新'}
              </kbd>
            </button>
          ) : null}
        </div>
        </motion.div>
        <div
          className="desktop-sidebar-rail"
          aria-hidden="true"
          title={`点击收起侧栏（${shortcut}B）`}
          onClick={toggleSidebar}
        />
      </motion.aside>
      <main ref={main} tabIndex={-1} className="shell-main desktop-main">{children}</main>
    </div>
    <dialog ref={searchDialog} className="desktop-search" aria-labelledby="desktop-search-title"
      onCancel={event => {
        if (
          isImeKeyEvent(
            {},
            {
              composing: searchComposingRef.current,
              lastCompositionEndAt: searchLastCompEndRef.current,
            },
          )
        ) {
          event.preventDefault();
        }
      }}
      onClose={() => {
        searchComposingRef.current = false;
        if (searchOrigin.current?.isConnected) searchOrigin.current.focus();
      }}
      onMouseDown={event => { if (event.target === event.currentTarget) searchDialog.current?.close(); }}
      onKeyDown={event => {
        if (
          isImeKeyEvent(event, {
            composing: searchComposingRef.current,
            lastCompositionEndAt: searchLastCompEndRef.current,
          })
        ) {
          return;
        }
        if (event.key === 'Escape') { event.preventDefault(); searchDialog.current?.close(); }
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          if (searchMatches.length) setSelected((activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + searchMatches.length) % searchMatches.length);
        }
        if (event.key === 'Enter' && (event.target === searchInput.current || event.target instanceof HTMLElement && event.target.getAttribute('role') === 'option')) {
          event.preventDefault();
          const entry = searchMatches[activeIndex];
          if (entry && listState === 'ready') openSearchItem(entry);
        }
        if (event.key === 'Tab') {
          const controls = searchDialog.current?.querySelectorAll<HTMLElement>('input, button:not([tabindex="-1"])');
          const first = controls?.[0];
          const last = controls?.[controls.length - 1];
          if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
        }
      }}>
      <header className="desktop-search-head">
        <h2 id="desktop-search-title">快速打开日记</h2>
        <button type="button" className="desktop-search-esc" aria-label="关闭日记搜索" onClick={() => searchDialog.current?.close()}>Esc</button>
      </header>
      <div className="desktop-search-input-wrap">
        <label htmlFor="desktop-search-input" className="sr-only">按日期或摘要搜索</label>
        <input ref={searchInput} id="desktop-search-input" type="search" role="combobox" autoComplete="off"
          aria-expanded="true" aria-autocomplete="list" aria-controls="desktop-search-results"
          aria-activedescendant={listState === 'ready' && searchMatches.length ? `desktop-search-result-${activeIndex}` : undefined}
          placeholder="输入关键词检索语义卡片、画板、日记原文、资料库或日期…" value={query}
          onCompositionStart={() => { searchComposingRef.current = true; }}
          onCompositionEnd={() => {
            searchComposingRef.current = false;
            searchLastCompEndRef.current = readImeTimestamp();
          }}
          onChange={event => { setQuery(event.target.value); setSelected(0); }} />
      </div>
      {listState === 'loading' && <p className="desktop-search-count" role="status">正在读取日记…</p>}
      {listState === 'error' && <p className="desktop-search-count" role="alert">日记列表读取失败 <button onClick={() => setRetry(value => value + 1)}>重试</button></p>}
      {listState === 'ready' && (
        <p className="desktop-search-count" role="status">
          {searchMatches.length
            ? `${searchMatches.length} 项匹配${remoteSearching ? '（正在深度检索卡片与全文…）' : ''} · ↑ ↓ 选择，Enter 直达`
            : remoteSearching
              ? '正在检索全库语义卡片与文献…'
              : '没有找到匹配的卡片、画板、日记或资料'}
        </p>
      )}
      <ul id="desktop-search-results" role="listbox" aria-label="全局检索结果">
        {listState === 'ready' && searchMatches.map((entry, index) => (
          <li
            key={
              entry.kind === 'board'
                ? `board:${entry.board.board_id}`
                : entry.kind === 'remote'
                  ? `remote:${entry.hit.kind}:${entry.hit.id}`
                  : entry.kind === 'direct-date'
                    ? `direct:${entry.diaryDate}`
                    : entry.diary.id
            }
          >
            <button
              type="button"
              role="option"
              id={`desktop-search-result-${index}`}
              aria-selected={index === activeIndex}
              tabIndex={-1}
              onMouseEnter={() => setSelected(index)}
              onClick={() => openSearchItem(entry)}
            >
              {entry.kind === 'remote' ? (
                <>
                  <strong>
                    {entry.hit.badge}
                    {entry.hit.dev_status && DEV_STATUS_META[entry.hit.dev_status]
                      ? ` · ${DEV_STATUS_META[entry.hit.dev_status].icon} ${DEV_STATUS_META[entry.hit.dev_status].shortLabel}`
                      : ''}{' '}
                    · {entry.hit.title}
                  </strong>
                  <span>{entry.hit.snippet}</span>
                </>
              ) : entry.kind === 'board' ? (
                <>
                  <strong>画板 · {entry.board.title}</strong>
                  <span>{entry.board.preview || `${entry.board.node_count} 个节点`}</span>
                </>
              ) : entry.kind === 'direct-date' ? (
                <>
                  <strong>打开 {entry.diaryDate} 日记</strong>
                  <span>直达该日期空白日记页并开始记录</span>
                </>
              ) : (
                <>
                  <strong>{entry.diary.diary_date}</strong>
                  <span>{entry.diary.content_preview || '暂无摘要'}</span>
                </>
              )}
            </button>
          </li>
        ))}
      </ul>
    </dialog>
    <ConfirmDialog
      open={diaryActionTarget !== null}
      title={diaryActionTarget ? `处理日记 ${diaryActionTarget.diary_date}？` : ''}
      onClose={() => {
        if (!busyRecordKey) {
          setDiaryActionTargetId(null);
          setDiaryActionError('');
        }
      }}
    >
      <div className="desktop-diary-dialog-body">
        <p>
          <strong>永久清除</strong>将不可恢复地删除 {diaryActionTarget?.diary_date} 的原文、关联思考图谱及派生的候选、数据条目、题目与记忆。
        </p>
        <ul className="desktop-diary-dialog-options">
          {!diaryActionTarget?.archived_at ? (
            <li>
              <strong>归档收纳</strong>：从「最近记录」移入「已归档」，完整保留原文、图谱与数据集，随时可恢复。
            </li>
          ) : null}
          {!diaryActionTarget?.withdrawn ? (
            <li>
              <strong>仅撤回来源</strong>：保留日记原文供翻阅，但使派生出的候选与数据条目失效，退出旁路召回与导出。
            </li>
          ) : (
            <li>当前日记已处于「已撤回来源」状态。</li>
          )}
        </ul>
        {diaryActionError ? (
          <p className="ps-banner ps-banner--error" role="alert">{diaryActionError}</p>
        ) : null}
      </div>
      <div className="ps-modal-actions desktop-diary-dialog-actions">
        <button
          type="button"
          className="ps-btn ps-btn--sm"
          autoFocus
          disabled={Boolean(busyRecordKey)}
          onClick={() => {
            setDiaryActionTargetId(null);
            setDiaryActionError('');
          }}
        >
          取消
        </button>
        {diaryActionTarget && !diaryActionTarget.archived_at ? (
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            disabled={Boolean(busyRecordKey)}
            onClick={() => {
              const target = diaryActionTarget;
              void handleToggleArchiveDiary(target).then((ok) => {
                if (ok) {
                  setDiaryActionTargetId(null);
                  setDiaryActionError('');
                }
              });
            }}
          >
            归档收纳
          </button>
        ) : null}
        {diaryActionTarget && !diaryActionTarget.withdrawn ? (
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            disabled={Boolean(busyRecordKey)}
            onClick={() => void handleWithdrawDiary(diaryActionTarget)}
          >
            仅撤回来源
          </button>
        ) : null}
        <button
          type="button"
          className="ps-btn ps-btn--danger ps-btn--sm"
          disabled={Boolean(busyRecordKey)}
          onClick={() => {
            if (diaryActionTarget) void handlePurgeDiary(diaryActionTarget);
          }}
        >
          确认永久清除
        </button>
      </div>
    </ConfirmDialog>
    {atlasOpen && location.pathname !== '/atlas' ? (
      <Suspense fallback={null}>
        <KnowledgeAtlasModal
          open={atlasOpen}
          activeBoardId={activeBoardId}
          activeDiaryDate={writing && !activeBoardId ? date : null}
          returnFocusRef={atlasTriggerRef}
          onClose={() => setAtlasOpen(false)}
          onNavigateRoute={(route) => {
            setAtlasOpen(false);
            if (route.startsWith('/write')) {
              recordLastEditedThinkingRoute(route.split('&focus_node=')[0] ?? route);
            }
            closeCompactSidebar();
            navigate(route);
          }}
        />
      </Suspense>
    ) : null}
    {floatingTip ? (
      <div
        className="desktop-floating-tip"
        role="tooltip"
        data-placement={floatingTip.placement}
        data-align={floatingTip.align}
        style={{ left: `${floatingTip.x}px`, top: `${floatingTip.y}px` }}
      >
        {floatingTip.text}
      </div>
    ) : null}
    {downloadToast ? (
      <div
        className={`desktop-download-toast${downloadToast.ok ? '' : ' is-error'}`}
        role="status"
        aria-live="polite"
      >
        <div className="desktop-download-toast-copy">
          <strong>{downloadToast.ok ? `已保存 ${downloadToast.filename}` : '保存失败'}</strong>
          <span>
            {downloadToast.ok
              ? (downloadToast.path || '已保存至系统下载目录')
              : (downloadToast.error || downloadToast.filename)}
          </span>
        </div>
        <div className="desktop-download-toast-actions">
          {downloadToast.ok && downloadToast.path && window.pensieveWorkspace?.revealFile ? (
            <button
              type="button"
              className="desktop-download-toast-btn"
              onClick={() => {
                if (downloadToast.path) {
                  void window.pensieveWorkspace?.revealFile?.(downloadToast.path);
                }
              }}
            >
              {platform === 'mac' ? '在访达中显示' : '打开所在文件夹'}
            </button>
          ) : null}
          <button
            type="button"
            className="desktop-download-toast-close"
            aria-label="关闭保存提示"
            onClick={() => setDownloadToast(null)}
          >
            ×
          </button>
        </div>
      </div>
    ) : null}
  </div>;
}
