import { AnimatePresence, motion } from 'motion/react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { RAG_RELATION_LABELS, type RagHintItem } from './types';

export interface SidecarReferenceBadgeProps {
  hints: RagHintItem[];
  pinnedRefIds: ReadonlySet<string>;
  onDismiss: (refId: string) => void;
  onPin: (hint: RagHintItem) => Promise<void>;
  reducedMotion?: boolean;
}

const SOURCE_LABELS: Record<string, string> = {
  dataset_item: '个人条目',
  diary_revision: '历史日记',
  inbox_document: '收集资料',
};

const POPOVER_WIDTH = 272;

/**
 * 卡片右上角 📎 旁路历史参考徽标与中性对照浮层（Spec §4.2 Scene #6）：
 * - 通过 Portal 挂载到顶层视口并按锚点自动防裁切定位，绝不被下方 ReactFlow 卡片遮挡；
 * - 悬停或点击展开，移开自动收起，零干扰心流；
 * - 明确区分「忽略」与「引入当前思考」，未点引入前永不进入主模型上下文。
 */
export function SidecarReferencePopover({
  hints,
  pinnedRefIds,
  onDismiss,
  onPin,
  reducedMotion = false,
}: SidecarReferenceBadgeProps) {
  const badgeRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [hoverOpen, setHoverOpen] = useState(false);
  const [clickLockedOpen, setClickLockedOpen] = useState(false);
  const [pinningId, setPinningId] = useState<string | null>(null);
  const [coords, setCoords] = useState<{ top: number; left: number } | null>(null);

  const open = hoverOpen || clickLockedOpen;

  const updatePosition = useCallback(() => {
    const rect = badgeRef.current?.getBoundingClientRect();
    if (!rect) return;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const left = Math.max(
      12,
      Math.min(vw - POPOVER_WIDTH - 12, rect.right - POPOVER_WIDTH),
    );
    const spaceBelow = vh - rect.bottom;
    const top =
      spaceBelow >= 220
        ? rect.bottom + 6
        : Math.max(12, rect.top - 220);
    setCoords({ top, left });
  }, []);

  const cancelPendingClose = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const scheduleHoverClose = useCallback(() => {
    cancelPendingClose();
    closeTimerRef.current = window.setTimeout(() => {
      setHoverOpen(false);
      closeTimerRef.current = null;
    }, 150);
  }, [cancelPendingClose]);

  useEffect(() => {
    if (!open) return;
    updatePosition();
    const onResizeOrScroll = () => updatePosition();
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (badgeRef.current?.contains(target) || popoverRef.current?.contains(target)) {
        return;
      }
      setHoverOpen(false);
      setClickLockedOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setHoverOpen(false);
        setClickLockedOpen(false);
      }
    };
    window.addEventListener('resize', onResizeOrScroll);
    window.addEventListener('scroll', onResizeOrScroll, true);
    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('resize', onResizeOrScroll);
      window.removeEventListener('scroll', onResizeOrScroll, true);
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [open, updatePosition]);

  useEffect(() => {
    return () => cancelPendingClose();
  }, [cancelPendingClose]);

  if (!hints.length) return null;

  const hasPinned = hints.some((h) => pinnedRefIds.has(h.ref_id));

  const popoverNode =
    typeof document !== 'undefined'
      ? createPortal(
          <AnimatePresence>
            {open && coords ? (
              <motion.div
                ref={popoverRef}
                className="tg-rag-popover tg-rag-popover--portal"
                role="dialog"
                aria-label="过往历史参考"
                style={{ top: coords.top, left: coords.left, width: POPOVER_WIDTH }}
                initial={
                  reducedMotion
                    ? { opacity: 0 }
                    : { opacity: 0, y: -4, scale: 0.96 }
                }
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={
                  reducedMotion
                    ? { opacity: 0 }
                    : { opacity: 0, y: -4, scale: 0.96 }
                }
                transition={{ duration: 0.16, ease: 'easeOut' }}
                onMouseEnter={() => {
                  cancelPendingClose();
                  setHoverOpen(true);
                }}
                onMouseLeave={scheduleHoverClose}
                onClick={(event) => event.stopPropagation()}
              >
                <div className="tg-rag-popover-head">
                  <div className="tg-rag-popover-title-row">
                    <strong>过往记录参考</strong>
                    <button
                      type="button"
                      className="tg-rag-close"
                      aria-label="关闭历史参考"
                      onClick={() => {
                        setHoverOpen(false);
                        setClickLockedOpen(false);
                      }}
                    >
                      ×
                    </button>
                  </div>
                  <span>仅旁路对照 · 未引入不进主链</span>
                </div>

                <ul className="tg-rag-list">
                  {hints.map((hint) => {
                    const isPinned = pinnedRefIds.has(hint.ref_id);
                    const isBusy = pinningId === hint.ref_id;
                    return (
                      <li key={hint.ref_id} className="tg-rag-item">
                        <div className="tg-rag-item-tags">
                          <span className={`tg-rag-rel tg-rag-rel--${hint.relation}`}>
                            {RAG_RELATION_LABELS[hint.relation]}
                          </span>
                          <span className="tg-rag-src">
                            {SOURCE_LABELS[hint.source_type] ?? '本地记录'}
                          </span>
                        </div>
                        <div className="tg-rag-title">{hint.title}</div>
                        <p className="tg-rag-snippet">{hint.snippet}</p>
                        <div className="tg-rag-actions">
                          <button
                            type="button"
                            className="tg-rag-ignore"
                            onClick={() => onDismiss(hint.ref_id)}
                          >
                            忽略
                          </button>
                          {isPinned ? (
                            <span className="tg-rag-pinned-tag">✓ 已引入当前思考</span>
                          ) : (
                            <button
                              type="button"
                              className="tg-rag-pin"
                              disabled={isBusy}
                              onClick={() => {
                                setPinningId(hint.ref_id);
                                void onPin(hint).finally(() => setPinningId(null));
                              }}
                            >
                              {isBusy ? '引入中…' : '引入当前思考'}
                            </button>
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              </motion.div>
            ) : null}
          </AnimatePresence>,
          document.body,
        )
      : null;

  return (
    <div
      className="tg-rag-anchor nodrag nopan"
      onMouseEnter={() => {
        cancelPendingClose();
        updatePosition();
        setHoverOpen(true);
      }}
      onMouseLeave={scheduleHoverClose}
      onClick={(event) => event.stopPropagation()}
    >
      <motion.button
        ref={badgeRef}
        type="button"
        className={`tg-rag-badge${hasPinned ? ' is-pinned' : ''}`}
        aria-label={`查看 ${hints.length} 条过往历史参考`}
        aria-expanded={open}
        initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.8 }}
        animate={{ opacity: 1, scale: 1 }}
        transition={{ duration: 0.18, ease: 'easeOut' }}
        onClick={(event) => {
          event.stopPropagation();
          updatePosition();
          setClickLockedOpen((prev) => !prev);
        }}
      >
        <span aria-hidden="true">📎</span>
        {hints.length > 1 ? <span>{hints.length}</span> : null}
      </motion.button>
      {popoverNode}
    </div>
  );
}
