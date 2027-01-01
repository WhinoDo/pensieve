import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type RefObject,
} from 'react';
import {
  buildEditorBackdropSegments,
  getCardMeta,
  type EditorSpotlightSpan,
  type GhostInputSlot,
  type ThinkingNode,
} from '../thinking/types';
import { isImeKeyEvent, readImeTimestamp } from '../../ui/ime';
import { computeScrollEdgeState, computeScrollTopToRevealRect, type ScrollEdgeState } from './editorScroll';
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

export interface CellScrollRequest {
  cellId: string;
  localUtf16Offset?: number;
  nonce: number;
}

export interface CellHoverRevealTarget {
  nodeId: string;
  cellId: string;
  localUtf16Start: number;
}

function scrollTextareaToOffset(
  el: HTMLTextAreaElement,
  localUtf16Offset: number,
  behavior: ScrollBehavior,
): void {
  if (el.scrollHeight <= el.clientHeight + 8) return;
  const text = el.value;
  let newlines = 0;
  const limit = Math.min(text.length, Math.max(0, localUtf16Offset));
  for (let i = 0; i < limit; i += 1) {
    if (text.charCodeAt(i) === 10) newlines += 1;
  }
  el.scrollTo({
    top: Math.max(0, newlines * 24 - el.clientHeight * 0.35),
    behavior,
  });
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
  selectedNodeId?: string | null;
  isBoardMode: boolean;
  readOnly: boolean;
  composing: boolean;
  ghostSlots: readonly GhostInputSlot[];
  activeSpotlight: EditorSpotlightSpan | null;
  displayedText: string;
  focusRequest: CellFocusRequest | null;
  scrollRequest?: CellScrollRequest | null;
  hoverRevealTarget?: CellHoverRevealTarget | null;
  reducedMotion?: boolean;
  primaryTextareaRef: RefObject<HTMLTextAreaElement | null>;
  onCellChange: (cellId: string, nextText: string, caretUtf16: number) => void;
  onCellFocus: (cellId: string, caretUtf16: number) => void;
  onCellBlur: () => void;
  onCellSelect: (cellId: string, caretUtf16: number) => void;
  onCellHover: (cellId: string | null) => void;
  onLocateCellNodes?: (cellId: string) => void;
  onRunCell: (cellId: string, mode: 'stay' | 'advance' | 'insert-below') => void;
  onClearCell: (cellId: string) => void;
  onDeleteCell: (cellId: string) => void;
  onInsertCellBelow: (cellId: string) => void;
  onAppendCell: () => void;
  onCompositionStart: () => void;
  onCompositionEnd: () => void;
  onSubmitAll: () => void;
}

const EMPTY_GHOST_SLOTS: readonly GhostInputSlot[] = [];

/** 将全局聚光灯 UTF-16 范围映射到单个思考格内的局部 UTF-16 范围。 */
function mapSpotlightToCell(
  span: ThinkingCellSpan | undefined,
  spotlight: EditorSpotlightSpan | null,
): { start: number; end: number; fresh: boolean } | null {
  if (!span || !spotlight) return null;
  const overlapStart = Math.max(span.utf16Start, spotlight.start);
  const overlapEnd = Math.min(span.utf16End, spotlight.end);
  if (overlapEnd <= overlapStart) return null;
  return {
    start: overlapStart - span.utf16Start,
    end: overlapEnd - span.utf16Start,
    fresh: spotlight.fresh,
  };
}

/** 将全局盲点动态输入槽映射到单个思考格内的局部 UTF-16 范围（无命中时返回共享空数组以稳定 memo 引用）。 */
function mapGhostSlotsToCell(
  span: ThinkingCellSpan | undefined,
  slots: readonly GhostInputSlot[],
): readonly GhostInputSlot[] {
  if (!span || slots.length === 0) return EMPTY_GHOST_SLOTS;
  let mapped: GhostInputSlot[] | null = null;
  for (const slot of slots) {
    if (slot.prefixStart < span.utf16Start || slot.prefixStart > span.utf16End) continue;
    const prefixStart = Math.max(0, slot.prefixStart - span.utf16Start);
    const prefixEnd = Math.max(prefixStart, Math.min(span.text.length, slot.prefixEnd - span.utf16Start));
    const answerStart = Math.max(0, Math.min(span.text.length, slot.answerStart - span.utf16Start));
    const answerEnd = Math.max(answerStart, Math.min(span.text.length, slot.answerEnd - span.utf16Start));
    if (!mapped) mapped = [];
    mapped.push({
      ...slot,
      prefixStart,
      prefixEnd,
      answerStart,
      answerEnd,
    });
  }
  return mapped ?? EMPTY_GHOST_SLOTS;
}

