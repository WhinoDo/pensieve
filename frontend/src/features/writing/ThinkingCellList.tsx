import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  type KeyboardEvent as ReactKeyboardEvent,
  type RefObject,
} from 'react';
import {
  buildEditorBackdropSegments,
  CARD_META,
  type EditorSpotlightSpan,
  type GhostInputSlot,
  type ThinkingNode,
} from '../thinking/types';
import {
  mapGlobalCpSpanToCellUtf16,
  type EditorSyncMode,
  type ThinkingCell,
  type ThinkingCellSpan,
} from './thinkingCells';

export interface CellFocusRequest {
  cellId: string;
  offset: number;
  nonce: number;
}

export interface ThinkingCellListProps {
  cells: readonly ThinkingCell[];
  cellSpans: readonly ThinkingCellSpan[];
  nodesById: ReadonlyMap<string, ThinkingNode>;
  nodeIdsByCellId: ReadonlyMap<string, string[]>;
  syncMode: EditorSyncMode;
  runningCellId: string | null;
  dirtyCellIds: ReadonlySet<string>;
  syncedCellIds: ReadonlySet<string>;
  activeCellId: string | null;
  linkedCellId: string | null;
  isBoardMode: boolean;
  readOnly: boolean;
  composing: boolean;
  ghostSlots: readonly GhostInputSlot[];
  activeSpotlight: EditorSpotlightSpan | null;
  displayedText: string;
  focusRequest: CellFocusRequest | null;
  primaryTextareaRef: RefObject<HTMLTextAreaElement | null>;
  onCellChange: (cellId: string, nextText: string, caretUtf16: number) => void;
  onCellFocus: (cellId: string, caretUtf16: number) => void;
  onCellBlur: () => void;
  onCellSelect: (cellId: string, caretUtf16: number) => void;
  onCellHover: (cellId: string | null) => void;
  onRunCell: (cellId: string, mode: 'stay' | 'advance' | 'insert-below') => void;
  onClearCell: (cellId: string) => void;
  onDeleteCell: (cellId: string) => void;
  onInsertCellBelow: (cellId: string) => void;
  onAppendCell: () => void;
  onCompositionStart: () => void;
  onCompositionEnd: () => void;
  onSubmitAll: () => void;
}

/** 将全局聚光灯 UTF-16 范围映射到单个思考格内的局部 UTF-16 范围。 */
function mapSpotlightToCell(
  span: ThinkingCellSpan,
  spotlight: EditorSpotlightSpan | null,
): EditorSpotlightSpan | null {
  if (!spotlight) return null;
  const overlapStart = Math.max(span.utf16Start, spotlight.start);
  const overlapEnd = Math.min(span.utf16End, spotlight.end);
  if (overlapEnd <= overlapStart) return null;
  return {
    start: overlapStart - span.utf16Start,
    end: overlapEnd - span.utf16Start,
    fresh: spotlight.fresh,
  };
}

/** 将全局盲点动态输入槽映射到单个思考格内的局部 UTF-16 范围。 */
function mapGhostSlotsToCell(
  span: ThinkingCellSpan,
  slots: readonly GhostInputSlot[],
): GhostInputSlot[] {
  if (slots.length === 0) return [];
  const mapped: GhostInputSlot[] = [];
  for (const slot of slots) {
    if (slot.prefixStart < span.utf16Start || slot.prefixStart > span.utf16End) continue;
    const prefixStart = Math.max(0, slot.prefixStart - span.utf16Start);
    const prefixEnd = Math.max(prefixStart, Math.min(span.text.length, slot.prefixEnd - span.utf16Start));
    const answerStart = Math.max(0, Math.min(span.text.length, slot.answerStart - span.utf16Start));
    const answerEnd = Math.max(answerStart, Math.min(span.text.length, slot.answerEnd - span.utf16Start));
    mapped.push({
      ...slot,
      prefixStart,
      prefixEnd,
      answerStart,
      answerEnd,
    });
  }
  return mapped;
}

