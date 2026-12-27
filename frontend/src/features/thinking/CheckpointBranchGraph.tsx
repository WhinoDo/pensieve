import { AnimatePresence, motion } from 'motion/react';
import {
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from 'react';
import {
  buildBranchGraphTopology,
  formatCheckpointTime,
  type ArchivedBranchGroup,
  type BranchGraphEdge,
  type BranchGraphRow,
} from './checkpointBranches';
import {
  getCardDisplayMeta,
  getCheckpointNodeCount,
  type CheckpointRecord,
} from './types';

export interface CheckpointBranchGraphProps {
  checkpoints: CheckpointRecord[];
  activeChain: CheckpointRecord[];
  archivedGroups: ArchivedBranchGroup[];
  byId: ReadonlyMap<string, CheckpointRecord>;
  rollingBack: boolean;
  reducedMotion: boolean;
  compareTargetCkptId?: string | null;
  onPreviewChange: (ckptId: string | null) => void;
  onHoverForkChange: (forkCkptId: string | null) => void;
  onRestoreCheckpoint: (ckptId: string) => void;
  onCompareCheckpoint?: (ckptId: string) => void;
}

const ROW_HEIGHT = 34;
const LANE_GAP = 16;
const PAD_LEFT = 14;
const NODE_RADIUS = 4;

const LANE_COLOR_VARS = [
  'var(--tg-issue)',
  'var(--tg-con)',
  'var(--tg-option)',
  'var(--tg-action)',
  'var(--tg-fact)',
] as const;

function laneColor(lane: number): string {
  return LANE_COLOR_VARS[lane % LANE_COLOR_VARS.length] ?? 'var(--tg-issue)';
}

function laneX(lane: number): number {
  return PAD_LEFT + lane * LANE_GAP;
}

function rowY(rowIndex: number): number {
  return rowIndex * ROW_HEIGHT + ROW_HEIGHT / 2;
}

function cubicConnect(x1: number, y1: number, x2: number, y2: number): string {
  const mid = (y2 - y1) / 2;
  return `C ${x1} ${y1 + mid} ${x2} ${y2 - mid} ${x2} ${y2}`;
}

function buildEdgePath(edge: BranchGraphEdge): string {
  const x1 = laneX(edge.fromLane);
  const y1 = rowY(edge.fromRow);
  const xr = laneX(edge.routeLane);
  const x2 = laneX(edge.toLane);
  const y2 = rowY(edge.toRow);

  if (edge.toRow - edge.fromRow <= 1) {
    return x1 === x2
      ? `M ${x1} ${y1} L ${x2} ${y2}`
      : `M ${x1} ${y1} ${cubicConnect(x1, y1, x2, y2)}`;
  }

  let d = `M ${x1} ${y1} `;
  let cy = y1;
  if (xr !== x1) {
    d += `${cubicConnect(x1, y1, xr, y1 + ROW_HEIGHT)} `;
    cy = y1 + ROW_HEIGHT;
  }
  if (xr !== x2) {
    if (y2 - ROW_HEIGHT > cy) {
      d += `L ${xr} ${y2 - ROW_HEIGHT} `;
    }
    d += cubicConnect(xr, y2 - ROW_HEIGHT, x2, y2);
  } else {
    d += `L ${x2} ${y2}`;
  }
  return d;
}

export function CheckpointBranchGraph({
  checkpoints,
  activeChain,
  archivedGroups,
  byId,
  rollingBack,
  reducedMotion,
  compareTargetCkptId = null,
  onPreviewChange,
  onHoverForkChange,
  onRestoreCheckpoint,
  onCompareCheckpoint,
}: CheckpointBranchGraphProps) {
  const topology = useMemo(
    () => buildBranchGraphTopology(checkpoints, activeChain, archivedGroups, byId),
    [checkpoints, activeChain, archivedGroups, byId],
  );

  const [focusedIndex, setFocusedIndex] = useState(0);
  const [pinnedCkptId, setPinnedCkptId] = useState<string | null>(null);
  const [inspectDirection, setInspectDirection] = useState(1);
  const rowRefs = useRef<Array<HTMLDivElement | null>>([]);

  const clampedIndex = Math.min(focusedIndex, Math.max(0, topology.rows.length - 1));
  const activeRow: BranchGraphRow | null = topology.rows[clampedIndex] ?? null;

  const graphWidth = PAD_LEFT * 2 + Math.max(0, topology.laneCount - 1) * LANE_GAP;
  const svgHeight = topology.rows.length * ROW_HEIGHT;

  const selectInspectRow = (nextIndex: number) => {
    const row = topology.rows[nextIndex];
    if (!row) return;
    if (nextIndex !== clampedIndex) {
      setInspectDirection(nextIndex > clampedIndex ? 1 : -1);
    }
    setFocusedIndex(nextIndex);
    onHoverForkChange(row.activeForkCkptId);
    onPreviewChange(row.isHead ? null : row.ckpt.ckpt_id);
  };

  const handleRowKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>, idx: number) => {
    let next = -1;
    if (event.key === 'ArrowDown') next = idx + 1;
    else if (event.key === 'ArrowUp') next = idx - 1;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = topology.rows.length - 1;

    if (next >= 0 && next < topology.rows.length) {
      event.preventDefault();
      selectInspectRow(next);
      rowRefs.current[next]?.focus();
      return;
    }
    if (event.key === 'Enter') {
      const row = topology.rows[idx];
      if (row && !row.isHead && !rollingBack) {
        event.preventDefault();
        onRestoreCheckpoint(row.ckpt.ckpt_id);
      }
    }
  };

  if (topology.rows.length === 0) {
    return null;
  }

  return (
    <div
      className="tg-branch-graph"
      onMouseLeave={() => {
        onHoverForkChange(null);
        onPreviewChange(null);
      }}
    >
      <div className="tg-branch-graph-rail">
        <div className="tg-branch-graph-canvas" style={{ minHeight: svgHeight }}>
          <svg
            aria-hidden="true"
            className="tg-branch-graph-svg"
            width={graphWidth}
            height={svgHeight}
            fill="none"
          >
            {topology.edges.map((edge) => (
              <path
                key={edge.key}
                d={buildEdgePath(edge)}
                stroke={laneColor(edge.routeLane)}
                strokeWidth={edge.isActiveEdge ? 2.2 : 1.75}
                strokeLinecap="round"
                strokeDasharray={edge.isActiveEdge ? undefined : '4 3'}
                opacity={edge.isActiveEdge ? 0.9 : 0.78}
              />
            ))}
            {topology.rows.map((row) => {
              const color = laneColor(row.lane);
              const isSelected = row.rowIndex === clampedIndex;
              const isHollow = row.isForkPoint && !row.isHead;
              return (
                <g
                  key={row.ckpt.ckpt_id}
                  transform={`translate(${laneX(row.lane)} ${rowY(row.rowIndex)})`}
                >
                  <circle
                    r={isSelected ? 8.5 : 4}
                    fill="none"
                    stroke={color}
                    strokeWidth={2.5}
                    opacity={isSelected ? 0.3 : 0}
                  />
                  <circle
                    r={row.isHead ? NODE_RADIUS + 1 : isHollow ? NODE_RADIUS + 0.5 : NODE_RADIUS}
                    fill={isHollow ? 'var(--tg-surface)' : color}
                    stroke={color}
                    strokeWidth={isHollow ? 2.2 : 0}
                  />
                </g>
              );
            })}
          </svg>

          <div role="list" aria-label="Checkpoint 多泳道分支图" className="tg-branch-graph-list">
            {topology.rows.map((row) => {
              const isSelected = row.rowIndex === clampedIndex;
              const color = laneColor(row.lane);
              return (
                <div
                  key={row.ckpt.ckpt_id}
                  ref={(el) => {
                    rowRefs.current[row.rowIndex] = el;
                  }}
                  role="listitem"
                  tabIndex={isSelected ? 0 : -1}
                  className={`tg-branch-graph-row${isSelected ? ' is-active' : ''}${row.isHead ? ' is-head' : ''}`}
                  style={{ height: ROW_HEIGHT, paddingLeft: graphWidth + 6 }}
                  onMouseEnter={() => {
                    if (!pinnedCkptId) {
                      selectInspectRow(row.rowIndex);
                    }
                  }}
                  onFocus={() => {
                    if (!pinnedCkptId) {
                      selectInspectRow(row.rowIndex);
                    }
                  }}
                  onClick={() => {
                    selectInspectRow(row.rowIndex);
                    setPinnedCkptId((prev) =>
                      prev === row.ckpt.ckpt_id ? null : row.ckpt.ckpt_id,
                    );
                  }}
                  onKeyDown={(e) => handleRowKeyDown(e, row.rowIndex)}
                >
                  {row.branchTag ? (
                    <span
                      className={`tg-bg-chip${row.isActiveChain ? ' is-main' : ''}`}
                      style={
                        row.isActiveChain
                          ? undefined
                          : {
                              color,
                              borderColor: `color-mix(in srgb, ${color} 38%, transparent)`,
                              background: `color-mix(in srgb, ${color} 11%, transparent)`,
                            }
                      }
                    >
                      {row.branchTag}
                    </span>
                  ) : row.activeStepNumber !== null ? (
                    <span className="tg-bg-step-num">#{row.activeStepNumber}</span>
                  ) : null}

                  <span className="tg-bg-row-title">{row.headline}</span>

                  <span className="tg-bg-row-meta">
                    {formatCheckpointTime(row.ckpt.created_at)}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* 方向感知详情检视卡片：固定锚定在泳道右侧/下方，零裁切溢出 */}
      {activeRow ? (
        <div className="tg-bg-inspector" aria-live="polite">
          <AnimatePresence mode="wait" initial={false}>
            <motion.div
              key={activeRow.ckpt.ckpt_id}
              className="tg-bg-inspector-body"
              initial={
                reducedMotion
                  ? { opacity: 0 }
                  : { opacity: 0, x: inspectDirection * 14 }
              }
              animate={{ opacity: 1, x: 0 }}
              exit={
                reducedMotion
                  ? { opacity: 0 }
                  : { opacity: 0, x: inspectDirection * -14 }
              }
              transition={{ duration: reducedMotion ? 0.08 : 0.16, ease: [0.22, 1, 0.36, 1] }}
            >
              <div className="tg-bg-inspector-head">
                <span
                  className="tg-bg-inspector-dot"
                  style={{ background: laneColor(activeRow.lane) }}
                  aria-hidden="true"
                />
                <strong>{activeRow.headline}</strong>
                <span className="tg-bg-inspector-time">
                  {formatCheckpointTime(activeRow.ckpt.created_at)} · {activeRow.delta.triggerLabel}
                </span>
              </div>

              {activeRow.ckpt.archive_note ? (
                <p className="tg-archived-note">放弃原因：{activeRow.ckpt.archive_note}</p>
              ) : null}

              {activeRow.delta.addedNodes.length > 0 || activeRow.delta.removedNodeCount > 0 ? (
                <div className="tg-archived-tags">
                  {activeRow.delta.addedNodes.slice(0, 3).map((node) => {
                    const icon = getCardDisplayMeta(node).icon;
                    return (
                      <span
                        key={node.id}
                        className="tg-archived-tag tg-archived-tag--added"
                        title={`+ ${icon} ${node.label}`}
                      >
                        <strong>+</strong> {icon} {node.label}
                      </span>
                    );
                  })}
                  {activeRow.delta.removedNodeCount > 0 ? (
                    <span className="tg-archived-tag tg-archived-tag--removed">
                      −{activeRow.delta.removedNodeCount} 张旧卡
                    </span>
                  ) : null}
                </div>
              ) : null}

              <div className="tg-bg-inspector-foot">
                <span className="tg-bg-inspector-stats">
                  共 {getCheckpointNodeCount(activeRow.ckpt)} 张卡片
                  {activeRow.isHead ? ' · 当前活跃主线' : ''}
                </span>
                {!activeRow.isHead ? (
                  <div className="tg-archived-action-group">
                    {onCompareCheckpoint ? (
                      <button
                        type="button"
                        className={`tg-archived-compare-btn${compareTargetCkptId === activeRow.ckpt.ckpt_id ? ' is-active' : ''}`}
                        onClick={() => onCompareCheckpoint(activeRow.ckpt.ckpt_id)}
                      >
                        {compareTargetCkptId === activeRow.ckpt.ckpt_id ? '退出对比' : '⇄ 画布对比'}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="tg-archived-restore-btn"
                      disabled={rollingBack}
                      onClick={() => onRestoreCheckpoint(activeRow.ckpt.ckpt_id)}
                    >
                      切回此步
                    </button>
                  </div>
                ) : null}
              </div>
            </motion.div>
          </AnimatePresence>
        </div>
      ) : null}
    </div>
  );
}