function areGhostSlotListsEqual(
  a: readonly GhostInputSlot[] | undefined,
  b: readonly GhostInputSlot[],
): boolean {
  if (a === b) return true;
  if (!a || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const sa = a[i]!;
    const sb = b[i]!;
    if (
      sa.nodeId !== sb.nodeId ||
      sa.prefixStart !== sb.prefixStart ||
      sa.prefixEnd !== sb.prefixEnd ||
      sa.answerStart !== sb.answerStart ||
      sa.answerEnd !== sb.answerEnd ||
      sa.isEmpty !== sb.isEmpty ||
      sa.isCaretInside !== sb.isCaretInside ||
      sa.isFresh !== sb.isFresh
    ) {
      return false;
    }
  }
  return true;
}

/** 为左轨生成精简的卡片类型分布图标（最多显示 2 种类型避免拥挤）。 */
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
    .map(([kind]) => getCardMeta(kind).icon)
    .join('');
  const tooltip = entries
    .map(([kind, n]) => `${getCardMeta(kind).badge} ${n}`)
    .join(' · ');
  return { count, tooltip, icons };
}

interface ThinkingCellRowProps {
  cellId: string;
  cellText: string;
  index: number;
  canDeleteCell: boolean;
  isActive: boolean;
  isRunning: boolean;
  isDirty: boolean;
  isSynced: boolean;
  isLinked: boolean;
  isLocatedPulse: boolean;
  isBoardMode: boolean;
  readOnly: boolean;
  syncMode: EditorSyncMode;
  primaryLabel: string;
  cardCount: number;
  selectedCardIndex: number;
  cardIcons: string;
  cardTooltip: string;
  spotlightStart: number;
  spotlightEnd: number;
  spotlightFresh: boolean;
  cellGhostSlots: readonly GhostInputSlot[];
  registerRowEl: (cellId: string, el: HTMLDivElement | null) => void;
  registerTextarea: (cellId: string, index: number, el: HTMLTextAreaElement | null) => void;
  registerBackdrop: (cellId: string, el: HTMLDivElement | null) => void;
  onCellChange: (cellId: string, nextText: string, caretUtf16: number) => void;
  onCellFocus: (cellId: string, caretUtf16: number) => void;
  onCellBlur: () => void;
  onCellSelect: (cellId: string, caretUtf16: number) => void;
  onCellHover: (cellId: string | null) => void;
  onLocateCellNodes?: (cellId: string) => void;
  onRunCell: (cellId: string, mode: 'stay' | 'advance' | 'insert-below') => void;
  onClearCell: (cellId: string) => void;
  onDeleteCell: (cellId: string) => void;
  onInsertCellBelow: (cellId: string) => void;
  onCompositionStart: () => void;
  onCompositionEnd: () => void;
  onRowKeyDown: (
    event: ReactKeyboardEvent<HTMLTextAreaElement>,
    cellId: string,
    cellText: string,
    index: number,
  ) => void;
  onFocusTextarea: (cellId: string) => void;
}

