import type {
  BranchDiffStatus,
  BranchNodeDiffInfo,
  ThinkingNode,
} from './types';
import type { CheckpointGraphDiffSummaryCounts } from './checkpointBranches';

export type BranchDiffFilter = 'all' | Exclude<BranchDiffStatus, 'unchanged'>;

export interface BranchDiffHudProps {
  baseLabel: string;
  targetLabel: string;
  loading: boolean;
  counts: CheckpointGraphDiffSummaryCounts;
  filter: BranchDiffFilter;
  filteredCount: number;
  activeDiffIndex: number;
  selectedNode: ThinkingNode | null;
  selectedDiffInfo: BranchNodeDiffInfo | null;
  canCherryPickSelected: boolean;
  statusNotice?: string | null;
  onFilterChange: (next: BranchDiffFilter) => void;
  onStepDiff: (delta: -1 | 1) => void;
  onSwapPair: () => void;
  onCherryPickSelected?: () => void;
  onRestoreTarget?: () => void;
  onClose: () => void;
}

export function BranchDiffHud({
  baseLabel,
  targetLabel,
  loading,
  counts,
  filter,
  filteredCount,
  activeDiffIndex,
  selectedNode,
  selectedDiffInfo,
  canCherryPickSelected,
  statusNotice,
  onFilterChange,
  onStepDiff,
  onSwapPair,
  onCherryPickSelected,
  onRestoreTarget,
  onClose,
}: BranchDiffHudProps) {
  const pills: Array<{
    key: BranchDiffFilter;
    label: string;
    count: number;
    tone: string;
  }> = [
    { key: 'all', label: '全部差异', count: counts.totalDiffs, tone: 'all' },
    { key: 'added', label: '+目标新增', count: counts.added, tone: 'added' },
    { key: 'removed', label: '−基线独有', count: counts.removed, tone: 'removed' },
    { key: 'modified', label: '~内容变更', count: counts.modified, tone: 'modified' },
    { key: 'reparented', label: '⇄父级重挂', count: counts.reparented, tone: 'reparented' },
  ];

  return (
    <div
      className="tg-branch-diff-hud"
      role="region"
      aria-label="思考检查点多分支结构对比栏"
      data-testid="tg-branch-diff-hud"
    >
      <div className="tg-branch-diff-pair">
        <span className="tg-branch-diff-badge">⇄ 只读对比</span>
        <span className="tg-branch-diff-endpoint tg-branch-diff-endpoint--base" title={baseLabel}>
          基线 A：{baseLabel}
        </span>
        <button
          type="button"
          className="tg-branch-diff-swap-btn"
          title="互换基线 A 与目标分支 B 的对比视角"
          aria-label="互换对比基线与目标"
          onClick={onSwapPair}
        >
          ⇄
        </button>
        <span className="tg-branch-diff-endpoint tg-branch-diff-endpoint--target" title={targetLabel}>
          目标 B：{targetLabel}
        </span>
      </div>

      {loading ? (
        <span className="tg-branch-diff-loading">正在按需加载完整历史检查点图谱…</span>
      ) : (
        <div className="tg-branch-diff-filters" role="tablist" aria-label="差异卡片筛选">
          {pills.map((pill) => {
            if (pill.key !== 'all' && pill.count === 0) return null;
            const active = filter === pill.key;
            return (
              <button
                key={pill.key}
                type="button"
                role="tab"
                aria-selected={active}
                className={`tg-branch-diff-pill tg-branch-diff-pill--${pill.tone}${active ? ' is-active' : ''}`}
                onClick={() => onFilterChange(pill.key)}
              >
                <span>{pill.label}</span>
                <strong>{pill.count}</strong>
              </button>
            );
          })}
        </div>
      )}

      <div className="tg-branch-diff-actions">
        {!loading && filteredCount > 0 ? (
          <div className="tg-branch-diff-stepper" aria-label="差异卡片巡检">
            <button
              type="button"
              className="tg-branch-diff-step-btn"
              title="聚焦上一处差异卡片（快捷键 [）"
              aria-label="上一处差异卡片"
              onClick={() => onStepDiff(-1)}
            >
              ◀
            </button>
            <span className="tg-branch-diff-step-count">
              {Math.min(filteredCount, activeDiffIndex + 1)} / {filteredCount}
            </span>
            <button
              type="button"
              className="tg-branch-diff-step-btn"
              title="聚焦下一处差异卡片（快捷键 ]）"
              aria-label="下一处差异卡片"
              onClick={() => onStepDiff(1)}
            >
              ▶
            </button>
          </div>
        ) : !loading ? (
          <span className="tg-branch-diff-identical">两分支结构一致</span>
        ) : null}

        {statusNotice ? (
          <span className="tg-branch-diff-adopted-notice" role="status" aria-live="polite">
            {statusNotice}
          </span>
        ) : null}

        {canCherryPickSelected &&
        selectedNode &&
        selectedDiffInfo?.status === 'added' &&
        onCherryPickSelected ? (
          <button
            type="button"
            className="tg-branch-diff-cherry-btn"
            title={`不回退当前主线，仅将「${selectedNode.label.slice(0, 22)}」并入当前活跃图谱`}
            onClick={onCherryPickSelected}
          >
            + 并入主线
          </button>
        ) : null}

        {onRestoreTarget ? (
          <button
            type="button"
            className="tg-branch-diff-restore-btn"
            title="将当前主线归档保留，并正式切回目标分支继续推演"
            onClick={onRestoreTarget}
          >
            切回目标分支
          </button>
        ) : null}

        <button
          type="button"
          className="tg-branch-diff-close-btn"
          title="退出只读对比视图，恢复当前活跃画布（Esc）"
          onClick={onClose}
        >
          退出对比
        </button>
      </div>
    </div>
  );
}
