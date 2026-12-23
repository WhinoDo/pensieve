import {
  memo,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { Handle, NodeToolbar, Position, type Node, type NodeProps } from '@xyflow/react';
import { motion } from 'motion/react';
import {
  resolveCandidateCardActions,
  type CandidateActionIntent,
} from './cardActions';
import { FormulaRenderer } from './FormulaRenderer';
import type { FormulaEquivalenceStatus } from './formulaCompute';
import {
  CARD_META,
  extractGhostSkeletonPrefix,
  type DivergeMode,
  type LayoutMode,
  type NodeReferenceItem,
  type Point2D,
  type RagHintItem,
  type ThinkingNode,
} from './types';

export type OutgoingPortSide = 'bottom' | 'right' | 'top' | 'left';

export interface ThinkingCardNodeData extends Record<string, unknown> {
  node: ThinkingNode;
  layoutMode: LayoutMode;
  isPinned: boolean;
  isHovered: boolean;
  isSelected?: boolean;
  isFocused?: boolean;
  showToolbar?: boolean;
  toolbarPosition?: Position;
  portSide?: OutgoingPortSide;
  isExpanded?: boolean;
  isFoldingOut?: boolean;
  isGeneratingTarget?: boolean;
  isWheelTarget?: boolean;
  isCursorLinked: boolean;
  isPreviewDimmed: boolean;
  isPreviewTarget: boolean;
  isDeletePreview?: boolean;
  isDeleteBranchPreview?: boolean;
  isPromotePreview?: boolean;
  isWeighedSelected?: boolean;
  isGhostSeeded?: boolean;
  isTourFocus?: boolean;
  hasVerifiedEvidence: boolean;
  formulaEquivalence?: FormulaEquivalenceStatus;
  hasChildren?: boolean;
  isCollapsed?: boolean;
  hiddenChildCount?: number;
  attachedRefs?: NodeReferenceItem[];
  reducedMotion: boolean;
  active: boolean;
  sidecarHints: RagHintItem[];
  onHoverNode: (nodeId: string | null) => void;
  onSelectNode: (node: ThinkingNode) => void;
  onEditNode?: (node: ThinkingNode) => void;
  onUnlockPin: (nodeId: string) => void;
  onAcceptGhost: (node: ThinkingNode, rect: DOMRect) => void;
  onFocusDiverge?: (node: ThinkingNode) => void;
  onQuickDiverge?: (node: ThinkingNode, mode: DivergeMode) => void;
  onAttachReference?: (node: ThinkingNode) => void;
  onAskNode?: (node: ThinkingNode) => void;
  onOpenReference?: (docId: string, highlight?: { start: number; end: number; quote: string }) => void;
  onToggleCollapse?: (nodeId: string) => void;
  onQuickAddChild?: (node: ThinkingNode, anchorPt: Point2D) => void;
  onOpenActionWheel?: (node: ThinkingNode, clientPt: Point2D, mode: 'drag' | 'sticky') => void;
  onStartWheelHold?: (node: ThinkingNode, clientPt: Point2D) => void;
  onAdoptCandidate?: (node: ThinkingNode, continueDiverge: boolean) => void;
  onCandidateAction?: (node: ThinkingNode, intent: CandidateActionIntent) => void;
  onPreferOption?: (node: ThinkingNode) => void;
  onInsertNodeToBody?: (node: ThinkingNode) => void;
  canPreferOption?: boolean;
  canInsertToBody?: boolean;
  onDismissCandidate?: (nodeId: string) => void;
  onDeleteNode?: (nodeId: string, options?: { cascade?: boolean; fromWheel?: boolean }) => void;
  onToggleExpand?: (nodeId: string) => void;
  onRegisterCardDom?: (nodeId: string, el: HTMLDivElement | null) => void;
  renderSidecarBadge?: (nodeId: string, hints: RagHintItem[]) => ReactNode;
}

export type ThinkingFlowNode = Node<ThinkingCardNodeData, 'thinkingCard'>;

const RADIAL_HANDLE_STYLE = {
  top: '50%',
  left: '50%',
  right: 'auto',
  bottom: 'auto',
  transform: 'translate(-50%, -50%)',
} as const;

function normalizeForQuoteDedup(raw: string): string {
  return raw.replace(/[\s，。！？、；：“”‘’"'`·\-—（）()【】[\]]+/g, '').toLocaleLowerCase();
}

function PinLockIcon() {
  return (
    <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3.5" y="7" width="9" height="6.5" rx="1.5" />
      <path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" />
    </svg>
  );
}

function ThinkingCardNodeComponent({ data, positionAbsoluteX, positionAbsoluteY }: NodeProps<ThinkingFlowNode>) {
  const cardRef = useRef<HTMLDivElement>(null);
  const labelRef = useRef<HTMLParagraphElement>(null);
  const formulaRef = useRef<HTMLDivElement>(null);
  const noteRef = useRef<HTMLParagraphElement>(null);
  const aiReviewRef = useRef<HTMLParagraphElement>(null);
  const quoteRef = useRef<HTMLDivElement>(null);
  const refQuoteRef = useRef<HTMLButtonElement>(null);
  const {
    node,
    layoutMode,
    isPinned,
    isHovered,
    isSelected = false,
    isFocused = false,
    showToolbar,
    toolbarPosition,
    portSide,
    isExpanded = false,
    isFoldingOut = false,
    isGeneratingTarget = false,
    isWheelTarget = false,
    isCursorLinked,
    isPreviewDimmed,
    isPreviewTarget,
    isDeletePreview = false,
    isDeleteBranchPreview = false,
    isPromotePreview = false,
    isWeighedSelected = false,
    isGhostSeeded = false,
    isTourFocus = false,
    hasVerifiedEvidence,
    formulaEquivalence,
    hasChildren = false,
    isCollapsed = false,
    hiddenChildCount = 0,
    attachedRefs = [],
    reducedMotion,
    active,
    sidecarHints,
    onHoverNode,
    onSelectNode,
    onEditNode,
    onUnlockPin,
    onAcceptGhost,
    onFocusDiverge,
    onQuickDiverge,
    onAttachReference,
    onAskNode,
    onOpenReference,
    onToggleCollapse,
    onQuickAddChild,
    onOpenActionWheel,
    onStartWheelHold,
    onAdoptCandidate,
    onCandidateAction,
    onPreferOption,
    onInsertNodeToBody,
    canPreferOption = true,
    canInsertToBody = true,
    onDismissCandidate,
    onDeleteNode,
    onToggleExpand,
    onRegisterCardDom,
    renderSidecarBadge,
  } = data;

  const meta = CARD_META[node.kind];
  const isGhost = node.kind === 'ghost_question';
  const isSource = node.kind === 'source';
  const isFormula = node.kind === 'formula';
  const isCandidate = node.stage === 'candidate';
  const isRefEvidence = node.evidence?.source_type === 'inbox_doc' && Boolean(node.evidence.source_id);
  const primaryDocId =
    (isRefEvidence ? node.evidence?.source_id : undefined) ??
    node.ref_doc_ids?.[0] ??
    attachedRefs[0]?.doc_id;
  const [bornBloom, setBornBloom] = useState(
    () => typeof node.bornAt === 'number' && Date.now() - node.bornAt < 1800,
  );
  const [domTruncated, setDomTruncated] = useState(false);

  useEffect(() => {
    if (!bornBloom) return;
    const timer = window.setTimeout(() => setBornBloom(false), 950);
    return () => window.clearTimeout(timer);
  }, [bornBloom]);

  useLayoutEffect(() => {
    if (isExpanded) return;
    const checkOverflow = () => {
      const labelEl = labelRef.current;
      const formulaEl = formulaRef.current;
      const noteEl = noteRef.current;
      const aiReviewEl = aiReviewRef.current;
      const quoteEl = quoteRef.current;
      const refQuoteEl = refQuoteRef.current;
      const truncated =
        Boolean(labelEl && labelEl.scrollHeight > labelEl.clientHeight + 1) ||
        Boolean(
          formulaEl &&
            (formulaEl.scrollWidth > formulaEl.clientWidth + 1 ||
              formulaEl.scrollHeight > formulaEl.clientHeight + 1),
        ) ||
        Boolean(noteEl && noteEl.scrollHeight > noteEl.clientHeight + 1) ||
        Boolean(aiReviewEl && aiReviewEl.scrollHeight > aiReviewEl.clientHeight + 1) ||
        Boolean(quoteEl && quoteEl.scrollWidth > quoteEl.clientWidth + 1) ||
        Boolean(refQuoteEl && refQuoteEl.scrollWidth > refQuoteEl.clientWidth + 1);
      setDomTruncated((prev) => (prev === truncated ? prev : truncated));
    };
    checkOverflow();
    const el = cardRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(checkOverflow);
    ro.observe(el);
    return () => ro.disconnect();
  }, [
    isExpanded,
    node.kind,
    node.label,
    node.latex,
    node.note,
    node.ai_review,
    node.evidence?.quote,
    hasVerifiedEvidence,
    isRefEvidence,
  ]);

  const rawVerifiedQuote =
    hasVerifiedEvidence && node.evidence?.quote ? node.evidence.quote : '';
  const isDuplicateCompactQuote =
    !isExpanded &&
    Boolean(rawVerifiedQuote) &&
    (() => {
      const normLabel = normalizeForQuoteDedup(node.label);
      const normQuote = normalizeForQuoteDedup(rawVerifiedQuote);
      return Boolean(normQuote && normLabel.includes(normQuote));
    })();
  const shownQuote =
    isRefEvidence && node.evidence?.quote
      ? node.evidence.quote
      : isDuplicateCompactQuote
        ? ''
        : rawVerifiedQuote;
  const hasExtraRefs =
    !isSource &&
    (attachedRefs.length > 2 ||
      attachedRefs.some((r) => Array.from(r.title).length > 14));
  const heuristicLong =
    Array.from(node.label).length > 46 ||
    node.label.includes('\n') ||
    Boolean(node.latex && (Array.from(node.latex).length > 44 || node.latex.includes('\n'))) ||
    Boolean(node.note && (Array.from(node.note).length > 32 || node.note.includes('\n'))) ||
    Boolean(node.ai_review && (Array.from(node.ai_review).length > 52 || node.ai_review.includes('\n'))) ||
    Boolean(shownQuote && (Array.from(shownQuote).length > 16 || shownQuote.includes('\n')));
  const canToggleExpand =
    Boolean(onToggleExpand) && (isExpanded || domTruncated || heuristicLong || hasExtraRefs);

  const handleCardActivate = () => {
    if (isGhost) {
      const rect = cardRef.current?.getBoundingClientRect();
      if (rect) {
        onAcceptGhost(node, rect);
      }
      return;
    }
    if (isSource && primaryDocId && onOpenReference) {
      const hl =
        isRefEvidence && node.evidence
          ? { start: node.evidence.start, end: node.evidence.end, quote: node.evidence.quote }
          : undefined;
      onOpenReference(primaryDocId, hl);
      onSelectNode(node);
      return;
    }
    onSelectNode(node);
  };

  const handleCardDoubleClick = (event: ReactMouseEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement | null;
    if (target?.closest('.nodrag')) return;
    if (isGhost) return;
    if (onEditNode) {
      event.stopPropagation();
      onEditNode(node);
      return;
    }
    if (isCandidate) return;
    event.stopPropagation();
    onFocusDiverge?.(node);
  };

  const canSummonWheel = !isGhost && !isCandidate && Boolean(onOpenActionWheel);

  useLayoutEffect(() => {
    onRegisterCardDom?.(node.id, cardRef.current);
    return () => {
      onRegisterCardDom?.(node.id, null);
    };
  }, [node.id, onRegisterCardDom]);

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    // 轮盘打开时按键全部交给轮盘，卡片自身不再响应，避免一次按键触发两个动作
    if (isWheelTarget || event.nativeEvent.isComposing) return;
    if (
      (event.key === 'Enter' || event.key === ' ') &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.shiftKey &&
      !event.altKey &&
      event.target === cardRef.current
    ) {
      if (isGhost || (!isSelected && !isCandidate)) {
        event.preventDefault();
        event.stopPropagation();
        handleCardActivate();
        return;
      }
    }
    if (
      !isSelected &&
      (event.key === 'Delete' || event.key === 'Backspace') &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.shiftKey &&
      !event.altKey &&
      event.target === cardRef.current &&
      (isCandidate ? Boolean(onDismissCandidate) : Boolean(onDeleteNode))
    ) {
      event.preventDefault();
      event.stopPropagation();
      if (isCandidate) onDismissCandidate?.(node.id);
      else onDeleteNode?.(node.id);
      return;
    }
    if ((event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) && canSummonWheel) {
      event.preventDefault();
      const rect = cardRef.current?.getBoundingClientRect();
      if (rect) {
        onOpenActionWheel?.(
          node,
          { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 },
          'sticky',
        );
      }
    }
  };

  const handleContextMenu = (event: ReactMouseEvent<HTMLDivElement>) => {
    if (!canSummonWheel) return;
    event.preventDefault();
    event.stopPropagation();
    if (!isWheelTarget) {
      onOpenActionWheel?.(node, { x: event.clientX, y: event.clientY }, 'sticky');
    }
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!canSummonWheel) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest('.nodrag')) return;

    if (event.button === 2 || (event.button === 0 && event.ctrlKey)) {
      event.preventDefault();
      event.stopPropagation();
      onOpenActionWheel?.(node, { x: event.clientX, y: event.clientY }, 'drag');
      return;
    }

    if (event.button === 0 && onStartWheelHold) {
      onStartWheelHold(node, { x: event.clientX, y: event.clientY });
    }
  };

  const isRadial = layoutMode === 'radial';
  const isHorizontal = layoutMode === 'horizontal';
  const isRootNode = node.parent_id === null;
  const targetHandlePos = isHorizontal ? Position.Left : Position.Top;
  const sourceHandlePos = isHorizontal ? Position.Right : Position.Bottom;
  const effectivePortSide: OutgoingPortSide =
    portSide ?? (isHorizontal ? 'right' : 'bottom');
  const effectiveToolbarPosition: Position =
    toolbarPosition ?? (isHorizontal || isRootNode ? Position.Top : Position.Bottom);
  const toolbarSharesPortEdge =
    (effectiveToolbarPosition === Position.Bottom && effectivePortSide === 'bottom') ||
    (effectiveToolbarPosition === Position.Top && effectivePortSide === 'top') ||
    (effectiveToolbarPosition === Position.Right && effectivePortSide === 'right') ||
    (effectiveToolbarPosition === Position.Left && effectivePortSide === 'left');
  const shouldDisplayToolbar = showToolbar ?? (isSelected || isFocused);
  const showNodeToolbar = Boolean(
    shouldDisplayToolbar &&
      !isFoldingOut &&
      !isGhost &&
      !isCandidate &&
      !isWheelTarget &&
      !isPreviewDimmed &&
      !isDeletePreview &&
      (onEditNode || onQuickDiverge || onAskNode || onAttachReference || (hasChildren && onToggleCollapse) || isPinned),
  );

  return (
    /* 严禁在外框开启 Motion layout：坐标位移由 rAF 阻尼插值器统一驱动，杜绝缩放矩阵冲突 */
    <div
      className="tg-card-shell"
      style={isFoldingOut ? { pointerEvents: 'none' } : undefined}
      data-node-id={node.id}
      data-node-kind={node.kind}
      data-node-stage={node.stage ?? 'committed'}
      data-node-origin={node.origin ?? 'body'}
      data-root={isRootNode ? 'true' : 'false'}
      data-selected={isSelected ? 'true' : 'false'}
      data-ghost-seeded={isGhost ? (isGhostSeeded ? 'true' : 'false') : undefined}
      data-focused={isFocused ? 'true' : 'false'}
      data-expanded={isExpanded ? 'true' : 'false'}
      data-folding={isFoldingOut ? 'true' : undefined}
      data-generating-focus={isGeneratingTarget ? 'true' : 'false'}
      data-pinned={isPinned ? 'true' : 'false'}
      data-pos-x={Math.round(positionAbsoluteX)}
      data-pos-y={Math.round(positionAbsoluteY)}
      data-preview-dimmed={isPreviewDimmed ? 'true' : 'false'}
      data-preview-target={isPreviewTarget ? 'true' : 'false'}
      data-tour-focus={isTourFocus ? 'true' : undefined}
      onMouseEnter={() => onHoverNode(node.id)}
      onMouseLeave={() => onHoverNode(null)}
    >
      <Handle
        type="target"
        position={targetHandlePos}
        style={isRadial ? RADIAL_HANDLE_STYLE : undefined}
        className={isRadial ? 'tg-handle tg-handle--radial' : 'tg-handle'}
        isConnectable={false}
      />

      <motion.div
        ref={cardRef}
        role={isGhost ? 'button' : undefined}
        tabIndex={isFoldingOut ? -1 : 0}
        className={`tg-card tg-card--${node.kind}${isRootNode ? ' tg-card--root' : ''}${isGhost && isGhostSeeded ? ' tg-card--ghost-seeded' : ''}${isCandidate ? ' tg-card--candidate' : ''}${isExpanded ? ' tg-card--expanded' : ''}${isGeneratingTarget ? ' tg-card--generating-focus' : ''}${isSelected ? ' tg-card--selected' : ''}${isFocused ? ' tg-card--focused' : ''}${isTourFocus ? ' tg-card--tour-focus' : ''}${isWheelTarget ? ' tg-card--wheel-target' : ''}${bornBloom && !reducedMotion && active ? ' tg-card--born' : ''}${isHovered ? ' tg-card--hovered' : ''}${isCursorLinked ? ' tg-card--cursor-linked' : ''}${isPreviewDimmed ? ' tg-card--dimmed' : ''}${isPreviewTarget ? ' tg-card--preview-target' : ''}${isDeletePreview ? ' tg-card--delete-preview' : ''}${isDeleteBranchPreview ? ' tg-card--delete-branch-preview' : ''}${isPromotePreview ? ' tg-card--promote-preview' : ''}`}
        data-cursor-linked={isCursorLinked ? 'true' : 'false'}
        data-wheel-target={isWheelTarget ? 'true' : 'false'}
        data-delete-preview={isDeletePreview ? 'true' : 'false'}
        data-delete-branch-preview={isDeleteBranchPreview ? 'true' : 'false'}
        data-promote-preview={isPromotePreview ? 'true' : 'false'}
        data-active={active ? 'true' : 'false'}
        initial={
          reducedMotion
            ? { opacity: 0 }
            : isHorizontal
              ? { opacity: 0, scale: 0.92, x: -10 }
              : { opacity: 0, scale: 0.92, y: -8 }
        }
        animate={{
          opacity: isFoldingOut ? 0 : isPreviewDimmed ? 0.3 : 1,
          scale: isFoldingOut ? 0.78 : 1,
          x: 0,
          y: 0,
        }}
        transition={
          reducedMotion
            ? { duration: 0.1 }
            : isFoldingOut
              ? { duration: 0.16, ease: [0.32, 0, 0.67, 0] }
              : {
                  opacity: { duration: isPreviewDimmed ? 0.14 : 0.18, ease: 'easeOut' },
                  scale: { type: 'spring', stiffness: 410, damping: 30 },
                  x: { type: 'spring', stiffness: 410, damping: 30 },
                  y: { type: 'spring', stiffness: 410, damping: 30 },
                }
        }
        onClick={handleCardActivate}
        onDoubleClick={handleCardDoubleClick}
        onKeyDown={handleKeyDown}
        onContextMenu={handleContextMenu}
        onPointerDown={handlePointerDown}
      >
        <span className="tg-card-rail" aria-hidden="true" />

        <div className="tg-card-header">
          <span className={`tg-card-kind tg-card-kind--${node.kind}`}>
            <span className="tg-card-icon" aria-hidden="true">{meta.icon}</span>
            <span>{meta.badge}</span>
          </span>

          <div className="tg-card-tools">
            {isFormula && formulaEquivalence === 'equivalent' ? (
              <span
                className="tg-formula-equiv-badge"
                title="已校验：与父公式代数恒等"
              >
                ≡ 恒等
              </span>
            ) : null}
            {isWeighedSelected ? (
              <span className="tg-weighed-chip" title="已暂存为当前议题的主选倾向">
                ★ 已倾向
              </span>
            ) : null}
            {isPreviewDimmed ? (
              <span className="tg-archive-preview-chip">将归档</span>
            ) : null}
            {hasChildren && isCollapsed && hiddenChildCount > 0 && onToggleCollapse ? (
              <button
                type="button"
                className="tg-collapsed-badge nodrag"
                title="点击展开已折叠的子树"
                aria-label={`已折叠 ${hiddenChildCount} 个子节点，点击展开`}
                onClick={(event) => {
                  event.stopPropagation();
                  onToggleCollapse(node.id);
                }}
              >
                ▸ +{hiddenChildCount}
              </button>
            ) : null}
            {sidecarHints.length > 0 && renderSidecarBadge
              ? renderSidecarBadge(node.id, sidecarHints)
              : null}
            {isPinned ? (
              <button
                type="button"
                className="tg-pin-badge nodrag"
                title="已手动锁定位置（双击恢复自动排版）"
                aria-label="已锁定卡片位置，双击恢复自动排版"
                onDoubleClick={(event) => {
                  event.stopPropagation();
                  onUnlockPin(node.id);
                }}
                onClick={(event) => event.stopPropagation()}
              >
                <PinLockIcon />
              </button>
            ) : null}
            {canSummonWheel ? (
              <button
                type="button"
                className={`tg-wheel-trigger nodrag${isFocused || isWheelTarget ? ' is-active' : ''}`}
                title="呼出操作轮盘（也可右键按住滑选或长按卡片）"
                aria-label="呼出节点操作轮盘"
                aria-haspopup="menu"
                aria-expanded={isWheelTarget}
                onClick={(event) => {
                  event.stopPropagation();
                  const btnRect = event.currentTarget.getBoundingClientRect();
                  onOpenActionWheel?.(
                    node,
                    { x: btnRect.left + btnRect.width / 2, y: btnRect.top + btnRect.height / 2 },
                    'sticky',
                  );
                }}
              >
                ✦
              </button>
            ) : null}
            {!isCandidate && onDeleteNode ? (
              <button
                type="button"
                className="tg-delete-trigger nodrag"
                title="删除节点（选中卡片按 Delete 也可删除）"
                aria-label="删除节点"
                onClick={(event) => {
                  event.stopPropagation();
                  onDeleteNode(node.id);
                }}
              >
                ×
              </button>
            ) : null}
          </div>
        </div>

        <p ref={labelRef} className="tg-card-label">{node.label}</p>

        {isFormula ? (
          <div
            ref={formulaRef}
            className={`tg-card-formula${isExpanded ? ' is-expanded' : ''}`}
            onPointerDown={(event) => {
              // 仅在出现横向滚动条时阻断节点拖拽，允许拖动滚动条查看长公式
              const el = event.currentTarget;
              if (el.scrollWidth > el.clientWidth + 2) {
                event.stopPropagation();
              }
            }}
          >
            <FormulaRenderer
              latex={node.latex}
              displayMode
              compact={!isExpanded}
              placeholder="双击补充 LaTeX 公式"
            />
          </div>
        ) : null}

        {node.note ? (
          <p ref={noteRef} className="tg-card-note" title={isExpanded ? undefined : node.note}>
            {node.note}
          </p>
        ) : null}

        {hasVerifiedEvidence && node.evidence && !isDuplicateCompactQuote ? (
          <div ref={quoteRef} className="tg-card-quote" title={isExpanded ? undefined : node.evidence.quote}>
            “{node.evidence.quote}”
          </div>
        ) : null}

        {node.ai_review ? (
          <div className="tg-card-ai-review" aria-label="AI 评价">
            <span className="tg-card-ai-review-tag">✦ AI 评价</span>
            <p
              ref={aiReviewRef}
              className={`tg-card-ai-review-text${isExpanded ? ' is-expanded' : ''}`}
              title={isExpanded ? undefined : node.ai_review}
            >
              {node.ai_review}
            </p>
          </div>
        ) : null}

        {isRefEvidence && node.evidence && node.evidence.source_id ? (
          <button
            ref={refQuoteRef}
            type="button"
            className="tg-card-ref-quote nodrag"
            title="点击查看文献原文高亮出处"
            onClick={(event) => {
              event.stopPropagation();
              if (node.evidence?.source_id) {
                onOpenReference?.(node.evidence.source_id, {
                  start: node.evidence.start,
                  end: node.evidence.end,
                  quote: node.evidence.quote,
                });
              }
            }}
          >
            📚 “{node.evidence.quote}”
          </button>
        ) : null}

        {isGhost && isExpanded && node.insert_skeleton ? (
          <div className="tg-card-skeleton-preview">
            <span>续写骨架：{extractGhostSkeletonPrefix(node)}</span>
            <span className="tg-card-skeleton-slot" aria-hidden="true" />
          </div>
        ) : null}

        {attachedRefs.length > 0 && !isSource ? (
          <div className="tg-card-ref-badges">
            {(isExpanded ? attachedRefs : attachedRefs.slice(0, 2)).map((ref) => (
              <button
                key={ref.bind_id}
                type="button"
                className="tg-card-ref-chip nodrag"
                title={`查看挂载文献《${ref.title}》`}
                onClick={(event) => {
                  event.stopPropagation();
                  onOpenReference?.(
                    ref.doc_id,
                    ref.anchor_quote && ref.anchor_start !== null && ref.anchor_end !== null
                      ? { start: ref.anchor_start, end: ref.anchor_end, quote: ref.anchor_quote }
                      : undefined,
                  );
                }}
              >
                📚 {isExpanded ? ref.title : ref.title.slice(0, 14)}
              </button>
            ))}
          </div>
        ) : null}

        {canToggleExpand ? (
          <div className="tg-card-expand-row">
            <button
              type="button"
              className={`tg-card-expand-btn nodrag${isExpanded ? ' is-expanded' : ''}`}
              aria-expanded={isExpanded}
              onClick={(event) => {
                event.stopPropagation();
                onToggleExpand?.(node.id);
              }}
            >
              <span>{isExpanded ? '只看缩略' : '查看全部内容'}</span>
              <span className="tg-card-expand-chevron" aria-hidden="true">
                {isExpanded ? '▴' : '▾'}
              </span>
            </button>
          </div>
        ) : null}

        {isCandidate ? (
          <div className="tg-candidate-actions nodrag" role="group" aria-label="候选发散卡片操作">
            {resolveCandidateCardActions(node, {
              canOpenReference: Boolean(primaryDocId && onOpenReference),
              canPreferOption,
              canInsertToBody,
            }).map((act) => (
              <button
                key={act.id}
                type="button"
                data-cand-action={act.id}
                title={act.title}
                className={`tg-cand-btn tg-cand-btn--${act.variant}`}
                style={{ '--cand-accent': `var(${act.accentVar})` } as CSSProperties}
                onClick={(event) => {
                  event.stopPropagation();
                  if (act.intent.type === 'open_reference') {
                    if (primaryDocId && onOpenReference) {
                      const hl =
                        isRefEvidence && node.evidence
                          ? {
                              start: node.evidence.start,
                              end: node.evidence.end,
                              quote: node.evidence.quote,
                            }
                          : undefined;
                      onOpenReference(primaryDocId, hl);
                    }
                    return;
                  }
                  if (onCandidateAction) {
                    onCandidateAction(node, act.intent);
                    return;
                  }
                  onAdoptCandidate?.(node, act.intent.type === 'adopt_and_diverge');
                }}
              >
                {act.label}
              </button>
            ))}
            <button
              type="button"
              className="tg-cand-btn tg-cand-btn--dismiss"
              aria-label="收起该候选卡片"
              title="忽略并收起该候选卡片"
              onClick={(event) => {
                event.stopPropagation();
                onDismissCandidate?.(node.id);
              }}
            >
              ✕
            </button>
          </div>
        ) : null}

        {isGhost ? (
          <div className={`tg-ghost-cta${isGhostSeeded ? ' tg-ghost-cta--seeded' : ''}`}>
            <span>{isGhostSeeded ? '✍️ 已在左侧待答 · 点击定位' : '点击飞入光标处续写'}</span>
            <kbd>↵</kbd>
          </div>
        ) : null}
      </motion.div>

      <Handle
        type="source"
        position={sourceHandlePos}
        style={isRadial ? RADIAL_HANDLE_STYLE : undefined}
        className={isRadial ? 'tg-handle tg-handle--radial' : 'tg-handle'}
        isConnectable={false}
      />

      {!isFoldingOut && !isGhost && !isCandidate && onQuickAddChild ? (
        <button
          type="button"
          className={`tg-port-add-btn tg-port-add-btn--${effectivePortSide} nodrag nopan`}
          title={
            hasChildren && isCollapsed && hiddenChildCount > 0
              ? `展开 ${hiddenChildCount} 个已折叠子节点`
              : '在此连接口快速添加子节点（Tab）'
          }
          aria-label={
            hasChildren && isCollapsed && hiddenChildCount > 0
              ? `端口展开 ${hiddenChildCount} 个子节点`
              : `为 ${node.label.slice(0, 18)} 添加子节点`
          }
          onClick={(event) => {
            event.stopPropagation();
            if (hasChildren && isCollapsed && onToggleCollapse) {
              onToggleCollapse(node.id);
              return;
            }
            const rect = event.currentTarget.getBoundingClientRect();
            onQuickAddChild(node, {
              x: rect.left + rect.width / 2,
              y: rect.top + rect.height / 2,
            });
          }}
        >
          {hasChildren && isCollapsed && hiddenChildCount > 0 ? `+${hiddenChildCount}` : '+'}
        </button>
      ) : null}

      <NodeToolbar
        isVisible={showNodeToolbar}
        position={effectiveToolbarPosition}
        offset={toolbarSharesPortEdge ? 28 : 8}
        align="center"
        className="tg-node-toolbar nodrag nopan"
      >
        {onEditNode ? (
          <>
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="在左侧面板编辑此卡片内容（双击卡片也可直达）"
              aria-label="快捷编辑此节点"
              onClick={(event) => {
                event.stopPropagation();
                onEditNode(node);
              }}
            >
              <span aria-hidden="true">✎</span>
              <span>编辑</span>
            </button>
            {onQuickDiverge || onAttachReference ? (
              <span className="tg-node-toolbar-sep" aria-hidden="true" />
            ) : null}
          </>
        ) : null}

        {onQuickDiverge ? (
          <>
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="按当前节点一键深挖细化"
              aria-label="快捷深挖此节点"
              onClick={(event) => {
                event.stopPropagation();
                onQuickDiverge(node, 'drill_down');
              }}
            >
              <span aria-hidden="true">✦</span>
              <span>深挖</span>
            </button>
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="快速探索反例与失效边界"
              aria-label="快捷探索反例边界"
              onClick={(event) => {
                event.stopPropagation();
                onQuickDiverge(node, 'challenge');
              }}
            >
              <span aria-hidden="true">⚡</span>
              <span>反例</span>
            </button>
          </>
        ) : null}

        {onAskNode ? (
          <>
            {onEditNode || onQuickDiverge ? (
              <span className="tg-node-toolbar-sep" aria-hidden="true" />
            ) : null}
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="围绕这张卡片结合全文向 AI 提问（纯对话，不修改卡片）"
              aria-label="围绕此卡片向 AI 提问"
              onClick={(event) => {
                event.stopPropagation();
                onAskNode(node);
              }}
            >
              <span aria-hidden="true">💬</span>
              <span>提问</span>
            </button>
          </>
        ) : null}

        {onAttachReference ? (
          <>
            {onQuickDiverge || onAskNode ? <span className="tg-node-toolbar-sep" aria-hidden="true" /> : null}
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="挂载或关联参考文献"
              aria-label="快捷挂载参考文献"
              onClick={(event) => {
                event.stopPropagation();
                onAttachReference(node);
              }}
            >
              <span aria-hidden="true">📚</span>
              <span>文献</span>
            </button>
          </>
        ) : null}

        {isSource && primaryDocId && onOpenReference ? (
          <button
            type="button"
            className="tg-node-toolbar-btn"
            title="打开侧边文献原文阅读器"
            aria-label="快捷阅读文献原文"
            onClick={(event) => {
              event.stopPropagation();
              const hl =
                isRefEvidence && node.evidence
                  ? { start: node.evidence.start, end: node.evidence.end, quote: node.evidence.quote }
                  : undefined;
              onOpenReference(primaryDocId, hl);
            }}
          >
            <span aria-hidden="true">📖</span>
            <span>原文</span>
          </button>
        ) : node.kind === 'option' && onPreferOption && canPreferOption ? (
          <button
            type="button"
            className={`tg-node-toolbar-btn${isWeighedSelected ? ' is-active' : ''}`}
            title={isWeighedSelected ? '取消当前主选倾向' : '标记为当前倾向方案'}
            aria-label={isWeighedSelected ? '快捷取消方案倾向' : '快捷设为方案倾向'}
            onClick={(event) => {
              event.stopPropagation();
              onPreferOption(node);
            }}
          >
            <span aria-hidden="true">★</span>
            <span>{isWeighedSelected ? '已倾向' : '倾向'}</span>
          </button>
        ) : node.kind === 'action' && onInsertNodeToBody && canInsertToBody ? (
          <button
            type="button"
            className="tg-node-toolbar-btn"
            title="作为待办项写入日记正文"
            aria-label="快捷写入正文待办"
            onClick={(event) => {
              event.stopPropagation();
              onInsertNodeToBody(node);
            }}
          >
            <span aria-hidden="true">📝</span>
            <span>入待办</span>
          </button>
        ) : null}

        {hasChildren && onToggleCollapse ? (
          <>
            {((isSource && primaryDocId && onOpenReference) ||
              (node.kind === 'option' && onPreferOption && canPreferOption) ||
              (node.kind === 'action' && onInsertNodeToBody && canInsertToBody)) ? (
              <span className="tg-node-toolbar-sep" aria-hidden="true" />
            ) : null}
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title={isCollapsed ? '展开已折叠的子树' : '折叠当前节点子树'}
              aria-label={isCollapsed ? '快捷展开子树' : '快捷折叠子树'}
              onClick={(event) => {
                event.stopPropagation();
                onToggleCollapse(node.id);
              }}
            >
              <span aria-hidden="true">{isCollapsed ? '▸' : '▾'}</span>
              <span>{isCollapsed ? '展开' : '折叠'}</span>
            </button>
          </>
        ) : null}

        {isPinned ? (
          <>
            <span className="tg-node-toolbar-sep" aria-hidden="true" />
            <button
              type="button"
              className="tg-node-toolbar-btn"
              title="恢复自动排版位置"
              aria-label="快捷解锁节点位置"
              onClick={(event) => {
                event.stopPropagation();
                onUnlockPin(node.id);
              }}
            >
              <PinLockIcon />
              <span>解锁</span>
            </button>
          </>
        ) : null}
      </NodeToolbar>
    </div>
  );
}

export const ThinkingCardNode = memo(ThinkingCardNodeComponent);
