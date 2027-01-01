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
import { Handle, Position, type Node, type NodeProps } from '@xyflow/react';
import { motion } from 'motion/react';
import {
  resolveCandidateCardActions,
  type CandidateActionIntent,
} from './cardActions';
import { shouldIgnoreCardMouseLeave } from './cardHover';
import { formatCardQuotePreview } from './cardQuotePreview';
import { FormulaRenderer } from './FormulaRenderer';
import {
  extractBoardPortalLinks,
  stripPortalMarkersFromNote,
} from './subtreePortal';
import type { FormulaEquivalenceStatus } from './types';
import {
  DEV_STATUS_META,
  formatPortAddAriaLabel,
  getCardDisplayMeta,
  getCardMeta,
  isOverturnedConclusionNode,
  extractGhostSkeletonPrefix,
  computeCompactFormulaScale,
  shouldIsolateFormulaWheel,
  shouldShowCardExpandButton,
  stripEmojiText,
  type BranchDiffStatus,
  type BranchNodeDiffInfo,
  type CardKind,
  type LayoutMode,
  type NodeReferenceItem,
  type Point2D,
  type RagHintItem,
  type SemanticZoomLod,
  type ThinkingNode,
} from './types';

const KIND_SPEC_CODE: Record<CardKind, string> = {
  issue: 'ISS',
  conclusion: 'DEC',
  formula: 'EQ',
  source: 'REF',
  fact: 'FCT',
  action: 'ACT',
  option: 'OPT',
  pro: 'PRO',
  con: 'CON',
  ghost_question: 'GAP',
};

const BRANCH_DIFF_BADGE_META: Record<
  Exclude<BranchDiffStatus, 'unchanged'>,
  { label: string; shortLabel: string }
> = {
  added: { label: '+目标新增', shortLabel: '+新增' },
  removed: { label: '−基线独有', shortLabel: '−独有' },
  modified: { label: '~内容变更', shortLabel: '~变更' },
  reparented: { label: '⇄父级重挂', shortLabel: '⇄重挂' },
};

export type OutgoingPortSide = 'bottom' | 'right' | 'top' | 'left';