/** 为左轨生成精简的卡片类型分布图标（最多显示 3 种类型避免拥挤）。 */
function summarizeCellCards(
  nodeIds: readonly string[],
  nodesById: ReadonlyMap<string, ThinkingNode>,
): { count: number; tooltip: string; icons: string } {
  const count = nodeIds.length;
  if (count === 0) return { count: 0, tooltip: '', icons: '' };
  const byKind = new Map<string, number>();
  for (const id of nodeIds) {
    const node = nodesById.get(id);
    if (!node) continue;
    byKind.set(node.kind, (byKind.get(node.kind) ?? 0) + 1);
  }
  const entries = Array.from(byKind.entries());
  const icons = entries
    .slice(0, 2)
    .map(([kind]) => CARD_META[kind as ThinkingNode['kind']]?.icon ?? '•')
    .join('');
  const tooltip = entries
    .map(([kind, n]) => `${CARD_META[kind as ThinkingNode['kind']]?.badge ?? kind} ${n}`)
    .join(' · ');
  return { count, tooltip, icons };
}

export function ThinkingCellList({
  cells,
  cellSpans,
  nodesById,
  nodeIdsByCellId,
  syncMode,
  runningCellId,
  dirtyCellIds,
  syncedCellIds,
  activeCellId,
  linkedCellId,
  isBoardMode,
  readOnly,
  composing,
  ghostSlots,
  activeSpotlight,
  displayedText,
  focusRequest,
  primaryTextareaRef,
  onCellChange,
  onCellFocus,
  onCellBlur,
  onCellSelect,
  onCellHover,
  onRunCell,
  onClearCell,
  onDeleteCell,
  onInsertCellBelow,
  onAppendCell,
  onCompositionStart,
  onCompositionEnd,
  onSubmitAll,
}: ThinkingCellListProps) {
  const stackRef = useRef<HTMLDivElement>(null);
  const textareaMapRef = useRef<Map<string, HTMLTextAreaElement>>(new Map());
  const cellElMapRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const backdropMapRef = useRef<Map<string, HTMLDivElement>>(new Map());

  const registerTextarea = useCallback(
    (cellId: string, index: number, el: HTMLTextAreaElement | null) => {
      if (el) textareaMapRef.current.set(cellId, el);
      else textareaMapRef.current.delete(cellId);
      if (index === 0) {
        (primaryTextareaRef as { current: HTMLTextAreaElement | null }).current = el;
      }
    },
    [primaryTextareaRef],
  );

  // 显式焦点迁移（Shift+Enter 推进、退格回上一格、盲点卡成格聚焦、删除格后回落）
  useEffect(() => {
    if (!focusRequest) return;
    const { cellId, offset } = focusRequest;
    const raf = window.requestAnimationFrame(() => {
      const el = textareaMapRef.current.get(cellId);
      if (!el) return;
      el.focus();
      const clamped = Math.max(0, Math.min(el.value.length, offset));
      el.setSelectionRange(clamped, clamped);
      cellElMapRef.current.get(cellId)?.scrollIntoView({ block: 'nearest' });
    });
    return () => window.cancelAnimationFrame(raf);
  }, [focusRequest]);

  // 右侧卡片被悬停或选中时，平滑滚动定位到所属思考格（不抢焦点）
  useEffect(() => {
    if (!linkedCellId) return;
    const row = cellElMapRef.current.get(linkedCellId);
    const stack = stackRef.current;
    if (!row || !stack) return;
    const rowRect = row.getBoundingClientRect();
    const stackRect = stack.getBoundingClientRect();
    if (rowRect.top < stackRect.top + 8 || rowRect.bottom > stackRect.bottom - 8) {
      row.scrollIntoView({ block: 'nearest' });
    }
  }, [linkedCellId]);

  // 同步各格空盲点输入槽的动态渐变下划线宽度
  useLayoutEffect(() => {
    for (const [cellId, backdrop] of backdropMapRef.current.entries()) {
      const anchors = backdrop.querySelectorAll<HTMLElement>('.editor-ghost-slot--empty');
      if (anchors.length === 0) continue;
      const bRect = backdrop.getBoundingClientRect();
      const padRight = parseFloat(window.getComputedStyle(backdrop).paddingRight) || 10;
      const usableRight = bRect.right - padRight;
      for (const anchor of anchors) {
        const aRect = anchor.getBoundingClientRect();
        const avail = Math.max(0, usableRight - aRect.left);
        const clampedW = Math.max(16, Math.min(104, Math.floor(avail)));
        anchor.style.setProperty('--tg-ghost-empty-w', `${clampedW}px`);
      }
      void cellId;
    }
  }, [cells, ghostSlots, displayedText]);

  const handleKeyDown = useCallback(
    (
      event: ReactKeyboardEvent<HTMLTextAreaElement>,
      cell: ThinkingCell,
      index: number,
    ) => {
      if (event.nativeEvent.isComposing || composing) return;
      const isMod = event.metaKey || event.ctrlKey;

      // Cmd/Ctrl + Shift + Enter：整篇「完成记录 / 保存检查点」
      if (isMod && event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        onSubmitAll();
        return;
      }

      // Cmd/Ctrl + Enter：Jupyter 原地运行当前思考格
      if (isMod && !event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        onRunCell(cell.id, 'stay');
        return;
      }

      // Shift + Enter：运行当前思考格并推进到下一格（末尾非空时自动新建下一格）
      if (event.shiftKey && !isMod && !event.altKey && event.key === 'Enter') {
        event.preventDefault();
        onRunCell(cell.id, 'advance');
        return;
      }

      // Alt/Option + Enter：运行当前格并强制在下方新建空白思考格
      if (event.altKey && !isMod && !event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        onRunCell(cell.id, 'insert-below');
        return;
      }

      // 空思考格退格（总格数 > 1）：移除空格并接回上一格末尾
      if (
        !isMod &&
        !event.altKey &&
        !event.shiftKey &&
        event.key === 'Backspace' &&
        cell.text.length === 0 &&
        cells.length > 1
      ) {
        event.preventDefault();
        onDeleteCell(cell.id);
        return;
      }

      const el = event.currentTarget;
      const selStart = el.selectionStart ?? 0;
      const selEnd = el.selectionEnd ?? 0;
      if (!isMod && !event.altKey && !event.shiftKey && selStart === selEnd) {
        if (event.key === 'ArrowUp' && selStart === 0 && index > 0) {
          const prevCell = cells[index - 1];
          if (prevCell) {
            event.preventDefault();
            const prevEl = textareaMapRef.current.get(prevCell.id);
            if (prevEl) {
              prevEl.focus();
              prevEl.setSelectionRange(prevEl.value.length, prevEl.value.length);
            }
          }
          return;
        }
        if (event.key === 'ArrowDown' && selStart === el.value.length && index < cells.length - 1) {
          const nextCell = cells[index + 1];
          if (nextCell) {
            event.preventDefault();
            const nextEl = textareaMapRef.current.get(nextCell.id);
            if (nextEl) {
              nextEl.focus();
              nextEl.setSelectionRange(0, 0);
            }
          }
        }
      }
    },
    [cells, composing, onDeleteCell, onRunCell, onSubmitAll],
  );

  const cellRenderedRows = useMemo(() => {
    return cells.map((cell, index) => {
      const span = cellSpans[index];
      const cellGhostSlots = span ? mapGhostSlotsToCell(span, ghostSlots) : [];
      const cellSpotlight = span ? mapSpotlightToCell(span, activeSpotlight) : null;
      const segments = buildEditorBackdropSegments(cell.text, cellSpotlight, cellGhostSlots);
      const ownedNodeIds = nodeIdsByCellId.get(cell.id) ?? [];
      const summary = summarizeCellCards(ownedNodeIds, nodesById);
      const hasGhostSeed = cellGhostSlots.length > 0;
      return {
        cell,
        index,
        span,
        segments,
        ownedNodeIds,
        summary,
        hasGhostSeed,
      };
    });
  }, [cells, cellSpans, ghostSlots, activeSpotlight, nodeIdsByCellId, nodesById]);

  const primaryLabel = isBoardMode ? '思考画板正文' : '日记正文';

  return (
    <div
      ref={stackRef}
      className="tg-cell-stack"
      data-sync-mode={syncMode}
      data-cell-count={cells.length}
      onMouseLeave={() => onCellHover(null)}
    >
      {cellRenderedRows.map(({ cell, index, segments, summary, hasGhostSeed }) => {
        const isActive = activeCellId === cell.id;
        const isRunning = runningCellId === cell.id;
        const isDirty = dirtyCellIds.has(cell.id);
        const isSynced = syncedCellIds.has(cell.id) || summary.count > 0;
        const isLinked = linkedCellId === cell.id;
        const execLabel = isRunning
          ? '[*]'
          : isDirty
            ? `[${index + 1}•]`
            : isSynced
              ? `[${index + 1}]`
              : '[ ]';
        const execStatus = isRunning
          ? 'running'
          : isDirty
            ? 'dirty'
            : isSynced
              ? 'synced'
              : 'idle';
        const isPrimary = index === 0;
        const placeholder = isPrimary
          ? isBoardMode
            ? '写下你想拆解的议题，Shift+Enter 推进下一格…'
            : '写下今天的想法或议题，Shift+Enter 推进下一格…'
          : '继续下一段思考（Shift+Enter 运行并新增格）…';

        return (
          <div
            key={cell.id}
            ref={(el) => {
              if (el) cellElMapRef.current.set(cell.id, el);
              else cellElMapRef.current.delete(cell.id);
            }}
            className={[
              'tg-cell-row',
              isActive ? 'is-active' : '',
              isLinked ? 'is-linked' : '',
              isRunning ? 'is-running' : '',
              isDirty ? 'is-dirty' : '',
              hasGhostSeed ? 'has-ghost' : '',
            ]
              .filter(Boolean)
              .join(' ')}
            data-cell-id={cell.id}
            data-cell-index={index}
            data-cell-status={execStatus}
            onMouseEnter={() => onCellHover(cell.id)}
          >
            <button
              type="button"
              className="tg-cell-gutter"
              title={
                summary.count > 0
                  ? `该格关联 ${summary.count} 张卡片（${summary.tooltip}）· 点击定位`
                  : isDirty
                    ? '该格有未同步改动 · 点击运行'
                    : isRunning
                      ? '正在推演当前思考格…'
                      : `思考格 #${index + 1}`
              }
              onClick={() => {
                if (isDirty || (!isSynced && cell.text.trim().length > 0 && syncMode === 'manual')) {
                  onRunCell(cell.id, 'stay');
                  return;
                }
                const el = textareaMapRef.current.get(cell.id);
                el?.focus();
              }}
            >
              <span className="tg-cell-exec" aria-hidden="true">
                {execLabel}
              </span>
              {summary.count > 0 ? (
                <span className="tg-cell-badge" aria-label={`关联 ${summary.count} 张卡片`}>
                  {summary.count}
                </span>
              ) : null}
            </button>

            <div className="tg-cell-content">
              <div className="tg-cell-mini-head">
                <div className="tg-cell-mini-tags">
                  {hasGhostSeed ? (
                    <span className="tg-cell-tag tg-cell-tag--ghost">💭 待答盲点</span>
                  ) : null}
                  {summary.count > 0 ? (
                    <span className="tg-cell-tag tg-cell-tag--cards" title={summary.tooltip}>
                      {summary.icons} {summary.count} 卡
                    </span>
                  ) : null}
                  {isDirty && !isRunning ? (
                    <span className="tg-cell-tag tg-cell-tag--dirty">待同步</span>
                  ) : null}
                </div>
                {!readOnly ? (
                  <div className="tg-cell-actions">
                    <button
                      type="button"
                      className={`tg-cell-act-btn${syncMode === 'manual' && isDirty ? ' is-primary' : ''}`}
                      title="运行此思考格（Cmd/Ctrl+Enter）"
                      aria-label={`运行思考格 ${index + 1}`}
                      disabled={!cell.text.trim()}
                      onPointerDown={(e) => e.preventDefault()}
                      onClick={() => onRunCell(cell.id, 'stay')}
                    >
                      ▶
                    </button>
                    <button
                      type="button"
                      className="tg-cell-act-btn"
                      title="清空此格文字并同步移除归属卡片"
                      aria-label={`清空思考格 ${index + 1}`}
                      disabled={!cell.text}
                      onPointerDown={(e) => e.preventDefault()}
                      onClick={() => onClearCell(cell.id)}
                    >
                      ⌫
                    </button>
                    <button
                      type="button"
                      className="tg-cell-act-btn"
                      title="在此格下方新建空白思考格（Alt+Enter）"
                      aria-label={`在思考格 ${index + 1} 下方新增`}
                      onPointerDown={(e) => e.preventDefault()}
                      onClick={() => onInsertCellBelow(cell.id)}
                    >
                      +
                    </button>
                    {cells.length > 1 ? (
                      <button
                        type="button"
                        className="tg-cell-act-btn tg-cell-act-btn--danger"
                        title="删除此思考格并移除归属卡片"
                        aria-label={`删除思考格 ${index + 1}`}
                        onPointerDown={(e) => e.preventDefault()}
                        onClick={() => onDeleteCell(cell.id)}
                      >
                        ×
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>

              <div className="tg-cell-input-wrap">
                <div
                  ref={(el) => {
                    if (el) backdropMapRef.current.set(cell.id, el);
                    else backdropMapRef.current.delete(cell.id);
                  }}
                  className="tg-cell-backdrop"
                  aria-hidden="true"
                >
                  {segments.map((seg) => {
                    if (seg.kind === 'ghost-empty-anchor') {
                      const cls = [
                        'editor-ghost-slot',
                        'editor-ghost-slot--empty',
                        seg.ghostActive ? 'editor-ghost-slot--active' : '',
                        seg.ghostFresh ? 'editor-ghost-slot--fresh' : '',
                      ]
                        .filter(Boolean)
                        .join(' ');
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
                    ]
                      .filter(Boolean)
                      .join(' ');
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
                <textarea
                  id={isPrimary ? 'diary-body' : `diary-cell-${cell.id}`}
                  ref={(el) => registerTextarea(cell.id, index, el)}
                  className="tg-cell-textarea"
                  aria-label={isPrimary ? primaryLabel : `思考格 ${index + 1}`}
                  value={cell.text}
                  readOnly={readOnly}
                  data-scrub-preview={readOnly ? 'true' : undefined}
                  placeholder={placeholder}
                  rows={isPrimary ? 3 : 2}
                  spellCheck={false}
                  onChange={(e) => {
                    if (readOnly) return;
                    onCellChange(
                      cell.id,
                      e.currentTarget.value,
                      e.currentTarget.selectionStart ?? e.currentTarget.value.length,
                    );
                  }}
                  onFocus={(e) => {
                    onCellFocus(cell.id, e.currentTarget.selectionStart ?? 0);
                  }}
                  onBlur={onCellBlur}
                  onSelect={(e) => {
                    onCellSelect(cell.id, e.currentTarget.selectionStart ?? 0);
                  }}
                  onKeyUp={(e) => {
                    onCellSelect(cell.id, e.currentTarget.selectionStart ?? 0);
                  }}
                  onClick={(e) => {
                    onCellSelect(cell.id, e.currentTarget.selectionStart ?? 0);
                  }}
                  onCompositionStart={onCompositionStart}
                  onCompositionEnd={onCompositionEnd}
                  onKeyDown={(e) => handleKeyDown(e, cell, index)}
                />
              </div>
            </div>
          </div>
        );
      })}

      {!readOnly ? (
        <button
          type="button"
          className="tg-cell-add-row"
          onClick={onAppendCell}
          title="在底部添加新的思考格（或在末格按 Shift+Enter）"
        >
          <span>+ 添加思考格</span>
          <kbd>Shift+Enter</kbd>
        </button>
      ) : null}
    </div>
  );
}

export { mapGlobalCpSpanToCellUtf16 };
