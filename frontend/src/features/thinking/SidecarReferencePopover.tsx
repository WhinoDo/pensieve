import { AnimatePresence, motion } from 'motion/react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import { inspectSidecarProvenance } from './memoryGovernance';
import {
  RAG_RELATION_LABELS,
  RAG_RELATION_ORDER,
  type RagHintItem,
  type RagRelation,
} from './types';

export interface SidecarReferenceBadgeProps {
  nodeId: string;
  hints: RagHintItem[];
  pinnedRefIds: ReadonlySet<string>;
  pinnedRelations?: ReadonlyMap<string, RagRelation>;
  onDismiss: (hint: RagHintItem) => void;
  onPin: (hint: RagHintItem, relation?: RagRelation) => Promise<void>;
  onOpenSourceDoc?: (docId: string, highlightQuote?: string) => void;
  reducedMotion?: boolean;
}

const SOURCE_LABELS: Record<string, string> = {
  dataset_item: '个人条目',
  diary_revision: '历史日记',
  inbox_document: '收集资料',
};

const POPOVER_WIDTH = 286;

function RagRelationPillSwitch({
  activeRelation,
  disabled,
  reducedMotion,
  onSelect,
}: {
  activeRelation: RagRelation;
  disabled: boolean;
  reducedMotion: boolean;
  onSelect: (relation: RagRelation) => void;
}) {
  const capsule = useSlidingCapsule(activeRelation);
  return (
    <div
      ref={capsule.trackRef}
      className="tg-rag-rel-pills"
      data-slider-ready={capsule.ready ? 'true' : 'false'}
    >
      <SlidingCapsuleThumb
        geometry={capsule.geometry}
        animate={capsule.animate}
        reducedMotion={reducedMotion}
        className="tg-rag-rel-pill-bg"
      />
      {RAG_RELATION_ORDER.map((relKey) => {
        const selected = activeRelation === relKey;
        return (
          <button
            key={relKey}
            ref={(el) => capsule.setItemRef(relKey, el)}
            type="button"
            className={`tg-rag-rel-pill${selected ? ' is-active' : ''}`}
            aria-pressed={selected}
            disabled={disabled}
            onClick={() => {
              if (selected || disabled) return;
              playUiSound('pill');
              onSelect(relKey);
            }}
          >
            <span className="tg-rag-rel-pill-text">
              {RAG_RELATION_LABELS[relKey]}
            </span>
          </button>
        );
      })}
    </div>
  );
}

/**
 * 卡片右上角 📎 旁路历史参考徽标与中性对照浮层（Spec §4.2 Scene #6 + Spec S2）：
 * - 通过 Portal 挂载到顶层视口并按锚点自动防裁切定位，绝不被下方 ReactFlow 卡片遮挡；
 * - 悬停或点击展开，移开自动收起，零干扰心流；
 * - 点击「引入当前思考」后，关系标签升级为 3 枚微型胶囊（相似经验 / 观点演进 / 曾放弃尝试），
 *   带 Motion layoutId 滑块（遵循 prefers-reduced-motion），顺手切选即可捕获高权重纠偏样本；
 * - 明确区分「忽略」（生成困难负样本）与「引入当前思考」，未点引入前永不进入主模型上下文。
 */