const ThinkingCellRow = memo(function ThinkingCellRowComponent({
  cellId,
  cellText,
  index,
  canDeleteCell,
  isActive,
  isRunning,
  isDirty,
  isSynced,
  isLinked,
  isLocatedPulse,
  isBoardMode,
  readOnly,
  syncMode,
  primaryLabel,
  cardCount,
  selectedCardIndex,
  cardIcons,
  cardTooltip,
  spotlightStart,
  spotlightEnd,
  spotlightFresh,
  cellGhostSlots,
  registerRowEl,
  registerTextarea,
  registerBackdrop,
  onCellChange,
  onCellFocus,
  onCellBlur,
  onCellSelect,
  onCellHover,
  onLocateCellNodes,
  onRunCell,
  onClearCell,
  onDeleteCell,
  onInsertCellBelow,
  onCompositionStart,
  onCompositionEnd,
  onRowKeyDown,
  onFocusTextarea,
}: ThinkingCellRowProps) {
  const hasGhostSeed = cellGhostSlots.length > 0;
  const segments = useMemo(() => {
    const spot: EditorSpotlightSpan | null =
      spotlightStart >= 0 && spotlightEnd > spotlightStart
        ? { start: spotlightStart, end: spotlightEnd, fresh: spotlightFresh }
        : null;
    return buildEditorBackdropSegments(cellText, spot, cellGhostSlots);
  }, [cellText, spotlightStart, spotlightEnd, spotlightFresh, cellGhostSlots]);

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
      ? '写下要拆解的议题，Shift+Enter 下一格…'
      : '写下想法或议题，Shift+Enter 下一格…'
    : '继续下一段思考，Shift+Enter 新增格…';

  return (
    <div
      ref={(el) => registerRowEl(cellId, el)}
      className={[
        'tg-cell-row',
        isActive ? 'is-active' : '',
        isLinked ? 'is-linked' : '',
        isLocatedPulse ? 'is-located-pulse' : '',
        isRunning ? 'is-running' : '',
        isDirty ? 'is-dirty' : '',
        hasGhostSeed ? 'has-ghost' : '',
      ]
        .filter(Boolean)
        .join(' ')}
      data-cell-id={cellId}
      data-cell-index={index}
      data-cell-status={execStatus}
      onMouseEnter={() => onCellHover(cellId)}
    >
      <button
        type="button"
        className="tg-cell-gutter"
        title={
          cardCount > 0
            ? `该格关联 ${cardCount} 张卡片（${cardTooltip}）· 点击在画布循环定位`
            : isDirty
              ? '该格有未同步改动 · 点击运行'
              : isRunning
                ? '正在推演当前思考格…'
                : `思考格 #${index + 1}`
        }
        onClick={() => {
          if (isDirty || (!isSynced && cellText.trim().length > 0 && syncMode === 'manual')) {
            onRunCell(cellId, 'stay');
            return;
          }
          if (cardCount > 0 && onLocateCellNodes) {
            onLocateCellNodes(cellId);
            return;
          }
          onFocusTextarea(cellId);
        }}
      >
        <span className="tg-cell-exec" aria-hidden="true">
          {execLabel}
        </span>
        {cardCount > 0 ? (
          <span className="tg-cell-badge" aria-label={`关联 ${cardCount} 张卡片`}>
            {cardCount}
          </span>
        ) : null}
      </button>

      <div className="tg-cell-content">
        <div className="tg-cell-mini-head">
          <div className="tg-cell-mini-tags">
            {hasGhostSeed ? (
              <span className="tg-cell-tag tg-cell-tag--ghost">待答盲点</span>
            ) : null}
            {cardCount > 0 ? (
              <button
                type="button"
                className={`tg-cell-tag tg-cell-tag--cards tg-cell-tag--clickable${selectedCardIndex >= 0 ? ' is-selected' : ''}`}
                title={
                  selectedCardIndex >= 0
                    ? `${cardTooltip} · 当前已定位第 ${selectedCardIndex + 1}/${cardCount} 张，点击切换下一张`
                    : `${cardTooltip} · 点击在画布循环聚焦关联卡片`
                }
                aria-pressed={selectedCardIndex >= 0}
                aria-label={
                  selectedCardIndex >= 0
                    ? `已定位第 ${selectedCardIndex + 1}/${cardCount} 张关联卡片${cardTooltip ? `（${cardTooltip}）` : ''}，点击切换下一张`
                    : `查看本思考格关联的 ${cardCount} 张卡片${cardTooltip ? `（${cardTooltip}）` : ''}`
                }
                onClick={() => onLocateCellNodes?.(cellId)}
              >
                {cardIcons ? <span aria-hidden="true">{cardIcons} </span> : null}
                <span>{selectedCardIndex >= 0 ? `${selectedCardIndex + 1}/${cardCount} 卡` : `${cardCount} 卡`}</span>
              </button>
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
                disabled={!cellText.trim()}
                onPointerDown={(e) => e.preventDefault()}
                onClick={() => onRunCell(cellId, 'stay')}
              >
                ▶
              </button>
              <button
                type="button"
                className="tg-cell-act-btn"
                title="清空此格文字并同步移除归属卡片"
                aria-label={`清空思考格 ${index + 1}`}
                disabled={!cellText}
                onPointerDown={(e) => e.preventDefault()}
                onClick={() => onClearCell(cellId)}
              >
                ⌫
              </button>
              <button
                type="button"
                className="tg-cell-act-btn"
                title="在此格下方新建空白思考格（Alt+Enter）"
                aria-label={`在思考格 ${index + 1} 下方新增`}
                onPointerDown={(e) => e.preventDefault()}
                onClick={() => onInsertCellBelow(cellId)}
              >
                +
              </button>
              {canDeleteCell ? (
                <button
                  type="button"
                  className="tg-cell-act-btn tg-cell-act-btn--danger"
                  title="删除此思考格并移除归属卡片"
                  aria-label={`删除思考格 ${index + 1}`}
                  onPointerDown={(e) => e.preventDefault()}
                  onClick={() => onDeleteCell(cellId)}
                >
                  ×
                </button>
              ) : null}
            </div>
          ) : null}
        </div>

        <div className="tg-cell-input-wrap">
          <div
            ref={(el) => registerBackdrop(cellId, el)}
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
            id={isPrimary ? 'diary-body' : `diary-cell-${cellId}`}
            ref={(el) => registerTextarea(cellId, index, el)}
            className="tg-cell-textarea"
            aria-label={isPrimary ? `${primaryLabel}（思考格 1）` : `思考格 ${index + 1}`}
            value={cellText}
            readOnly={readOnly}
            data-scrub-preview={readOnly ? 'true' : undefined}
            placeholder={placeholder}
            rows={isPrimary ? 3 : 2}
            spellCheck={false}
            onChange={(e) => {
              if (readOnly) return;
              onCellChange(
                cellId,
                e.currentTarget.value,
                e.currentTarget.selectionStart ?? e.currentTarget.value.length,
              );
            }}
            onFocus={(e) => {
              onCellFocus(cellId, e.currentTarget.selectionStart ?? 0);
            }}
            onBlur={onCellBlur}
            onSelect={(e) => {
              onCellSelect(cellId, e.currentTarget.selectionStart ?? 0);
            }}
            onKeyUp={(e) => {
              onCellSelect(cellId, e.currentTarget.selectionStart ?? 0);
            }}
            onClick={(e) => {
              onCellSelect(cellId, e.currentTarget.selectionStart ?? 0);
            }}
            onCompositionStart={onCompositionStart}
            onCompositionUpdate={onCompositionStart}
            onCompositionEnd={onCompositionEnd}
            onKeyDown={(e) => onRowKeyDown(e, cellId, cellText, index)}
          />
        </div>
      </div>
    </div>
  );
});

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
  selectedNodeId = null,
  isBoardMode,
  readOnly,
  composing,
  ghostSlots,
  activeSpotlight,
  displayedText,
  focusRequest,
  scrollRequest,
  hoverRevealTarget = null,
  reducedMotion = false,
  primaryTextareaRef,
  onCellChange,
  onCellFocus,
  onCellBlur,
  onCellSelect,
  onCellHover,
  onLocateCellNodes,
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
  const ghostSlotsCacheRef = useRef<Map<string, readonly GhostInputSlot[]>>(new Map());
  const cellsRef = useRef<readonly ThinkingCell[]>(cells);
  cellsRef.current = cells;
  const composingRef = useRef(composing);
  composingRef.current = composing;
  const lastCompEndRef = useRef(0);
  const handleCellCompositionEnd = useCallback(() => {
    lastCompEndRef.current = readImeTimestamp();
    onCompositionEnd();
  }, [onCompositionEnd]);
  const readOnlyRef = useRef(readOnly);
  readOnlyRef.current = readOnly;

  const [locatedPulseCellId, setLocatedPulseCellId] = useState<string | null>(null);
  const [scrollEdges, setScrollEdges] = useState<ScrollEdgeState>({
    hasTopOverflow: false,
    hasBottomOverflow: false,
  });

  const syncScrollEdges = useCallback(() => {
    const stack = stackRef.current;
    if (!stack) return;
    const next = computeScrollEdgeState(stack.scrollTop, stack.clientHeight, stack.scrollHeight);
    setScrollEdges((prev) =>
      prev.hasTopOverflow === next.hasTopOverflow &&
      prev.hasBottomOverflow === next.hasBottomOverflow
        ? prev
        : next,
    );
  }, []);

  useLayoutEffect(() => {
    syncScrollEdges();
  }, [cells, displayedText, ghostSlots, syncScrollEdges]);

  useEffect(() => {
    const stack = stackRef.current;
    if (!stack || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(syncScrollEdges);
    ro.observe(stack);
    return () => ro.disconnect();
  }, [syncScrollEdges]);

  const registerRowEl = useCallback((cellId: string, el: HTMLDivElement | null) => {
    if (el) cellElMapRef.current.set(cellId, el);
    else cellElMapRef.current.delete(cellId);
  }, []);

  const registerBackdrop = useCallback((cellId: string, el: HTMLDivElement | null) => {
    if (el) backdropMapRef.current.set(cellId, el);
    else backdropMapRef.current.delete(cellId);
  }, []);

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

  const handleFocusTextarea = useCallback((cellId: string) => {
    textareaMapRef.current.get(cellId)?.focus();
  }, []);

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

  // 显式点击右侧卡片时才居中滚动至目标思考格并闪烁脉冲（跨多屏跳转期间临时解锁精确行高，确保百格长跳一次精准居中）
  useEffect(() => {
    if (!scrollRequest) return;
    const { cellId, localUtf16Offset } = scrollRequest;
    setLocatedPulseCellId(cellId);
    const stack = stackRef.current;
    if (stack) {
      stack.dataset.locating = 'true';
    }

    const raf = window.requestAnimationFrame(() => {
      const row = cellElMapRef.current.get(cellId);
      if (row && stack) {
        const stackRect = stack.getBoundingClientRect();
        const rowRect = row.getBoundingClientRect();
        const rowCenter = rowRect.top + rowRect.height / 2;
        const vpCenter = stackRect.top + stackRect.height / 2;
        if (Math.abs(rowCenter - vpCenter) > stackRect.height * 1.5) {
          // 超长距离先瞬移至目标前方半屏，再平滑滑入视觉正中，兼顾速度与呼吸感
          const targetCenterScrollTop =
            stack.scrollTop + (rowCenter - vpCenter);
          const direction = targetCenterScrollTop > stack.scrollTop ? 1 : -1;
          stack.scrollTop = Math.max(
            0,
            targetCenterScrollTop - direction * Math.min(260, stackRect.height * 0.42),
          );
        }
        row.scrollIntoView({ behavior: 'smooth', block: 'center' });
      } else if (row) {
        row.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
      const el = textareaMapRef.current.get(cellId);
      if (el && typeof localUtf16Offset === 'number') {
        scrollTextareaToOffset(el, localUtf16Offset, reducedMotion ? 'auto' : 'smooth');
      }
    });

    const unlockTimer = window.setTimeout(() => {
      if (stack) {
        delete stack.dataset.locating;
      }
    }, 950);
    const pulseTimer = window.setTimeout(() => {
      setLocatedPulseCellId((cur) => (cur === cellId ? null : cur));
    }, 1450);
    return () => {
      window.cancelAnimationFrame(raf);
      window.clearTimeout(unlockTimer);
      window.clearTimeout(pulseTimer);
      if (stack) {
        delete stack.dataset.locating;
      }
    };
  }, [scrollRequest, reducedMotion]);

  // 悬停带有效 evidence 的右侧卡片时，若目标思考格或高亮片段在视口外，平滑滚入可视区且不抢占焦点或触发脉冲
  useEffect(() => {
    if (!hoverRevealTarget || composing) return;
    const { cellId, localUtf16Start } = hoverRevealTarget;
    let raf = 0;
    const timer = window.setTimeout(() => {
      raf = window.requestAnimationFrame(() => {
        const stack = stackRef.current;
        const row = cellElMapRef.current.get(cellId);
        if (!stack || !row) return;
        const stackRect = stack.getBoundingClientRect();
        const markEl = row.querySelector<HTMLElement>('.editor-spotlight-mark');
        const targetRect = markEl ? markEl.getBoundingClientRect() : row.getBoundingClientRect();
        const nextScrollTop = computeScrollTopToRevealRect({
          containerTop: stackRect.top,
          containerHeight: stackRect.height,
          scrollTop: stack.scrollTop,
          scrollHeight: stack.scrollHeight,
          targetTop: targetRect.top,
          targetHeight: targetRect.height,
          padding: 28,
        });
        const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
        if (nextScrollTop !== null) {
          stack.scrollTo({ top: nextScrollTop, behavior });
        }
        const el = textareaMapRef.current.get(cellId);
        if (el) {
          scrollTextareaToOffset(el, localUtf16Start, behavior);
        }
      });
    }, 70);
    return () => {
      window.clearTimeout(timer);
      if (raf) window.cancelAnimationFrame(raf);
    };
  }, [hoverRevealTarget, composing, reducedMotion]);

  // 仅当存在盲点输入槽时才同步空盲点槽的渐变下划线宽度（普通打字期 0 次 DOM 查询与强制回流）
  useLayoutEffect(() => {
    if (ghostSlots.length === 0) return;
    for (const backdrop of backdropMapRef.current.values()) {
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
    }
  }, [ghostSlots, displayedText]);

  const handleRowKeyDown = useCallback(
    (
      event: ReactKeyboardEvent<HTMLTextAreaElement>,
      cellId: string,
      cellText: string,
      index: number,
    ) => {
      if (isImeKeyEvent(event, { composing: composingRef.current, lastCompositionEndAt: lastCompEndRef.current })) return;
      const curCells = cellsRef.current;
      const isMod = event.metaKey || event.ctrlKey;

      if (isMod && event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        if (readOnlyRef.current) return;
        onSubmitAll();
        return;
      }

      if (isMod && !event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        if (readOnlyRef.current) return;
        onRunCell(cellId, 'stay');
        return;
      }

      if (event.shiftKey && !isMod && !event.altKey && event.key === 'Enter') {
        event.preventDefault();
        if (readOnlyRef.current) return;
        onRunCell(cellId, 'advance');
        return;
      }

      if (event.altKey && !isMod && !event.shiftKey && event.key === 'Enter') {
        event.preventDefault();
        if (readOnlyRef.current) return;
        onRunCell(cellId, 'insert-below');
        return;
      }

      if (
        !isMod &&
        !event.altKey &&
        !event.shiftKey &&
        event.key === 'Backspace' &&
        cellText.length === 0 &&
        curCells.length > 1
      ) {
        event.preventDefault();
        if (readOnlyRef.current) return;
        onDeleteCell(cellId);
        return;
      }

      const el = event.currentTarget;
      const selStart = el.selectionStart ?? 0;
      const selEnd = el.selectionEnd ?? 0;
      if (!isMod && !event.altKey && !event.shiftKey && selStart === selEnd) {
        if (event.key === 'ArrowUp' && selStart === 0 && index > 0) {
          const prevCell = curCells[index - 1];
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
        if (event.key === 'ArrowDown' && selStart === el.value.length && index < curCells.length - 1) {
          const nextCell = curCells[index + 1];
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
    [onDeleteCell, onRunCell, onSubmitAll],
  );

  const cardSummariesByCellId = useMemo(() => {
    const map = new Map<string, { count: number; tooltip: string; icons: string }>();
    for (const [cid, ownedIds] of nodeIdsByCellId.entries()) {
      map.set(cid, summarizeCellCards(ownedIds, nodesById));
    }
    return map;
  }, [nodeIdsByCellId, nodesById]);

  const primaryLabel = isBoardMode ? '思考画板正文' : '日记正文';
  const canDeleteCell = cells.length > 1;

  return (
    <div className="tg-cell-stack-shell">
      <div
        ref={stackRef}
        className="tg-cell-stack"
        data-sync-mode={syncMode}
        data-cell-count={cells.length}
        data-overflow-top={scrollEdges.hasTopOverflow ? 'true' : 'false'}
        data-overflow-bottom={scrollEdges.hasBottomOverflow ? 'true' : 'false'}
        onScroll={syncScrollEdges}
        onMouseLeave={() => onCellHover(null)}
      >
      {cells.map((cell, index) => {
        const span = cellSpans[index];
        const rawCellSlots = mapGhostSlotsToCell(span, ghostSlots);
        let stableCellSlots: readonly GhostInputSlot[];
        if (rawCellSlots.length === 0) {
          stableCellSlots = EMPTY_GHOST_SLOTS;
          ghostSlotsCacheRef.current.delete(cell.id);
        } else {
          const prevCached = ghostSlotsCacheRef.current.get(cell.id);
          if (prevCached && areGhostSlotListsEqual(prevCached, rawCellSlots)) {
            stableCellSlots = prevCached;
          } else {
            stableCellSlots = rawCellSlots;
            ghostSlotsCacheRef.current.set(cell.id, rawCellSlots);
          }
        }

        const spot = mapSpotlightToCell(span, activeSpotlight);
        const summary = cardSummariesByCellId.get(cell.id);
        const cardCount = summary?.count ?? 0;
        const ownedIds = nodeIdsByCellId.get(cell.id);
        const selectedCardIndex =
          selectedNodeId && ownedIds ? ownedIds.indexOf(selectedNodeId) : -1;

        return (
          <ThinkingCellRow
            key={cell.id}
            cellId={cell.id}
            cellText={cell.text}
            index={index}
            canDeleteCell={canDeleteCell}
            isActive={activeCellId === cell.id}
            isRunning={runningCellId === cell.id}
            isDirty={dirtyCellIds.has(cell.id)}
            isSynced={syncedCellIds.has(cell.id) || cardCount > 0}
            isLinked={linkedCellId === cell.id}
            isLocatedPulse={locatedPulseCellId === cell.id}
            isBoardMode={isBoardMode}
            readOnly={readOnly}
            syncMode={syncMode}
            primaryLabel={primaryLabel}
            cardCount={cardCount}
            selectedCardIndex={selectedCardIndex}
            cardIcons={summary?.icons ?? ''}
            cardTooltip={summary?.tooltip ?? ''}
            spotlightStart={spot ? spot.start : -1}
            spotlightEnd={spot ? spot.end : -1}
            spotlightFresh={spot ? spot.fresh : false}
            cellGhostSlots={stableCellSlots}
            registerRowEl={registerRowEl}
            registerTextarea={registerTextarea}
            registerBackdrop={registerBackdrop}
            onCellChange={onCellChange}
            onCellFocus={onCellFocus}
            onCellBlur={onCellBlur}
            onCellSelect={onCellSelect}
            onCellHover={onCellHover}
            onLocateCellNodes={onLocateCellNodes}
            onRunCell={onRunCell}
            onClearCell={onClearCell}
            onDeleteCell={onDeleteCell}
            onInsertCellBelow={onInsertCellBelow}
            onCompositionStart={onCompositionStart}
            onCompositionEnd={handleCellCompositionEnd}
            onRowKeyDown={handleRowKeyDown}
            onFocusTextarea={handleFocusTextarea}
          />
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
      {scrollEdges.hasBottomOverflow ? (
        <div className="tg-cell-stack-scroll-hint" aria-hidden="true">
          ↓ 向下滚动
        </div>
      ) : null}
    </div>
  );
}

export { mapGlobalCpSpanToCellUtf16 };
