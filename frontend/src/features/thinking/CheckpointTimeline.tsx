import { AnimatePresence, motion } from 'motion/react';
import { useEffect, useMemo, useState } from 'react';
import { detectRollbackOptionContrast } from './routingSampling';
import { CARD_META, EFFORT_LABELS, type CheckpointRecord } from './types';

export interface CheckpointTimelineProps {
  checkpoints: CheckpointRecord[];
  activeCkptId: string | null;
  previewCkptId: string | null;
  currentBody?: string;
  onPreviewChange: (ckptId: string | null) => void;
  onRollback: (targetCkptId: string, archiveNote?: string) => Promise<unknown>;
  rollingBack?: boolean;
  reducedMotion?: boolean;
}

interface ArchivedBranchGroup {
  branchKey: string;
  branchName: string;
  parentCkptId: string | null;
  items: CheckpointRecord[];
  latestNote: string | null;
}

function formatShortTime(iso: string): string {
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  } catch {
    return '';
  }
}

export function CheckpointTimeline({
  checkpoints,
  activeCkptId,
  previewCkptId,
  currentBody,
  onPreviewChange,
  onRollback,
  rollingBack = false,
  reducedMotion = false,
}: CheckpointTimelineProps) {
  const [selectedRollbackId, setSelectedRollbackId] = useState<string | null>(null);
  const [archiveNote, setArchiveNote] = useState('');
  const [expandedArchiveKey, setExpandedArchiveKey] = useState<string | null>(null);

  const byId = useMemo(
    () => new Map(checkpoints.map((c) => [c.ckpt_id, c])),
    [checkpoints],
  );

  // 若选中待回退节点已不在当前列表中（如切换日记），清理选择态
  useEffect(() => {
    if (selectedRollbackId && !byId.has(selectedRollbackId)) {
      setSelectedRollbackId(null);
      onPreviewChange(null);
    }
  }, [selectedRollbackId, byId, onPreviewChange]);

  // 按 Escape 快捷退出回退确认态
  useEffect(() => {
    if (!selectedRollbackId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setSelectedRollbackId(null);
        onPreviewChange(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [selectedRollbackId, onPreviewChange]);

  // 沿 activeCkptId 向上追溯主活动链（根 → 当前活跃节点）
  const activeChain = useMemo<CheckpointRecord[]>(() => {
    if (!checkpoints.length) return [];
    const activeRows = checkpoints.filter((c) => c.status === 'active');
    const head =
      (activeCkptId ? byId.get(activeCkptId) : undefined) ??
      activeRows[activeRows.length - 1];
    if (!head) return [];
    const chain: CheckpointRecord[] = [];
    const seen = new Set<string>();
    let cursor: CheckpointRecord | undefined = head;
    while (cursor && !seen.has(cursor.ckpt_id)) {
      seen.add(cursor.ckpt_id);
      chain.push(cursor);
      cursor = cursor.parent_ckpt_id ? byId.get(cursor.parent_ckpt_id) : undefined;
    }
    chain.reverse();
    return chain;
  }, [checkpoints, activeCkptId, byId]);

  // 将所有已归档分支按分支名聚合成可展开只读查看的胶囊
  const archivedGroups = useMemo<ArchivedBranchGroup[]>(() => {
    const archived = checkpoints.filter((c) => c.status === 'archived');
    if (!archived.length) return [];
    const grouped = new Map<string, CheckpointRecord[]>();
    for (const item of archived) {
      const key = `${item.branch_name}:${item.parent_ckpt_id ?? 'root'}`;
      const branchKey = item.branch_name || key;
      const list = grouped.get(branchKey);
      if (list) list.push(item);
      else grouped.set(branchKey, [item]);
    }
    return Array.from(grouped.entries()).map(([branchName, items]) => {
      const latestNote =
        [...items].reverse().find((i) => i.archive_note)?.archive_note ?? null;
      return {
        branchKey: `archived-${branchName}-${items[0]?.ckpt_id ?? '0'}`,
        branchName,
        parentCkptId: items[0]?.parent_ckpt_id ?? null,
        items,
        latestNote,
      };
    });
  }, [checkpoints]);

  const headCkpt = activeChain[activeChain.length - 1] ?? null;
  const headDiverged = Boolean(
    headCkpt &&
      currentBody !== undefined &&
      currentBody !== headCkpt.diary_body_snapshot,
  );
  const inspectingId = selectedRollbackId ?? previewCkptId;
  const inspectingCkpt = inspectingId ? byId.get(inspectingId) ?? null : null;
  const inspectingIndex = inspectingCkpt
    ? activeChain.findIndex((c) => c.ckpt_id === inspectingCkpt.ckpt_id)
    : -1;
  const stepsToArchive =
    inspectingIndex >= 0 ? activeChain.length - 1 - inspectingIndex : 0;
  const canRestoreHead = Boolean(
    inspectingCkpt &&
      headCkpt &&
      inspectingCkpt.ckpt_id === headCkpt.ckpt_id &&
      headDiverged,
  );
  const canRestoreInspecting = stepsToArchive > 0 || canRestoreHead;

  // 精确计算悬停/回退预览将收拢的卡片数量
  const cardsToFold = useMemo(() => {
    if (!inspectingCkpt || !headCkpt || stepsToArchive <= 0) return 0;
    const kept = new Set(inspectingCkpt.graph.nodes.map((n) => n.id));
    return headCkpt.graph.nodes.filter((n) => !kept.has(n.id)).length;
  }, [inspectingCkpt, headCkpt, stepsToArchive]);

  // 检测被归档分支与目标回退点是否存在同议题下的不同个人备选方案（用于提示方案对比采样）
  const rollbackOptionContrast = useMemo(
    () => (stepsToArchive > 0 ? detectRollbackOptionContrast(inspectingCkpt, headCkpt) : null),
    [stepsToArchive, inspectingCkpt, headCkpt],
  );

  if (!checkpoints.length) return null;

  const headBranchName = headCkpt?.branch_name ?? 'main';
  const hasExistingArchivedOnHeadBranch = archivedGroups.some(
    (g) => g.branchName === headBranchName,
  );

  const handleConfirmRollback = async () => {
    if (!inspectingCkpt || !canRestoreInspecting || rollingBack) return;
    const note = stepsToArchive > 0 ? (archiveNote.trim() || undefined) : undefined;
    await onRollback(inspectingCkpt.ckpt_id, note);
    setSelectedRollbackId(null);
    setArchiveNote('');
    onPreviewChange(null);
  };

  const handleRestoreArchived = async (ckptId: string) => {
    if (rollingBack) return;
    await onRollback(ckptId);
    setExpandedArchiveKey(null);
    setSelectedRollbackId(null);
    onPreviewChange(null);
  };

  return (
    <div
      className="tg-timeline"
      aria-label="思考检查点时间轴"
      onMouseLeave={() => {
        if (!selectedRollbackId) onPreviewChange(null);
      }}
    >
      <div className="tg-timeline-row">
        <span className="tg-timeline-label">检查点</span>

        <div className="tg-timeline-track" role="list">
          <AnimatePresence initial={false}>
            {activeChain.map((ckpt, idx) => {
              const isHead = idx === activeChain.length - 1;
              const isSelected = selectedRollbackId === ckpt.ckpt_id;
              const isPreviewed = previewCkptId === ckpt.ckpt_id;
              const isBehindPreview =
                inspectingIndex >= 0 && idx > inspectingIndex;
              const effortLabel = ckpt.metrics.effort
                ? EFFORT_LABELS[ckpt.metrics.effort]
                : '';

              return (
                <motion.div
                  key={ckpt.ckpt_id}
                  layout={reducedMotion ? false : 'position'}
                  className="tg-ckpt-slot"
                  role="listitem"
                  initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.72 }}
                  animate={{
                    opacity: isBehindPreview ? 0.32 : 1,
                    scale: 1,
                  }}
                  exit={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.62, x: -6 }}
                  transition={
                    reducedMotion
                      ? { duration: 0.12 }
                      : { type: 'spring', stiffness: 360, damping: 28 }
                  }
                >
                  {idx > 0 ? (
                    <span
                      className={`tg-ckpt-connector${isBehindPreview ? ' is-dimmed' : ''}`}
                      aria-hidden="true"
                    />
                  ) : null}
                  <button
                    type="button"
                    className={`tg-ckpt-dot${isHead ? ' is-head' : ''}${isSelected || isPreviewed ? ' is-preview' : ''}`}
                    aria-label={`检查点 #${idx + 1}（${ckpt.branch_name}，${ckpt.graph.nodes.length} 张卡片）`}
                    aria-pressed={isSelected}
                    title={`#${idx + 1} · ${ckpt.branch_name} · ${formatShortTime(ckpt.created_at)}${effortLabel ? ` · ${effortLabel}` : ''}`}
                    onMouseEnter={() => {
                      if (!selectedRollbackId) {
                        onPreviewChange(isHead && !headDiverged ? null : ckpt.ckpt_id);
                      }
                    }}
                    onFocus={() => {
                      if (!selectedRollbackId) {
                        onPreviewChange(isHead && !headDiverged ? null : ckpt.ckpt_id);
                      }
                    }}
                    onClick={() => {
                      if (isHead && !headDiverged) {
                        setSelectedRollbackId(null);
                        onPreviewChange(null);
                        return;
                      }
                      const next = isSelected ? null : ckpt.ckpt_id;
                      setSelectedRollbackId(next);
                      onPreviewChange(next);
                    }}
                  >
                    {isHead ? (
                      <motion.span
                        layoutId="tg-ckpt-active-ring"
                        className="tg-ckpt-ring"
                        transition={
                          reducedMotion
                            ? { duration: 0.12 }
                            : { type: 'spring', stiffness: 420, damping: 32 }
                        }
                      />
                    ) : null}
                    <span className="tg-ckpt-num">{idx + 1}</span>
                  </button>
                </motion.div>
              );
            })}
          </AnimatePresence>
        </div>

        {/* 预备折叠共享锚点：回退瞬间平滑变形为下方对应的已归档分支胶囊 */}
        {inspectingCkpt && stepsToArchive > 0 && !hasExistingArchivedOnHeadBranch ? (
          <motion.span
            layoutId={reducedMotion ? undefined : `archived-capsule-${headBranchName}`}
            className="tg-archive-preview-pill"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.88 }}
            animate={{ opacity: 0.9, scale: 1 }}
            transition={
              reducedMotion
                ? { duration: 0.12 }
                : { type: 'spring', stiffness: 340, damping: 30 }
            }
          >
            将折叠 {stepsToArchive} 步
          </motion.span>
        ) : null}

        {/* 已归档分支胶囊（点击可只读展开查看历史分支） */}
        <AnimatePresence mode="popLayout">
          {archivedGroups.map((group) => {
            const expanded = expandedArchiveKey === group.branchKey;
            return (
              <motion.button
                key={group.branchKey}
                type="button"
                layoutId={reducedMotion ? undefined : `archived-capsule-${group.branchName}`}
                className={`tg-archived-capsule${expanded ? ' is-open' : ''}`}
                initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.82, y: -4 }}
                animate={{ opacity: 1, scale: 1, y: 0 }}
                exit={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.8 }}
                transition={
                  reducedMotion
                    ? { duration: 0.12 }
                    : { type: 'spring', stiffness: 340, damping: 30 }
                }
                aria-expanded={expanded}
                title={group.latestNote ? `归档原因：${group.latestNote}` : '点击只读查看已归档分支'}
                onClick={() =>
                  setExpandedArchiveKey(expanded ? null : group.branchKey)
                }
              >
                <span aria-hidden="true">📦</span>
                <span>已归档分支 · {group.items.length}步</span>
              </motion.button>
            );
          })}
        </AnimatePresence>
      </div>

      {/* 悬停或选中历史圆点时：展示半透明回退预览条与一键回退分叉/恢复操作 */}
      <AnimatePresence>
        {inspectingCkpt && canRestoreInspecting ? (
          <motion.div
            key="rollback-bar"
            className="tg-rollback-bar"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.14, ease: 'easeOut' }}
          >
            <div className="tg-rollback-summary">
              {canRestoreHead ? (
                <>
                  <strong>
                    找回检查点 #{inspectingIndex + 1}（恢复 {inspectingCkpt.graph.nodes.length} 张卡片与对应正文）
                  </strong>
                  <span>当前正文已删改，可一键回退恢复该检查点状态</span>
                </>
              ) : (
                <>
                  <strong>
                    预览 #{inspectingIndex + 1}（保留 {inspectingCkpt.graph.nodes.length} 张卡片
                    {cardsToFold > 0 ? ` · 收拢 ${cardsToFold} 张` : ''}）
                  </strong>
                  <span>
                    将把后续 {stepsToArchive} 步折叠归档，回退后命中父节点前缀缓存继续分叉
                    {rollbackOptionContrast
                      ? ` · 填写放弃原因后，将自动暂存「${rollbackOptionContrast.issueLabel.slice(0, 14)}」的方案对比样本`
                      : ''}
                  </span>
                </>
              )}
            </div>
            {selectedRollbackId ? (
              <div className="tg-rollback-controls">
                {!canRestoreHead ? (
                  <input
                    type="text"
                    className="tg-rollback-note"
                    placeholder="可选：记录放弃这条思路的原因…"
                    maxLength={120}
                    value={archiveNote}
                    onChange={(e) => setArchiveNote(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        void handleConfirmRollback();
                      }
                    }}
                  />
                ) : null}
                <button
                  type="button"
                  className="tg-rollback-confirm"
                  disabled={rollingBack}
                  onClick={() => void handleConfirmRollback()}
                >
                  {rollingBack
                    ? '回退中…'
                    : canRestoreHead
                      ? '恢复此检查点'
                      : '回退并分叉'}
                </button>
                <button
                  type="button"
                  className="tg-rollback-cancel"
                  onClick={() => {
                    setSelectedRollbackId(null);
                    onPreviewChange(null);
                  }}
                >
                  取消
                </button>
              </div>
            ) : (
              <span className="tg-rollback-tip">
                {canRestoreHead ? '点击圆点一键恢复该检查点' : '点击圆点确认回退并分叉'}
              </span>
            )}
          </motion.div>
        ) : null}
      </AnimatePresence>

      {/* 已归档分支只读抽屉 */}
      <AnimatePresence>
        {expandedArchiveKey ? (
          (() => {
            const group = archivedGroups.find((g) => g.branchKey === expandedArchiveKey);
            if (!group) return null;
            return (
              <motion.div
                key={group.branchKey}
                className="tg-archived-drawer"
                initial={reducedMotion ? { opacity: 0 } : { opacity: 0, height: 0 }}
                animate={{ opacity: 1, height: 'auto' }}
                exit={reducedMotion ? { opacity: 0 } : { opacity: 0, height: 0 }}
                transition={
                  reducedMotion
                    ? { duration: 0.12 }
                    : { type: 'spring', stiffness: 340, damping: 30 }
                }
                role="region"
                aria-label="已归档分支只读视图"
              >
                <div className="tg-archived-drawer-head">
                  <strong>
                    已归档分支（{group.branchName} · 只读）
                  </strong>
                  <button
                    type="button"
                    className="tg-icon-btn"
                    onClick={() => setExpandedArchiveKey(null)}
                  >
                    收起
                  </button>
                </div>
                {group.latestNote ? (
                  <p className="tg-archived-note">放弃备注：{group.latestNote}</p>
                ) : null}
                <ul className="tg-archived-list">
                  {group.items.map((item, idx) => (
                    <li key={item.ckpt_id}>
                      <div className="tg-archived-item-meta">
                        <span>归档步 #{idx + 1}</span>
                        <span>{formatShortTime(item.created_at)}</span>
                        <span>{item.graph.nodes.length} 张卡</span>
                        <button
                          type="button"
                          className="tg-archived-restore-btn"
                          disabled={rollingBack}
                          onClick={() => void handleRestoreArchived(item.ckpt_id)}
                        >
                          切回此步
                        </button>
                      </div>
                      <p className="tg-archived-snippet">
                        {item.diary_body_snapshot.slice(-140) || '（空快照）'}
                      </p>
                      <div className="tg-archived-tags">
                        {item.graph.nodes.slice(0, 4).map((node) => (
                          <span key={node.id}>
                            {CARD_META[node.kind].icon} {node.label.slice(0, 22)}
                          </span>
                        ))}
                      </div>
                    </li>
                  ))}
                </ul>
              </motion.div>
            );
          })()
        ) : null}
      </AnimatePresence>
    </div>
  );
}
