import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLocation, useNavigate } from 'react-router-dom';
import { isApiAvailable } from '../../api/base';
import { listDiaries } from '../../api/client';
import type { DiarySummary } from '../../types/diary';
import {
  createThinkingBoard,
  fetchThinkingBoards,
  type ThinkingBoardSummary,
} from '../thinking/api';
import { isValidIsoCalendarDate, recordLastEditedThinkingRoute } from './storageKeys';

type SwitcherEntry =
  | {
      kind: 'board';
      key: string;
      title: string;
      subtitle: string;
      badge: string;
      to: string;
      sortKey: string;
    }
  | {
      kind: 'diary';
      key: string;
      title: string;
      subtitle: string;
      badge: string;
      to: string;
      sortKey: string;
    };

function todayIso(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

export function WebRecordSwitcher({ diaryRevision }: { diaryRevision: number }) {
  const location = useLocation();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  const [boards, setBoards] = useState<ThinkingBoardSummary[]>([]);
  const [diaries, setDiaries] = useState<DiarySummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [creating, setCreating] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [error, setError] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const originFocusRef = useRef<HTMLElement | null>(null);

  const isMac = typeof navigator !== 'undefined' && navigator.platform.includes('Mac');
  const shortcutLabel = isMac ? '⌘K' : 'Ctrl+K';
  const writing = location.pathname === '/write' || location.pathname === '/';
  const params = new URLSearchParams(location.search);
  const activeBoardId = writing ? params.get('board') : null;
  const activeDate = writing && !activeBoardId ? (params.get('date') ?? todayIso()) : null;

  const closeModal = useCallback((restoreFocus = true) => {
    setOpen(false);
    if (restoreFocus) {
      requestAnimationFrame(() => {
        const prev = originFocusRef.current;
        if (prev && prev.isConnected) prev.focus();
        else triggerRef.current?.focus();
      });
    }
  }, []);

  const refreshLists = useCallback(async () => {
    if (!isApiAvailable()) return;
    setLoading(true);
    setError('');
    try {
      const [boardItems, diaryItems] = await Promise.all([
        fetchThinkingBoards().catch(() => [] as ThinkingBoardSummary[]),
        listDiaries().catch(() => [] as DiarySummary[]),
      ]);
      setBoards(boardItems);
      setDiaries(diaryItems);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : '读取记录失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!isApiAvailable()) return;
    void refreshLists();
  }, [refreshLists, diaryRevision]);

  const handleCreateBoard = useCallback(async () => {
    if (creating || !isApiAvailable()) return;
    setCreating(true);
    setError('');
    try {
      const created = await createThinkingBoard();
      const route = `/write?board=${encodeURIComponent(created.board_id)}`;
      setBoards((prev) => [created, ...prev.filter((b) => b.board_id !== created.board_id)]);
      recordLastEditedThinkingRoute(route);
      closeModal(false);
      navigate(route);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : '新建思考画板失败');
    } finally {
      setCreating(false);
    }
  }, [creating, closeModal, navigate]);

  const openModal = useCallback(() => {
    originFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setQuery('');
    setSelected(0);
    setOpen(true);
    void refreshLists();
  }, [refreshLists]);

  useEffect(() => {
    if (!open) return;
    requestAnimationFrame(() => inputRef.current?.focus());
  }, [open]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || event.altKey) return;
      if (!(event.metaKey || event.ctrlKey)) return;
      const openModalEl = document.querySelector('dialog[open], [role="dialog"]');
      const hasOtherModal = Boolean(openModalEl && openModalEl !== dialogRef.current);
      if (hasOtherModal) return;
      const key = event.key.toLowerCase();
      if (key === 'k' && !event.shiftKey) {
        event.preventDefault();
        if (open) closeModal(true);
        else openModal();
      } else if (key === 'n' && event.shiftKey && !open) {
        event.preventDefault();
        void handleCreateBoard();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, openModal, closeModal, handleCreateBoard]);

  const archivedCount = useMemo(
    () =>
      boards.filter((b) => Boolean(b.archived_at)).length +
      diaries.filter((d) => Boolean(d.archived_at)).length,
    [boards, diaries],
  );

  const entries = useMemo<SwitcherEntry[]>(() => {
    const q = query.trim().toLocaleLowerCase();
    const boardEntries: SwitcherEntry[] = boards
      .filter((b) => showArchived || !b.archived_at)
      .filter((b) => !q || `${b.title} ${b.preview}`.toLocaleLowerCase().includes(q))
      .map((b) => ({
        kind: 'board',
        key: `board:${b.board_id}`,
        title: b.archived_at ? `${b.title}（已归档）` : b.title,
        subtitle: b.preview || '空白思考画板',
        badge: b.node_count > 0 ? `画板 · ${b.node_count} 节点` : '思考画板',
        to: `/write?board=${encodeURIComponent(b.board_id)}`,
        sortKey: b.updated_at,
      }));
    const diaryEntries: SwitcherEntry[] = diaries
      .filter((d) => showArchived || !d.archived_at)
      .filter((d) => !q || `${d.diary_date} ${d.content_preview}`.toLocaleLowerCase().includes(q))
      .map((d) => ({
        kind: 'diary',
        key: `diary:${d.id}`,
        title: d.archived_at ? `${d.diary_date}（已归档）` : d.diary_date,
        subtitle: d.content_preview || '空白日记',
        badge: '日记',
        to: `/write?date=${encodeURIComponent(d.diary_date)}`,
        sortKey: d.updated_at || d.diary_date,
      }));
    const combined = [...boardEntries, ...diaryEntries].sort((a, b) =>
      b.sortKey.localeCompare(a.sortKey),
    );
    if (isValidIsoCalendarDate(q) && !diaries.some((d) => d.diary_date === q)) {
      combined.push({
        kind: 'diary',
        key: `direct:${q}`,
        title: `打开 ${q} 日记`,
        subtitle: '直达指定日期空白日记页',
        badge: '指定日期',
        to: `/write?date=${encodeURIComponent(q)}`,
        sortKey: q,
      });
    }
    return combined;
  }, [boards, diaries, query, showArchived]);

  const visibleEntries = useMemo(() => entries.slice(0, 40), [entries]);
  const activeIdx = Math.min(selected, Math.max(0, visibleEntries.length - 1));

  useEffect(() => {
    if (!open || visibleEntries.length === 0) return;
    document.getElementById(`web-switcher-opt-${activeIdx}`)?.scrollIntoView({
      block: 'nearest',
    });
  }, [open, activeIdx, visibleEntries.length]);

  const activeBoardTitle = activeBoardId
    ? (boards.find((b) => b.board_id === activeBoardId)?.title ?? '思考画板')
    : null;
  const triggerLabel = activeBoardTitle
    ? `画板 · ${activeBoardTitle.slice(0, 12)}`
    : activeDate
      ? `日记 · ${activeDate}`
      : '切换画板与日记';

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className="ps-btn ps-btn--ghost ps-btn--sm web-switcher-trigger"
        aria-label="快速切换思考画板与日记"
        title={`快速切换或新建思考画板（${shortcutLabel}）`}
        onClick={openModal}
      >
        <span>{triggerLabel}</span>
        <span className="ps-kbd" aria-hidden="true">{shortcutLabel}</span>
      </button>

      {open && typeof document !== 'undefined'
        ? createPortal(
            <div
              className="tg-modal-backdrop"
              role="presentation"
              onClick={(e) => {
                if (e.target === e.currentTarget) closeModal(true);
              }}
            >
          <div
            ref={dialogRef}
            className="web-switcher-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="web-switcher-title"
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing) return;
              if (e.key === 'Tab') {
                const focusables = dialogRef.current?.querySelectorAll<HTMLElement>(
                  'input, button:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
                );
                if (focusables && focusables.length > 0) {
                  const first = focusables[0];
                  const last = focusables[focusables.length - 1];
                  if (first && last) {
                    if (e.shiftKey && document.activeElement === first) {
                      e.preventDefault();
                      last.focus();
                    } else if (!e.shiftKey && document.activeElement === last) {
                      e.preventDefault();
                      first.focus();
                    }
                  }
                }
              } else if (e.key === 'Escape') {
                e.preventDefault();
                closeModal(true);
              } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (visibleEntries.length > 0) {
                  setSelected(
                    (activeIdx + (e.key === 'ArrowDown' ? 1 : -1) + visibleEntries.length) %
                      visibleEntries.length,
                  );
                }
              } else if (e.key === 'Enter' && e.target === inputRef.current) {
                e.preventDefault();
                const target = visibleEntries[activeIdx];
                if (target) {
                  closeModal(false);
                  navigate(target.to);
                }
              }
            }}
          >
            <div className="web-switcher-head">
              <h2 id="web-switcher-title">切换思考画板与日记</h2>
              <div className="ps-focus-secondary-actions">
                {archivedCount > 0 ? (
                  <button
                    type="button"
                    className={`ps-btn ps-btn--ghost ps-btn--sm${showArchived ? ' ps-btn--soft' : ''}`}
                    aria-pressed={showArchived}
                    onClick={() => {
                      setShowArchived((prev) => !prev);
                      setSelected(0);
                    }}
                  >
                    {showArchived ? '隐藏已归档' : `含已归档 (${archivedCount})`}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="ps-btn ps-btn--soft ps-btn--sm"
                  disabled={creating || !isApiAvailable()}
                  onClick={() => void handleCreateBoard()}
                >
                  {creating ? '新建中…' : '+ 新建思考画板'}
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  onClick={() => {
                    closeModal(false);
                    navigate(`/write?date=${todayIso()}`);
                  }}
                >
                  今日日记
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  aria-label="关闭切换面板"
                  onClick={() => closeModal(true)}
                >
                  Esc
                </button>
              </div>
            </div>

            <div className="web-switcher-search">
              <input
                ref={inputRef}
                type="search"
                className="ps-input"
                aria-label="搜索思考画板或日记"
                placeholder="输入画板标题、日期（YYYY-MM-DD）或关键词筛选…"
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value);
                  setSelected(0);
                }}
              />
            </div>

            {error ? (
              <p className="ps-banner ps-banner--error" role="alert">
                {error}
              </p>
            ) : null}

            <ul className="web-switcher-list" role="listbox" aria-label="画板与日记列表">
              {loading && visibleEntries.length === 0 ? (
                <li className="web-switcher-empty">正在读取列表…</li>
              ) : visibleEntries.length === 0 ? (
                <li className="web-switcher-empty">
                  没有匹配的记录，可点击右上角「+ 新建思考画板」直接开启新议题。
                </li>
              ) : (
                visibleEntries.map((entry, idx) => (
                  <li key={entry.key}>
                    <button
                      id={`web-switcher-opt-${idx}`}
                      type="button"
                      role="option"
                      aria-selected={idx === activeIdx}
                      className={`web-switcher-option${idx === activeIdx ? ' is-active' : ''}`}
                      onMouseEnter={() => setSelected(idx)}
                      onClick={() => {
                        closeModal(false);
                        navigate(entry.to);
                      }}
                    >
                      <div className="web-switcher-option-top">
                        <strong>{entry.title}</strong>
                        <span className={`ps-badge${entry.kind === 'board' ? ' ps-badge--issue' : ''}`}>
                          {entry.badge}
                        </span>
                      </div>
                      <span className="web-switcher-option-sub">{entry.subtitle}</span>
                    </button>
                  </li>
                ))
              )}
            </ul>
          </div>
        </div>,
            document.body,
          )
        : null}
    </>
  );
}
