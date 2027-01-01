import { memo, useEffect, useRef, type KeyboardEvent } from 'react';
import { isImeKeyEvent, readImeTimestamp } from '../../ui/ime';
import {
  CANVAS_FILTER_PRESETS,
  type CanvasFilterPreset,
} from './graphNavigation';

export interface CanvasCognitiveNavigatorProps {
  open: boolean;
  query: string;
  preset: CanvasFilterPreset;
  matchCount: number;
  activeMatchIndex: number;
  hasFilter: boolean;
  lineageActive: boolean;
  hasSelectedNode: boolean;
  hasCollapsibleBranches: boolean;
  hasAnyCollapsed: boolean;
  onQueryChange: (next: string) => void;
  onPresetChange: (next: CanvasFilterPreset) => void;
  onStepMatch: (delta: -1 | 1) => void;
  onToggleLineage: () => void;
  onCollapseToDepth: (maxDepth: number) => void;
  onSoloSelectedBranch: () => void;
  onExpandAll: () => void;
  onClose: () => void;
}

export const CanvasCognitiveNavigator = memo(function CanvasCognitiveNavigator({
  open,
  query,
  preset,
  matchCount,
  activeMatchIndex,
  hasFilter,
  lineageActive,
  hasSelectedNode,
  hasCollapsibleBranches,
  hasAnyCollapsed,
  onQueryChange,
  onPresetChange,
  onStepMatch,
  onToggleLineage,
  onCollapseToDepth,
  onSoloSelectedBranch,
  onExpandAll,
  onClose,
}: CanvasCognitiveNavigatorProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const composingRef = useRef(false);
  const lastCompEndRef = useRef(0);

  useEffect(() => {
    if (!open) return;
    const raf = requestAnimationFrame(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    });
    return () => cancelAnimationFrame(raf);
  }, [open]);

  if (!open) return null;

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (
      isImeKeyEvent(event, {
        composing: composingRef.current,
        lastCompositionEndAt: lastCompEndRef.current,
      })
    ) {
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      onStepMatch(event.shiftKey ? -1 : 1);
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      onStepMatch(1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      onStepMatch(-1);
    }
  };

  return (
    <div
      className="tg-cognitive-nav"
      role="region"
      aria-label="思考图谱检索与认知聚焦台"
      data-testid="tg-cognitive-nav"
    >
      <div className="tg-cognitive-nav-search-row">
        <div className="tg-cognitive-search-box">
          <span className="tg-cognitive-search-icon" aria-hidden="true">
            ⌕
          </span>
          <input
            ref={inputRef}
            type="search"
            className="tg-cognitive-search-input"
            data-testid="tg-canvas-search-input"
            placeholder="检索卡片标题、标签、公式、备注或原文…"
            aria-label="画布卡片检索"
            value={query}
            onCompositionStart={() => {
              composingRef.current = true;
            }}
            onCompositionEnd={() => {
              composingRef.current = false;
              lastCompEndRef.current = readImeTimestamp();
            }}
            onChange={(e) => onQueryChange(e.target.value)}
            onKeyDown={handleKeyDown}
          />
          {hasFilter ? (
            <span className="tg-cognitive-match-counter" data-testid="tg-canvas-match-counter">
              {matchCount > 0 ? `${activeMatchIndex + 1} / ${matchCount}` : '0 命中'}
            </span>
          ) : null}
          {matchCount > 1 ? (
            <div className="tg-cognitive-step-btns">
              <button
                type="button"
                className="tg-cognitive-mini-btn"
                title="上一处匹配（Shift+Enter）"
                aria-label="上一处匹配"
                onClick={() => onStepMatch(-1)}
              >
                ↑
              </button>
              <button
                type="button"
                className="tg-cognitive-mini-btn"
                title="下一处匹配（Enter）"
                aria-label="下一处匹配"
                onClick={() => onStepMatch(1)}
              >
                ↓
              </button>
            </div>
          ) : null}
          {hasFilter ? (
            <button
              type="button"
              className="tg-cognitive-mini-btn"
              title="清空检索与筛选条件"
              onClick={() => {
                onQueryChange('');
                onPresetChange('all');
              }}
            >
              清空
            </button>
          ) : null}
        </div>

        <div className="tg-cognitive-actions-group">
          <button
            type="button"
            className={`tg-cognitive-chip tg-cognitive-chip--spotlight${lineageActive ? ' is-active' : ''}`}
            data-testid="tg-lineage-spotlight-btn"
            disabled={!hasSelectedNode && !lineageActive}
            title={
              hasSelectedNode || lineageActive
                ? '上下游因果聚光灯：仅高亮选中卡片的根祖先链、下游子树与跨分支引用证据'
                : '先点选一张卡片，即可一键聚光其完整上下游因果链'
            }
            onClick={onToggleLineage}
          >
            因果聚光
          </button>

          {hasCollapsibleBranches ? (
            <div className="tg-cognitive-fold-group" role="group" aria-label="批量层级收放">
              <button
                type="button"
                className="tg-cognitive-mini-btn"
                data-testid="tg-fold-depth-1"
                title="收拢深层细节，仅保留根议题与第一级主干（2 层骨架）"
                onClick={() => onCollapseToDepth(1)}
              >
                收至2层
              </button>
              {hasSelectedNode ? (
                <button
                  type="button"
                  className="tg-cognitive-mini-btn"
                  data-testid="tg-solo-branch-btn"
                  title="独奏当前选中分支并收拢其余旁支"
                  onClick={onSoloSelectedBranch}
                >
                  独奏此支
                </button>
              ) : null}
              {hasAnyCollapsed ? (
                <button
                  type="button"
                  className="tg-cognitive-mini-btn"
                  data-testid="tg-expand-all-btn"
                  title="展开全部已折叠子树"
                  onClick={onExpandAll}
                >
                  全展开
                </button>
              ) : null}
            </div>
          ) : null}

          <button
            type="button"
            className="tg-cognitive-mini-btn"
            aria-label="收起检索聚焦台"
            title="收起检索聚焦台（Esc）"
            onClick={onClose}
          >
            ×
          </button>
        </div>
      </div>

      <div className="tg-cognitive-preset-row" role="tablist" aria-label="语义类型筛选">
        {CANVAS_FILTER_PRESETS.map((opt) => {
          const active = preset === opt.id;
          return (
            <button
              key={opt.id}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`tg-filter-preset-${opt.id}`}
              className={`tg-cognitive-chip${active ? ' is-active' : ''}`}
              onClick={() => onPresetChange(active && opt.id !== 'all' ? 'all' : opt.id)}
            >
              {opt.label}
            </button>
          );
        })}
      </div>
    </div>
  );
});