export interface ThinkingCardNodeData extends Record<string, unknown> {
  node: ThinkingNode;
  layoutMode: LayoutMode;
  lodLevel?: SemanticZoomLod;
  isPinned: boolean;
  isHovered: boolean;
  isSelected?: boolean;
  isFocused?: boolean;
  portSide?: OutgoingPortSide;
  isExpanded?: boolean;
  isFoldingOut?: boolean;
  isGeneratingTarget?: boolean;
  isWheelTarget?: boolean;
  isCursorLinked: boolean;
  isPreviewDimmed: boolean;
  isPreviewTarget: boolean;
  isFilterDimmed?: boolean;
  isFilterTarget?: boolean;
  isDeletePreview?: boolean;
  isDeleteBranchPreview?: boolean;
  isPromotePreview?: boolean;
  isWeighedSelected?: boolean;
  isWeighedUnselected?: boolean;
  isUnselectedOptionRoot?: boolean;
  weighableOptionCount?: number;
  isIssueDecided?: boolean;
  hasBodyConclusion?: boolean;
  isSpineCard?: boolean;
  isSpineSupportMuted?: boolean;
  isExternalReference?: boolean;
  isGhostSeeded?: boolean;
  isTourFocus?: boolean;
  isPeekTarget?: boolean;
  branchDiff?: BranchNodeDiffInfo;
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
  onHoverLeaveNode?: (nodeId: string) => void;
  onSelectNode: (node: ThinkingNode) => void;
  onEditNode?: (node: ThinkingNode) => void;
  onUnlockPin: (nodeId: string) => void;
  onAcceptGhost: (node: ThinkingNode, rect: DOMRect) => void;
  onFocusDiverge?: (node: ThinkingNode) => void;
  onOpenReference?: (docId: string, highlight?: { start: number; end: number; quote: string }) => void;
  onNavigateBoardPortal?: (route: string) => void;
  onToggleCollapse?: (nodeId: string) => void;
  onQuickAddChild?: (node: ThinkingNode, anchorPt: Point2D) => void;
  onOpenActionWheel?: (node: ThinkingNode, clientPt: Point2D, mode: 'drag' | 'sticky') => void;
  onStartWheelHold?: (node: ThinkingNode, clientPt: Point2D) => void;
  onAdoptCandidate?: (node: ThinkingNode, continueDiverge: boolean) => void;
  onCandidateAction?: (node: ThinkingNode, intent: CandidateActionIntent) => void;
  onWeighIssue?: (node: ThinkingNode) => void;
  canPreferOption?: boolean;
  canInsertToBody?: boolean;
  onDismissCandidate?: (nodeId: string) => void;
  onDeleteNode?: (nodeId: string, options?: { cascade?: boolean; fromWheel?: boolean }) => void;
  onToggleExpand?: (nodeId: string) => void;
  onRegisterCardDom?: (nodeId: string, el: HTMLDivElement | null) => void;
  renderSidecarBadge?: (nodeId: string, hints: RagHintItem[]) => ReactNode;
  renderPluginFooterSlot?: (node: ThinkingNode) => ReactNode;
  hideEmojiIcons?: boolean;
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
    lodLevel = 'detail',
    isPinned,
    isHovered,
    isSelected = false,
    isFocused = false,
    portSide,
    isExpanded = false,
    isFoldingOut = false,
    isGeneratingTarget = false,
    isWheelTarget = false,
    isCursorLinked,
    isPreviewDimmed,
    isPreviewTarget,
    isFilterDimmed = false,
    isFilterTarget = false,
    isDeletePreview = false,
    isDeleteBranchPreview = false,
    isPromotePreview = false,
    isWeighedSelected = false,
    isWeighedUnselected = false,
    isUnselectedOptionRoot = false,
    weighableOptionCount = 0,
    isIssueDecided = false,
    hasBodyConclusion = false,
    isSpineCard = false,
    isSpineSupportMuted = false,
    isExternalReference = false,
    isGhostSeeded = false,
    isTourFocus = false,
    isPeekTarget = false,
    branchDiff,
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
    onHoverLeaveNode,
    onSelectNode,
    onEditNode,
    onUnlockPin,
    onAcceptGhost,
    onFocusDiverge,
    onOpenReference,
    onNavigateBoardPortal,
    onToggleCollapse,
    onQuickAddChild,
    onOpenActionWheel,
    onStartWheelHold,
    onAdoptCandidate,
    onCandidateAction,
    onWeighIssue,
    canPreferOption = true,
    canInsertToBody = true,
    onDismissCandidate,
    onDeleteNode,
    onToggleExpand,
    onRegisterCardDom,
    renderSidecarBadge,
    renderPluginFooterSlot,
    hideEmojiIcons = true,
  } = data;

  const meta = getCardDisplayMeta(node);
  const kindBadge = getCardMeta(node.kind).badge;
  const shouldPreserveLabelEmoji =
    node.origin === 'body' ||
    node.origin === 'node_input' ||
    node.evidence?.source_type === 'diary_body';
  const plainCardLabel =
    hideEmojiIcons && !shouldPreserveLabelEmoji
      ? stripEmojiText(node.label) || node.label
      : node.label;
  const cardAriaLabel =
    meta.badge && meta.badge !== kindBadge
      ? `${kindBadge} · ${meta.badge}：${plainCardLabel}`
      : `${kindBadge}：${plainCardLabel}`;
  const portalLinks = extractBoardPortalLinks(node.note);
  const displayNote = portalLinks.length > 0 ? stripPortalMarkersFromNote(node.note) : (node.note ?? '');
  const isGhost = node.kind === 'ghost_question';
  const isSource = node.kind === 'source';
  const isFormula = node.kind === 'formula';
  const isOverturned = isOverturnedConclusionNode(node);
  const hasLatex = Boolean(node.latex && node.latex.trim());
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
  const [formulaOverflowing, setFormulaOverflowing] = useState(false);
  const [formulaScale, setFormulaScale] = useState(1);
  const formulaScaleRef = useRef(1);
  formulaScaleRef.current = formulaScale;
  const [aiReviewOpen, setAiReviewOpen] = useState(false);

  useEffect(() => {
    setAiReviewOpen(false);
  }, [node.id]);

  const isDiffHighlighted = Boolean(branchDiff && branchDiff.status !== 'unchanged');
  const isDiffMuted = Boolean(
    branchDiff && branchDiff.status === 'unchanged' && !isSelected && !isHovered && !isFocused,
  );
  const effectiveLod: SemanticZoomLod =
    isSelected ||
    isFocused ||
    isHovered ||
    isExpanded ||
    isWheelTarget ||
    isTourFocus ||
    isPeekTarget ||
    isDiffHighlighted
      ? 'detail'
      : lodLevel;
  const isMacroLod = effectiveLod === 'macro';

  useEffect(() => {
    if (!bornBloom) return;
    const timer = window.setTimeout(() => setBornBloom(false), 950);
    return () => window.clearTimeout(timer);
  }, [bornBloom]);

  useLayoutEffect(() => {
    if (isMacroLod) return;
    const checkOverflow = () => {
      const formulaEl = formulaRef.current;
      const formulaScrollEl = formulaEl?.querySelector<HTMLElement>('.tg-formula-view') ?? formulaEl;
      if (formulaScrollEl && !isExpanded) {
        const currentScale = formulaScaleRef.current > 0 ? formulaScaleRef.current : 1;
        const style = window.getComputedStyle(formulaScrollEl);
        const padX =
          (Number.parseFloat(style.paddingLeft) || 0) +
          (Number.parseFloat(style.paddingRight) || 0);
        const availWidth = Math.max(0, formulaScrollEl.clientWidth - padX);
        const katexHtml = formulaScrollEl.querySelector<HTMLElement>(
          '.katex-display > .katex > .katex-html',
        );
        const hasTag = Boolean(katexHtml?.querySelector(':scope > .katex-tag'));
        let nextScale = currentScale;
        if (availWidth > 0 && katexHtml && !hasTag && katexHtml.offsetWidth > 0) {
          const naturalWidth = katexHtml.offsetWidth / currentScale;
          nextScale = computeCompactFormulaScale(naturalWidth, availWidth);
        } else if (availWidth > 0 && formulaScrollEl.scrollWidth > formulaScrollEl.clientWidth + 1) {
          const naturalWidth = Math.max(0, formulaScrollEl.scrollWidth - padX) / currentScale;
          nextScale = computeCompactFormulaScale(naturalWidth, availWidth);
        } else if (availWidth > 0 && !katexHtml) {
          nextScale = 1;
        }
        if (
          Math.abs(nextScale - currentScale) >= 0.02 ||
          (nextScale === 1 && currentScale !== 1)
        ) {
          formulaScaleRef.current = nextScale;
          setFormulaScale(nextScale);
        }
      } else if (isExpanded && formulaScaleRef.current !== 1) {
        formulaScaleRef.current = 1;
        setFormulaScale(1);
      }

      const formulaOverflows = Boolean(
        formulaScrollEl &&
          (formulaScrollEl.scrollWidth > formulaScrollEl.clientWidth + 1 ||
            formulaScrollEl.scrollHeight > formulaScrollEl.clientHeight + 1 ||
            (formulaEl ? formulaEl.scrollHeight > formulaEl.clientHeight + 1 : false)),
      );
      setFormulaOverflowing((prev) => (prev === formulaOverflows ? prev : formulaOverflows));
      if (isExpanded) return;
      const labelEl = labelRef.current;
      const noteEl = noteRef.current;
      const aiReviewEl = aiReviewRef.current;
      const quoteEl = quoteRef.current;
      const refQuoteEl = refQuoteRef.current;
      const truncated =
        Boolean(labelEl && labelEl.scrollHeight > labelEl.clientHeight + 1) ||
        formulaOverflows ||
        Boolean(noteEl && noteEl.scrollHeight > noteEl.clientHeight + 1) ||
        Boolean(aiReviewEl && aiReviewEl.scrollHeight > aiReviewEl.clientHeight + 1) ||
        Boolean(quoteEl && quoteEl.scrollWidth > quoteEl.clientWidth + 1) ||
        Boolean(refQuoteEl && refQuoteEl.scrollWidth > refQuoteEl.clientWidth + 1);
      setDomTruncated((prev) => (prev === truncated ? prev : truncated));
    };
    checkOverflow();
    const el = cardRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    let rafId: number | null = null;
    const scheduleCheck = () => {
      if (rafId !== null) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = null;
        checkOverflow();
      });
    };
    const ro = new ResizeObserver(scheduleCheck);
    ro.observe(el);
    return () => {
      ro.disconnect();
      if (rafId !== null) window.cancelAnimationFrame(rafId);
    };
  }, [
    isExpanded,
    formulaScale,
    node.kind,
    node.tag,
    node.icon,
    node.label,
    node.latex,
    displayNote,
    node.ai_review,
    aiReviewOpen,
    node.evidence?.quote,
    hasVerifiedEvidence,
    isRefEvidence,
    isMacroLod,
  ]);

  useEffect(() => {
    const el = formulaRef.current;
    if (!el || isMacroLod || (!isFormula && !hasLatex)) return;
    const handleWheelCapture = (event: WheelEvent) => {
      const scrollEl = el.querySelector<HTMLElement>('.tg-formula-view') ?? el;
      const isolate = shouldIsolateFormulaWheel(
        {
          scrollWidth: scrollEl.scrollWidth,
          clientWidth: scrollEl.clientWidth,
          scrollHeight: scrollEl.scrollHeight,
          clientHeight: scrollEl.clientHeight,
        },
        event,
      );
      el.classList.toggle('nowheel', isolate);
    };
    el.addEventListener('wheel', handleWheelCapture, { capture: true, passive: true });
    return () => {
      el.removeEventListener('wheel', handleWheelCapture, { capture: true });
    };
  }, [isMacroLod, isFormula, hasLatex, node.latex, isExpanded]);

  const rawVerifiedQuote =
    hasVerifiedEvidence && node.evidence?.quote ? node.evidence.quote : '';
  const cleanedVerifiedQuote = formatCardQuotePreview(rawVerifiedQuote, {
    isFormula,
    hasLatex,
  });
  const isDuplicateCompactQuote =
    !isExpanded &&
    Boolean(cleanedVerifiedQuote) &&
    (() => {
      const normLabel = normalizeForQuoteDedup(node.label);
      const normQuote = normalizeForQuoteDedup(cleanedVerifiedQuote);
      return Boolean(normQuote && normLabel.includes(normQuote));
    })();
  const shownQuote =
    isRefEvidence && node.evidence?.quote
      ? node.evidence.quote
      : isDuplicateCompactQuote
        ? ''
        : cleanedVerifiedQuote;
  const hasExtraRefs =
    !isSource &&
    (attachedRefs.length > 2 ||
      attachedRefs.some((r) => Array.from(r.title).length > 14));
  const canToggleExpand = shouldShowCardExpandButton({
    hasToggleHandler: Boolean(onToggleExpand),
    isExpanded,
    domTruncated,
    hasExtraRefs,
    label: node.label,
    latex: node.latex,
    note: displayNote,
    shownQuote,
  });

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
    cardRef.current?.focus({ preventScroll: true });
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
  const isCompactLod = effectiveLod === 'compact';
  const showSpecCode =
    effectiveLod === 'detail' &&
    !isDiffHighlighted &&
    !node.dev_status &&
    weighableOptionCount < 2 &&
    !(hasChildren && isCollapsed && hiddenChildCount > 0) &&
    !(isExternalReference && !isSource) &&
    sidecarHints.length === 0 &&
    !isWeighedSelected &&
    !isUnselectedOptionRoot &&
    !isPreviewDimmed;
  const hasHeaderActions =
    !isMacroLod && (showSpecCode || isPinned || canSummonWheel || (!isCandidate && Boolean(onDeleteNode)));
  const pluginFooterSlot = !isMacroLod && renderPluginFooterSlot ? renderPluginFooterSlot(node) : null;
  const hasVisibleQuote =
    !isCompactLod && Boolean(hasVerifiedEvidence && node.evidence && !isDuplicateCompactQuote);
  const hasVisibleAiReview = !isCompactLod && Boolean(node.ai_review);
  const hasTrayContent =
    !isMacroLod &&
    (isFormula ||
      hasLatex ||
      (portalLinks.length > 0 && Boolean(onNavigateBoardPortal)) ||
      Boolean(pluginFooterSlot) ||
      hasVisibleQuote ||
      hasVisibleAiReview ||
      Boolean(isRefEvidence && node.evidence && node.evidence.source_id) ||
      Boolean(isGhost && isExpanded && node.insert_skeleton) ||
      canToggleExpand ||
      (attachedRefs.length > 0 && !isSource) ||
      isCandidate ||
      isGhost);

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
  const isInteractiveActive =
    isSelected || isFocused || isHovered || isWheelTarget || isTourFocus || isPeekTarget;
  const restingOpacity = isFoldingOut
    ? 0
    : isPreviewDimmed || isFilterDimmed
      ? 0.3
      : isDiffMuted
        ? 0.46
        : isSpineSupportMuted && !isInteractiveActive
          ? 0.34
          : isWeighedUnselected && !isInteractiveActive
            ? 0.58
            : isOverturned && !isInteractiveActive
              ? 0.72
              : 1;

  return (
    /* 严禁在外框开启 Motion layout：坐标位移由 rAF 阻尼插值器统一驱动，杜绝缩放矩阵冲突 */
    <div
      className="tg-card-shell"
      style={isFoldingOut ? { pointerEvents: 'none' } : undefined}
      data-node-id={node.id}
      data-node-kind={node.kind}
      data-node-stage={node.stage ?? 'committed'}
      data-node-origin={node.origin ?? 'body'}
      data-spine={isSpineCard ? 'true' : 'false'}
      data-weighed-selected={isWeighedSelected ? 'true' : undefined}
      data-weighed-unselected={isWeighedUnselected ? 'true' : undefined}
      data-overturned={isOverturned ? 'true' : undefined}
      data-external-ref={isExternalReference ? 'true' : undefined}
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
      data-filter-dimmed={isFilterDimmed ? 'true' : 'false'}
      data-filter-target={isFilterTarget ? 'true' : 'false'}
      data-tour-focus={isTourFocus ? 'true' : undefined}
      data-peek-target={isPeekTarget ? 'true' : undefined}
      onMouseEnter={() => onHoverNode(node.id)}
      onMouseLeave={(event) => {
        if (shouldIgnoreCardMouseLeave(event.currentTarget, event.relatedTarget)) {
          return;
        }
        if (onHoverLeaveNode) {
          onHoverLeaveNode(node.id);
        } else {
          onHoverNode(null);
        }
      }}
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
        role={isGhost ? 'button' : 'article'}
        aria-label={cardAriaLabel}
        tabIndex={isFoldingOut ? -1 : 0}
        className={`tg-card tg-card--${node.kind}${isOverturned ? ' tg-card--overturned' : ''}${isSpineCard ? ' tg-card--spine' : !isGhost ? ' tg-card--support' : ''}${effectiveLod !== 'detail' ? ` tg-card--lod-${effectiveLod}` : ''}${isRootNode ? ' tg-card--root' : ''}${isGhost && isGhostSeeded ? ' tg-card--ghost-seeded' : ''}${isCandidate ? ' tg-card--candidate' : ''}${isExternalReference ? ' tg-card--external-ref' : ''}${isWeighedSelected ? ' tg-card--weighed-selected' : ''}${isWeighedUnselected ? ' tg-card--weighed-unselected' : ''}${isExpanded ? ' tg-card--expanded' : ''}${isGeneratingTarget ? ' tg-card--generating-focus' : ''}${isSelected ? ' tg-card--selected' : ''}${isFocused ? ' tg-card--focused' : ''}${isTourFocus ? ' tg-card--tour-focus' : ''}${isPeekTarget ? ' tg-card--peek-target' : ''}${isWheelTarget ? ' tg-card--wheel-target' : ''}${bornBloom && !reducedMotion && active ? ' tg-card--born' : ''}${isHovered ? ' tg-card--hovered' : ''}${isCursorLinked ? ' tg-card--cursor-linked' : ''}${isPreviewDimmed ? ' tg-card--dimmed' : ''}${isPreviewTarget ? ' tg-card--preview-target' : ''}${isFilterDimmed ? ' tg-card--filter-dimmed' : ''}${isFilterTarget ? ' tg-card--filter-target' : ''}${branchDiff ? ` tg-card--diff-${branchDiff.status}` : ''}${isDeletePreview ? ' tg-card--delete-preview' : ''}${isDeleteBranchPreview ? ' tg-card--delete-branch-preview' : ''}${isPromotePreview ? ' tg-card--promote-preview' : ''}`}
        data-lod={effectiveLod}
        data-branch-diff={branchDiff?.status}
        data-cursor-linked={isCursorLinked ? 'true' : 'false'}
        data-wheel-target={isWheelTarget ? 'true' : 'false'}
        data-delete-preview={isDeletePreview ? 'true' : 'false'}
        data-delete-branch-preview={isDeleteBranchPreview ? 'true' : 'false'}
        data-promote-preview={isPromotePreview ? 'true' : 'false'}
        data-active={active ? 'true' : 'false'}
        initial={
          !bornBloom
            ? false
            : reducedMotion
              ? { opacity: 0 }
              : isHorizontal
                ? { opacity: 0, scale: 0.92, x: -10 }
                : { opacity: 0, scale: 0.92, y: -8 }
        }
        animate={{
          opacity: restingOpacity,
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
                  opacity: { duration: isPreviewDimmed || isFilterDimmed ? 0.14 : 0.18, ease: 'easeOut' },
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
        <div className="tg-card-header">
          <div className="tg-card-header-main">
            <span className="tg-card-rail" aria-hidden="true" />
            <span className={`tg-card-kind tg-card-kind--${node.kind}${isOverturned ? ' tg-card-kind--overturned' : ''}`} title={meta.badge}>
              {!hideEmojiIcons ? (
                <span className="tg-card-icon" aria-hidden="true">{meta.icon}</span>
              ) : null}
              <span className="tg-card-kind-text">{meta.badge}</span>
            </span>

            {branchDiff && branchDiff.status !== 'unchanged' ? (
              <span
                className={`tg-diff-badge tg-diff-badge--${branchDiff.status}`}
                title={
                  branchDiff.baseLabel
                    ? `分支对比：${BRANCH_DIFF_BADGE_META[branchDiff.status].label}（基线原值：${branchDiff.baseLabel}）`
                    : `分支对比：${BRANCH_DIFF_BADGE_META[branchDiff.status].label}`
                }
              >
                {isMacroLod
                  ? BRANCH_DIFF_BADGE_META[branchDiff.status].shortLabel
                  : BRANCH_DIFF_BADGE_META[branchDiff.status].label}
              </span>
            ) : null}
            {node.dev_status && DEV_STATUS_META[node.dev_status] ? (
              <span
                className={`tg-dev-status-pill tg-dev-status-pill--${node.dev_status}`}
                title={`开发排障状态：${DEV_STATUS_META[node.dev_status].label}`}
              >
                {hideEmojiIcons ? (
                  <span>{DEV_STATUS_META[node.dev_status].shortLabel}</span>
                ) : (
                  <>
                    <span aria-hidden="true">{DEV_STATUS_META[node.dev_status].icon}</span>
                    {!isMacroLod ? <span>{DEV_STATUS_META[node.dev_status].shortLabel}</span> : null}
                  </>
                )}
              </span>
            ) : null}
            {isMacroLod ? (
              hiddenChildCount > 0 ? (
                <span className="tg-macro-subtree-pill">▸ +{hiddenChildCount}</span>
              ) : null
            ) : (
              <>
                {(isFormula || hasLatex) && formulaEquivalence === 'equivalent' ? (
                  <span
                    className="tg-formula-equiv-badge"
                    title="已校验：与父公式代数恒等"
                  >
                    ≡ 恒等
                  </span>
                ) : null}
                {isExternalReference && !isSource ? (
                  <span
                    className="tg-external-fence-chip"
                    title="外部资料参考节点，未经本人转化不计入个人判断模型"
                  >
                    外部参考
                  </span>
                ) : null}
                {weighableOptionCount >= 2 ? (
                  <button
                    type="button"
                    className={`tg-fork-weigh-chip nodrag${isIssueDecided ? ' is-decided' : hasBodyConclusion ? ' is-concluded' : ''}`}
                    aria-label={
                      isIssueDecided
                        ? '该分叉议题已拍板，点击查看或调整倾向'
                        : hasBodyConclusion
                          ? '该议题已有正文结论，点击可补充显式拍板倾向'
                          : `待拍板（${weighableOptionCount} 个选项），点击记录取舍判断`
                    }
                    title={
                      isIssueDecided
                        ? '该分叉议题已记录拍板倾向（点击可查看或调整）'
                        : hasBodyConclusion
                          ? '该议题已形成正文结论，点击可补充或调整显式拍板偏好'
                          : `该议题下有 ${weighableOptionCount} 个分支待拍板（点击记录你的取舍判断）`
                    }
                    onClick={(event) => {
                      event.stopPropagation();
                      if (onWeighIssue) onWeighIssue(node);
                      else onSelectNode(node);
                    }}
                  >
                    {isIssueDecided ? (
                      '✓ 已拍板'
                    ) : hasBodyConclusion ? (
                      '正文已下结论'
                    ) : hideEmojiIcons ? (
                      `待拍板 (${weighableOptionCount})`
                    ) : (
                      <>
                        <span aria-hidden="true">⚖️</span>
                        <span>{` 待拍板 (${weighableOptionCount})`}</span>
                      </>
                    )}
                  </button>
                ) : null}
                {isWeighedSelected ? (
                  <span className="tg-weighed-chip" title="已暂存为当前议题的主选倾向">
                    ★ 已倾向
                  </span>
                ) : isUnselectedOptionRoot ? (
                  <span
                    className="tg-unselected-branch-chip"
                    title="当时未选的备选分支，留痕保留供事后反思对照"
                  >
                    未选分支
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
              </>
            )}
          </div>

          {hasHeaderActions ? (
            <div className="tg-card-tools">
              {showSpecCode ? (
                <span className="tg-card-spec-code" aria-hidden="true">
                  {KIND_SPEC_CODE[node.kind]}
                </span>
              ) : null}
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
                  <svg
                    viewBox="0 0 16 16"
                    width="13"
                    height="13"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                    aria-hidden="true"
                  >
                    <circle cx="8" cy="8" r="2.2" />
                    <path d="M8 2.2v2.2M8 11.6v2.2M2.2 8h2.2M11.6 8h2.2" />
                  </svg>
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
          ) : null}
        </div>

        <div className="tg-card-body">
          <p ref={labelRef} className="tg-card-label">
            {plainCardLabel}
          </p>

          {!isMacroLod && branchDiff?.status === 'modified' && branchDiff.baseLabel ? (
            <p className="tg-card-diff-base" title={`基线 A 原文案：${branchDiff.baseLabel}`}>
              <span>基线原值：</span>
              {branchDiff.baseLabel}
            </p>
          ) : null}

          {!isMacroLod && displayNote ? (
            <p ref={noteRef} className="tg-card-note" title={isExpanded ? undefined : displayNote}>
              {hideEmojiIcons ? stripEmojiText(displayNote) : displayNote}
            </p>
          ) : null}
        </div>

        {hasTrayContent ? (
          <div className="tg-card-tray">
        {isFormula || hasLatex ? (
          <div
            ref={formulaRef}
            className={`tg-card-formula${isExpanded ? ' is-expanded' : ''}${formulaOverflowing ? ' is-overflowing nowheel' : ''}`}
            data-formula-overflow={formulaOverflowing ? 'true' : undefined}
            style={
              formulaScale < 1 && !isExpanded
                ? ({ '--tg-formula-scale': String(formulaScale) } as CSSProperties)
                : undefined
            }
            title={
              !isExpanded && formulaOverflowing && node.latex
                ? `公式较宽，可横向滑动或展开查看完整公式：${node.latex}`
                : undefined
            }
            onMouseDownCapture={(event) => {
              const el = event.currentTarget;
              const scrollEl = el.querySelector<HTMLElement>('.tg-formula-view') ?? el;
              el.classList.toggle('nodrag', scrollEl.scrollWidth > scrollEl.clientWidth + 2);
            }}
            onPointerDownCapture={(event) => {
              const el = event.currentTarget;
              const scrollEl = el.querySelector<HTMLElement>('.tg-formula-view') ?? el;
              const overflows = scrollEl.scrollWidth > scrollEl.clientWidth + 2;
              el.classList.toggle('nodrag', overflows);
              if (overflows) {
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
            {formulaOverflowing && !isExpanded ? (
              <span className="tg-card-formula-scroll-hint" aria-hidden="true">›</span>
            ) : null}
          </div>
        ) : null}

        {portalLinks.length > 0 && onNavigateBoardPortal ? (
          <div className="tg-board-portal-row">
            {portalLinks.map((portal) => (
              <button
                key={portal.route}
                type="button"
                className={`tg-board-portal-pill tg-board-portal-pill--${portal.direction} nodrag`}
                data-testid={`tg-card-portal-${portal.direction}`}
                title={
                  portal.direction === 'to_child'
                    ? '点击一键进入已拆分的独立专题子画板'
                    : '点击一键返回父画板对应入口节点'
                }
                onClick={(event) => {
                  event.stopPropagation();
                  onNavigateBoardPortal(portal.route);
                }}
              >
                <span aria-hidden="true">
                  {portal.direction === 'to_child' ? (hideEmojiIcons ? '→' : '🧭') : '↖'}
                </span>
                <span>{portal.label}</span>
              </button>
            ))}
          </div>
        ) : null}

        {pluginFooterSlot}

        {hasVisibleQuote && shownQuote ? (
          <div ref={quoteRef} className="tg-card-quote" title={isExpanded ? undefined : shownQuote}>
            “{shownQuote}”
          </div>
        ) : null}

        {hasVisibleAiReview && node.ai_review ? (
          <div
            className={`tg-card-ai-review${aiReviewOpen ? ' is-open' : ' is-collapsed'}`}
            aria-label="AI 评价"
          >
            <button
              type="button"
              className="tg-card-ai-review-toggle nodrag"
              aria-expanded={aiReviewOpen}
              title={
                aiReviewOpen
                  ? '收起前提自检与 AI 评价'
                  : '按需展开：查看该判断的隐含前提与边界自检（AI 评价）'
              }
              onClick={(event) => {
                event.stopPropagation();
                setAiReviewOpen((prev) => !prev);
              }}
            >
              <span className="tg-card-ai-review-tag">
                {hideEmojiIcons ? '前提自检 · AI 评价' : '💭 前提自检 · AI 评价'}
              </span>
              <span className="tg-card-ai-review-chevron" aria-hidden="true">
                {aiReviewOpen ? '▴' : '▾'}
              </span>
            </button>
            {aiReviewOpen ? (
              <p
                ref={aiReviewRef}
                className="tg-card-ai-review-text is-expanded"
              >
                {hideEmojiIcons ? stripEmojiText(node.ai_review) : node.ai_review}
              </p>
            ) : null}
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
            {!hideEmojiIcons ? '📚 ' : ''}“{node.evidence.quote}”
          </button>
        ) : null}

        {isGhost && isExpanded && node.insert_skeleton ? (
          <div className="tg-card-skeleton-preview">
            <span>续写骨架：{extractGhostSkeletonPrefix(node)}</span>
            <span className="tg-card-skeleton-slot" aria-hidden="true" />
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
                {!hideEmojiIcons ? '📚 ' : ''}
                {ref.title}
              </button>
            ))}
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
                style={
                  {
                    '--cand-accent': `var(${act.accentVar})`,
                    '--cand-accent-text': `var(${act.accentVar}-text, var(${act.accentVar}))`,
                  } as CSSProperties
                }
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
                {hideEmojiIcons ? stripEmojiText(act.label) : act.label}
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
            <span>
              {isGhostSeeded
                ? hideEmojiIcons
                  ? '已在左侧待答 · 点击定位'
                  : '✍️ 已在左侧待答 · 点击定位'
                : '点击飞入光标处续写'}
            </span>
            <kbd>↵</kbd>
          </div>
        ) : null}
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
              : formatPortAddAriaLabel(plainCardLabel)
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
    </div>
  );
}

export const ThinkingCardNode = memo(ThinkingCardNodeComponent);