export function SidecarReferencePopover({
  hints,
  pinnedRefIds,
  pinnedRelations,
  onDismiss,
  onPin,
  onOpenSourceDoc,
  reducedMotion = false,
}: SidecarReferenceBadgeProps) {
  const badgeRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [hoverOpen, setHoverOpen] = useState(false);
  const [clickLockedOpen, setClickLockedOpen] = useState(false);
  const [pinningId, setPinningId] = useState<string | null>(null);
  const [switchingKey, setSwitchingKey] = useState<string | null>(null);
  const [localRelations, setLocalRelations] = useState<Record<string, RagRelation>>({});
  const [expandedExcerpts, setExpandedExcerpts] = useState<Record<string, boolean>>({});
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
      spaceBelow >= 250
        ? rect.bottom + 6
        : Math.max(12, rect.top - 250);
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
    window.addEventListener('resize', onResizeOrScroll);
    window.addEventListener('scroll', onResizeOrScroll, true);
    window.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('resize', onResizeOrScroll);
      window.removeEventListener('scroll', onResizeOrScroll, true);
      window.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [open, updatePosition]);

  useEscapeLayer(open, () => {
    setHoverOpen(false);
    setClickLockedOpen(false);
  });

  useEffect(() => {
    return () => cancelPendingClose();
  }, [cancelPendingClose]);

  if (!hints.length) return null;

  const hasPinned = hints.some((h) => pinnedRefIds.has(h.ref_id));
  const pinnedCount = hints.filter((h) => pinnedRefIds.has(h.ref_id)).length;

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
                    : { opacity: 0, y: -4, scale: 0.97, filter: 'blur(2px)' }
                }
                animate={
                  reducedMotion
                    ? { opacity: 1 }
                    : { opacity: 1, y: 0, scale: 1, filter: 'blur(0px)' }
                }
                exit={
                  reducedMotion
                    ? { opacity: 0 }
                    : { opacity: 0, y: -4, scale: 0.97, filter: 'blur(2px)' }
                }
                transition={{
                  duration: reducedMotion ? 0.08 : 0.15,
                  ease: [0.23, 1, 0.32, 1],
                }}
                onMouseEnter={() => {
                  cancelPendingClose();
                  setHoverOpen(true);
                }}
                onMouseLeave={scheduleHoverClose}
                onClick={(event) => event.stopPropagation()}
              >
                <div className="tg-rag-popover-head">
                  <div className="tg-rag-popover-title-row">
                    <div className="tg-rag-popover-title-left">
                      <strong>过往记录参考</strong>
                      <span
                        className={`tg-rag-count-pill${pinnedCount > 0 ? ' has-pinned' : ''}`}
                      >
                        已引入 {pinnedCount}/{hints.length}
                      </span>
                    </div>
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
                  {hints.map((hint, idx) => {
                    const isPinned = pinnedRefIds.has(hint.ref_id);
                    const isBusy = pinningId === hint.ref_id;
                    const activeRelation: RagRelation =
                      localRelations[hint.ref_id] ??
                      pinnedRelations?.get(hint.ref_id) ??
                      hint.relation;
                    const relationOverridden = isPinned && activeRelation !== hint.relation;

                    const provenance = inspectSidecarProvenance(hint);
                    const isExpanded = Boolean(expandedExcerpts[hint.ref_id]);
                    const displayedText = isExpanded ? provenance.fullExcerpt : hint.snippet;

                    return (
                      <motion.li
                        key={hint.ref_id}
                        className={`tg-rag-item${isPinned ? ' is-pinned' : ' is-isolated'}`}
                        data-pinned={isPinned ? 'true' : 'false'}
                        initial={reducedMotion ? false : { opacity: 0, y: 6 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={
                          reducedMotion
                            ? { duration: 0 }
                            : {
                                duration: 0.22,
                                delay: Math.min(idx, 5) * 0.055,
                                ease: [0.23, 1, 0.32, 1],
                              }
                        }
                      >
                        <div className="tg-rag-item-tags tg-rag-item-bar">
                          <span className="tg-rag-item-tags-left">
                            <span className={`tg-rag-index-pill${isPinned ? ' is-pinned' : ''}`}>
                              {idx + 1}
                            </span>
                            <span className={`tg-rag-rel tg-rag-rel--${activeRelation}`}>
                              {RAG_RELATION_LABELS[activeRelation]}
                            </span>
                          </span>
                          <span className="tg-rag-src">
                            {SOURCE_LABELS[hint.source_type] ?? '本地记录'}
                            {provenance.kbModeLabel ? ` · ${provenance.kbModeLabel}` : ''}
                          </span>
                        </div>
                        <div className="tg-rag-title">
                          {hint.title}
                          {provenance.heading && provenance.heading !== hint.title ? (
                            <span className="tg-rag-heading-sub"> · {provenance.heading}</span>
                          ) : null}
                        </div>
                        <p className="tg-rag-snippet">{displayedText}</p>

                        {provenance.hasExtendedExcerpt || provenance.action ? (
                          <div className="tg-rag-provenance-row">
                            {provenance.hasExtendedExcerpt ? (
                              <button
                                type="button"
                                className="tg-rag-prov-btn"
                                onClick={() =>
                                  setExpandedExcerpts((prev) => ({
                                    ...prev,
                                    [hint.ref_id]: !prev[hint.ref_id],
                                  }))
                                }
                              >
                                {isExpanded ? '收起语境' : '展开完整语境'}
                              </button>
                            ) : (
                              <span />
                            )}
                            {provenance.action ? (
                              provenance.action.kind === 'reader' ? (
                                onOpenSourceDoc ? (
                                  <button
                                    type="button"
                                    className="tg-rag-prov-link"
                                    onClick={() => {
                                      const act = provenance.action;
                                      if (act && act.kind === 'reader') {
                                        setHoverOpen(false);
                                        setClickLockedOpen(false);
                                        onOpenSourceDoc(act.docId, act.highlightQuote);
                                      }
                                    }}
                                  >
                                    {provenance.action.label}
                                  </button>
                                ) : null
                              ) : (
                                <Link
                                  to={provenance.action.route}
                                  className="tg-rag-prov-link"
                                  onClick={() => {
                                    setHoverOpen(false);
                                    setClickLockedOpen(false);
                                  }}
                                >
                                  {provenance.action.label}
                                </Link>
                              )
                            ) : null}
                          </div>
                        ) : null}

                        {isPinned ? (
                          <div className="tg-rag-rel-switcher" role="group" aria-label="修正历史参考关系类型">
                            <span className="tg-rag-rel-switcher-label">
                              {relationOverridden
                                ? `已纠偏（原判：${RAG_RELATION_LABELS[hint.relation]}）`
                                : '关系判断（可一键切换纠偏）'}
                            </span>
                            <RagRelationPillSwitch
                              activeRelation={activeRelation}
                              disabled={switchingKey !== null}
                              reducedMotion={reducedMotion}
                              onSelect={(relKey) => {
                                const busyKey = `${hint.ref_id}:${relKey}`;
                                setLocalRelations((prev) => ({ ...prev, [hint.ref_id]: relKey }));
                                setSwitchingKey(busyKey);
                                void onPin(hint, relKey)
                                  .catch(() => {
                                    setLocalRelations((prev) => {
                                      const next = { ...prev };
                                      delete next[hint.ref_id];
                                      return next;
                                    });
                                  })
                                  .finally(() => setSwitchingKey(null));
                              }}
                            />
                          </div>
                        ) : null}

                        <div className="tg-rag-actions">
                          <button
                            type="button"
                            className="tg-rag-ignore"
                            onClick={() => onDismiss(hint)}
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
                                void onPin(hint, activeRelation).finally(() => setPinningId(null));
                              }}
                            >
                              {isBusy ? '引入中…' : '引入当前思考'}
                            </button>
                          )}
                        </div>
                      </motion.li>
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
        transition={{ duration: reducedMotion ? 0.08 : 0.18, ease: 'easeOut' }}
        onClick={(event) => {
          event.stopPropagation();
          updatePosition();
          setClickLockedOpen((prev) => !prev);
        }}
      >
        <svg
          viewBox="0 0 16 16"
          width="11"
          height="11"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.6"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M13.2 7.2 7.8 12.6a3 3 0 0 1-4.2-4.2l5.8-5.8a2 2 0 1 1 2.8 2.8L6.5 11a1 1 0 0 1-1.4-1.4l4.8-4.8" />
        </svg>
        {hints.length > 1 ? <span>{hints.length}</span> : null}
      </motion.button>
      {popoverNode}
    </div>
  );
}
