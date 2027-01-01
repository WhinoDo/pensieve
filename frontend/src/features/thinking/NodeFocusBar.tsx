import { AnimatePresence, motion } from 'motion/react';
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { EASE_OUT_EXPO, SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { isImeKeyEvent, isPrimaryModifierKey } from '../../ui/ime';
import { playUiSound } from '../../ui/sound';
import { resolveFocusNodeKindConfig } from './cardActions';
import { FormulaComputePanel } from './FormulaComputePanel';
import {
  checkFormulaEquivalence,
  type FormulaEquivalenceStatus,
} from './formulaCompute';
import { FormulaFieldEditor } from './FormulaFieldEditor';
import { IbisWeighingStrip } from './IbisWeighingStrip';
import { isExternalReferenceNode } from './graphNavigation';
import { findWeighableIssueContext, isPersonalEligibleNode } from './routingSampling';
import {
  extractBoardPortalLinks,
  inspectSubtreeStats,
} from './subtreePortal';
import {
  MAX_ICON_INPUT_UTF16_LENGTH,
  MAX_TAG_LENGTH,
  cleanCardIcon,
  cleanCardTag,
  getCardDisplayMeta,
  getCardMeta,
  normalizeLatexInput,
  type CardKind,
  type DivergeMetaPayload,
  type DivergeMode,
  type EngineTier,
  type NodeReferenceItem,
  type NodeStage,
  type PreferenceTier,
  type RoutingCaseItem,
  type ThinkingCapabilities,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types';
import type { WeighedIssueSelection } from './useThinkingSession';

export interface CardEditDraft {
  label: string;
  note: string;
  latex: string;
  kind: CardKind;
  tag?: string;
  icon?: string;
}

const EDITABLE_CARD_KINDS: ReadonlyArray<{ kind: CardKind; label: string }> = [
  { kind: 'issue', label: '议题' },
  { kind: 'conclusion', label: '判断' },
  { kind: 'formula', label: '公式' },
  { kind: 'option', label: '方案' },
  { kind: 'pro', label: '论据' },
  { kind: 'con', label: '顾虑' },
  { kind: 'fact', label: '事实' },
  { kind: 'action', label: '行动' },
];

export interface NodeFocusBarProps {
  graph: ThinkingGraphState;
  focusedNode: ThinkingNode;
  nodeReferences: NodeReferenceItem[];
  capabilities: ThinkingCapabilities;
  diverging: boolean;
  lastDivergeMeta: DivergeMetaPayload | null;
  focusTarget?: 'edit' | 'diverge' | 'none';
  focusNonce?: number;
  initialDivergeMode?: DivergeMode;
  candidateDrafts?: Map<string, CardEditDraft>;
  onUpdateNode?: (options: {
    nodeId: string;
    label: string;
    note?: string | null;
    latex?: string | null;
    kind?: CardKind;
    tag?: string | null;
    icon?: string | null;
    adoptIfCandidate?: boolean;
  }) => Promise<{ updated: boolean; adopted: boolean }> | void;
  onDeriveChildFormula?: (options: {
    parentNodeId: string;
    label: string;
    latex: string;
    relation: string;
    note?: string;
  }) => Promise<unknown> | void;
  onExitFocus: () => void;
  onSelectFocusNode: (nodeId: string) => void;
  onDiverge: (options: {
    targetNodeId: string;
    mode: DivergeMode;
    userPrompt: string;
    engineTier: EngineTier;
    autoCommit: boolean;
  }) => Promise<void>;
  onAttachReference: (node: ThinkingNode) => void;
  onAskNode?: (node: ThinkingNode) => void;
  onOpenReference: (docId: string, trigger?: HTMLElement | null) => void;
  onNavigateBoardPortal?: (route: string) => void;
  onSplitSubtree?: (options: {
    rootNodeId: string;
    title: string;
    replaceWithPortal: boolean;
    enterAfterSplit: boolean;
  }) => Promise<void>;
  onAdoptAllCandidates: (candidateIds: string[]) => Promise<void>;
  onDismissAllCandidates: (candidateIds: string[]) => void;
  weighedIssueSelections?: Record<string, WeighedIssueSelection>;
  weighedOptionNodeIds?: ReadonlySet<string>;
  onPreferOption?: (node: ThinkingNode) => void;
  onInsertNodeToBody?: (node: ThinkingNode) => void;
  onCaptureIbisWeighing?: (params: {
    issueNodeId: string;
    selectedOptionId: string;
    confidenceTier: PreferenceTier;
    primaryProb?: number | null;
    rationaleNote?: string | null;
  }) => Promise<RoutingCaseItem | null>;
  onAuthorizeIbisWeighing?: (issueNodeId: string) => Promise<RoutingCaseItem | null>;
  reducedMotion?: boolean;
}

export function NodeFocusBar({
  graph,
  focusedNode,
  nodeReferences,
  capabilities,
  diverging,
  lastDivergeMeta,
  focusTarget = 'diverge',
  focusNonce = 0,
  initialDivergeMode,
  candidateDrafts,
  onUpdateNode,
  onDeriveChildFormula,
  onExitFocus,
  onSelectFocusNode,
  onDiverge,
  onAttachReference,
  onAskNode,
  onOpenReference,
  onNavigateBoardPortal,
  onSplitSubtree,
  onAdoptAllCandidates,
  onDismissAllCandidates,
  weighedIssueSelections,
  weighedOptionNodeIds,
  onPreferOption,
  onInsertNodeToBody,
  onCaptureIbisWeighing,
  onAuthorizeIbisWeighing,
  reducedMotion = false,
}: NodeFocusBarProps) {
  const focusConfig = useMemo(
    () => resolveFocusNodeKindConfig(focusedNode.kind),
    [focusedNode.kind],
  );
  const isCandidate = focusedNode.stage === 'candidate';
  const kindLocked = focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question';
  const localCandidateDraftsRef = useRef<Map<string, CardEditDraft>>(new Map());
  const draftsMapRef = useRef<Map<string, CardEditDraft>>(
    candidateDrafts ?? localCandidateDraftsRef.current,
  );
  draftsMapRef.current = candidateDrafts ?? localCandidateDraftsRef.current;

  const initialDraft = (): CardEditDraft => {
    if (isCandidate) {
      const saved = draftsMapRef.current.get(focusedNode.id);
      if (saved) return saved;
    }
    return {
      label: focusedNode.label,
      note: focusedNode.note ?? '',
      latex: focusedNode.latex ?? '',
      kind: focusedNode.kind,
      tag: focusedNode.tag ?? '',
      icon: focusedNode.icon ?? '',
    };
  };

  const resolveEffectiveDivergeMode = useCallback(
    (kind: CardKind, requested?: DivergeMode): DivergeMode => {
      const cfg = resolveFocusNodeKindConfig(kind);
      if (requested && cfg.modeChips.some((chip) => chip.mode === requested)) {
        return requested;
      }
      return cfg.defaultMode;
    },
    [],
  );

  const [mode, setMode] = useState<DivergeMode>(() =>
    resolveEffectiveDivergeMode(focusedNode.kind, initialDivergeMode),
  );
  const [promptOpen, setPromptOpen] = useState(false);
  const [prompt, setPrompt] = useState('');
  const modeCapsule = useSlidingCapsule(mode);
  const [useDeepApi, setUseDeepApi] = useState(false);
  const [editLabel, setEditLabel] = useState(() => initialDraft().label);
  const [editNote, setEditNote] = useState(() => initialDraft().note);
  const [editLatex, setEditLatex] = useState(() => initialDraft().latex);
  const [editKind, setEditKind] = useState<CardKind>(() => initialDraft().kind);
  const [editTag, setEditTag] = useState(() => initialDraft().tag ?? '');
  const [editIcon, setEditIcon] = useState(() => initialDraft().icon ?? '');
  const [noteOpen, setNoteOpen] = useState(() => Boolean(initialDraft().note));
  const [kindPickerOpen, setKindPickerOpen] = useState(false);
  const [moreMenuOpen, setMoreMenuOpen] = useState(false);
  const [editComposing, setEditComposing] = useState(false);
  const [divergeComposing, setDivergeComposing] = useState(false);
  const [savingCard, setSavingCard] = useState(false);
  const [saveFeedback, setSaveFeedback] = useState<'idle' | 'saved' | 'empty' | 'invalid_formula'>('idle');
  const [parentFormulaEquiv, setParentFormulaEquiv] = useState<FormulaEquivalenceStatus | undefined>(undefined);
  const [splitPanelOpen, setSplitPanelOpen] = useState(false);
  const [aiReviewOpen, setAiReviewOpen] = useState(false);
  const [splitTitleDraft, setSplitTitleDraft] = useState(() => focusedNode.label.slice(0, 80));
  const [splitReplacePortal, setSplitReplacePortal] = useState(true);
  const [splittingSubtree, setSplittingSubtree] = useState(false);
  const [splitError, setSplitError] = useState('');

  const subtreeStats = useMemo(
    () => inspectSubtreeStats(graph, focusedNode.id, nodeReferences),
    [focusedNode.id, graph, nodeReferences],
  );
  const portalLinks = useMemo(
    () => extractBoardPortalLinks(focusedNode.note),
    [focusedNode.note],
  );

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const editLabelRef = useRef<HTMLTextAreaElement>(null);
  const moreMenuRef = useRef<HTMLDivElement>(null);
  const savedTimerRef = useRef<number | null>(null);
  const onUpdateNodeRef = useRef(onUpdateNode);
  onUpdateNodeRef.current = onUpdateNode;
  const prevNodeIdRef = useRef<string>(focusedNode.id);
  const prevStageRef = useRef<NodeStage>(focusedNode.stage ?? 'committed');
  const pendingSaveSyncRef = useRef<string | null>(null);

  const renderedForCurrentNode = prevNodeIdRef.current === focusedNode.id;
  const normalizedEditLatex = normalizeLatexInput(editLatex);
  const hasRawEditLatex = Boolean(editLatex.trim());
  const hasInvalidEditLatex = hasRawEditLatex && !normalizedEditLatex;
  const normalizedSavedLatex = normalizeLatexInput(focusedNode.latex ?? '');
  const normalizedEditTag = cleanCardTag(editTag);
  const normalizedSavedTag = cleanCardTag(focusedNode.tag);
  const normalizedEditIcon = cleanCardIcon(editIcon);
  const normalizedSavedIcon = cleanCardIcon(focusedNode.icon);
  const isDirty =
    renderedForCurrentNode &&
    (editLabel.trim() !== focusedNode.label.trim() ||
      editNote.trim() !== (focusedNode.note ?? '').trim() ||
      hasInvalidEditLatex ||
      normalizedEditLatex !== normalizedSavedLatex ||
      normalizedEditTag !== normalizedSavedTag ||
      normalizedEditIcon !== normalizedSavedIcon ||
      (!kindLocked && editKind !== focusedNode.kind));

  const draftRef = useRef<{
    nodeId: string;
    stage: NodeStage;
    kindLocked: boolean;
    label: string;
    note: string;
    latex: string;
    kind: CardKind;
    tag: string;
    icon: string;
    dirty: boolean;
  }>({
    nodeId: focusedNode.id,
    stage: focusedNode.stage ?? 'committed',
    kindLocked,
    label: editLabel,
    note: editNote,
    latex: editLatex,
    kind: editKind,
    tag: editTag,
    icon: editIcon,
    dirty: isDirty,
  });
  // 切换卡片的过渡渲染帧严禁把上一张卡的本地草稿误写到新卡 nodeId 上；
  // 保存落盘等待新 focusedNode 同步期间也不得用旧本地状态把 dirty 覆写回 true。
  if (renderedForCurrentNode && pendingSaveSyncRef.current !== focusedNode.id) {
    draftRef.current = {
      nodeId: focusedNode.id,
      stage: focusedNode.stage ?? 'committed',
      kindLocked,
      label: editLabel,
      note: editNote,
      latex: editLatex,
      kind: editKind,
      tag: editTag,
      icon: editIcon,
      dirty: isDirty,
    };
  }

  const flushDraftOnLeave = useCallback(() => {
    const snap = draftRef.current;
    if (!snap.dirty) {
      if (snap.stage === 'candidate') {
        draftsMapRef.current.delete(snap.nodeId);
      }
      return;
    }
    if (snap.stage === 'candidate') {
      draftsMapRef.current.set(snap.nodeId, {
        label: snap.label,
        note: snap.note,
        latex: snap.latex,
        kind: snap.kind,
        tag: snap.tag,
        icon: snap.icon,
      });
      return;
    }
    const cleanLabel = snap.label.trim();
    if (!cleanLabel || !onUpdateNodeRef.current) return;
    const cleanedLatex = normalizeLatexInput(snap.latex);
    const hasInvalidNonEmptyLatex = Boolean(snap.latex.trim()) && !cleanedLatex;
    snap.dirty = false;
    void onUpdateNodeRef.current({
      nodeId: snap.nodeId,
      label: cleanLabel,
      note: snap.note,
      latex: hasInvalidNonEmptyLatex ? undefined : (cleanedLatex || null),
      kind: snap.kindLocked ? undefined : snap.kind,
      tag: cleanCardTag(snap.tag) || null,
      icon: cleanCardIcon(snap.icon) || null,
    });
  }, []);

  // 组件卸载（如点击外部或切换到自由写）时自动保存已确认卡的未保存改动，或暂存候选卡草稿
  useEffect(() => {
    return () => {
      if (savedTimerRef.current !== null) {
        window.clearTimeout(savedTimerRef.current);
      }
      flushDraftOnLeave();
    };
  }, [flushDraftOnLeave]);

  // 切换聚焦卡片或外部节点内容/阶段变化时同步编辑区状态
  useEffect(() => {
    const nextStage: NodeStage = focusedNode.stage ?? 'committed';
    const nodeChanged = prevNodeIdRef.current !== focusedNode.id;
    const stagePromoted =
      prevNodeIdRef.current === focusedNode.id &&
      prevStageRef.current === 'candidate' &&
      nextStage === 'committed';

    if (nodeChanged) {
      flushDraftOnLeave();
      pendingSaveSyncRef.current = null;
      prevNodeIdRef.current = focusedNode.id;
      prevStageRef.current = nextStage;
      const savedDraft = nextStage === 'candidate' ? draftsMapRef.current.get(focusedNode.id) : undefined;
      const nextLabel = savedDraft ? savedDraft.label : focusedNode.label;
      const nextNote = savedDraft ? savedDraft.note : (focusedNode.note ?? '');
      const nextLatex = savedDraft ? savedDraft.latex : (focusedNode.latex ?? '');
      const nextKind = savedDraft ? savedDraft.kind : focusedNode.kind;
      const nextTag = savedDraft ? (savedDraft.tag ?? '') : (focusedNode.tag ?? '');
      const nextIcon = savedDraft ? (savedDraft.icon ?? '') : (focusedNode.icon ?? '');
      const nextKindLocked = focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question';
      draftRef.current = {
        nodeId: focusedNode.id,
        stage: nextStage,
        kindLocked: nextKindLocked,
        label: nextLabel,
        note: nextNote,
        latex: nextLatex,
        kind: nextKind,
        tag: nextTag,
        icon: nextIcon,
        dirty:
          nextLabel.trim() !== focusedNode.label.trim() ||
          nextNote.trim() !== (focusedNode.note ?? '').trim() ||
          normalizeLatexInput(nextLatex) !== normalizeLatexInput(focusedNode.latex ?? '') ||
          cleanCardTag(nextTag) !== cleanCardTag(focusedNode.tag) ||
          cleanCardIcon(nextIcon) !== cleanCardIcon(focusedNode.icon) ||
          (!nextKindLocked && nextKind !== focusedNode.kind),
      };
      setEditLabel(nextLabel);
      setEditNote(nextNote);
      setEditLatex(nextLatex);
      setEditKind(nextKind);
      setEditTag(nextTag);
      setEditIcon(nextIcon);
      setNoteOpen(Boolean(nextNote));
      setKindPickerOpen(false);
      setMoreMenuOpen(false);
      setPromptOpen(false);
      setSplitPanelOpen(false);
      setAiReviewOpen(false);
      setSplitTitleDraft(focusedNode.label.slice(0, 80));
      setSplitReplacePortal(true);
      setSplitError('');
      setSaveFeedback('idle');
      setMode(resolveEffectiveDivergeMode(focusedNode.kind, initialDivergeMode));
      return;
    }

    if (stagePromoted) {
      pendingSaveSyncRef.current = null;
      prevStageRef.current = nextStage;
      draftsMapRef.current.delete(focusedNode.id);
      draftRef.current = {
        nodeId: focusedNode.id,
        stage: nextStage,
        kindLocked: focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question',
        label: focusedNode.label,
        note: focusedNode.note ?? '',
        latex: focusedNode.latex ?? '',
        kind: focusedNode.kind,
        tag: focusedNode.tag ?? '',
        icon: focusedNode.icon ?? '',
        dirty: false,
      };
      setEditLabel(focusedNode.label);
      setEditNote(focusedNode.note ?? '');
      setEditLatex(focusedNode.latex ?? '');
      setEditKind(focusedNode.kind);
      setEditTag(focusedNode.tag ?? '');
      setEditIcon(focusedNode.icon ?? '');
      setNoteOpen(Boolean(focusedNode.note));
      setSaveFeedback('idle');
      return;
    }

    const justSaved = pendingSaveSyncRef.current === focusedNode.id;
    prevStageRef.current = nextStage;
    if (justSaved || !draftRef.current.dirty) {
      pendingSaveSyncRef.current = null;
      draftRef.current = {
        nodeId: focusedNode.id,
        stage: nextStage,
        kindLocked: focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question',
        label: focusedNode.label,
        note: focusedNode.note ?? '',
        latex: focusedNode.latex ?? '',
        kind: focusedNode.kind,
        tag: focusedNode.tag ?? '',
        icon: focusedNode.icon ?? '',
        dirty: false,
      };
      setEditLabel(focusedNode.label);
      setEditNote(focusedNode.note ?? '');
      setEditLatex(focusedNode.latex ?? '');
      setEditKind(focusedNode.kind);
      setEditTag(focusedNode.tag ?? '');
      setEditIcon(focusedNode.icon ?? '');
      if (justSaved) {
        setKindPickerOpen(false);
      }
      if (focusedNode.note) setNoteOpen(true);
    }
  }, [
    focusedNode.id,
    focusedNode.kind,
    focusedNode.tag,
    focusedNode.icon,
    focusedNode.label,
    focusedNode.note,
    focusedNode.latex,
    focusedNode.stage,
    flushDraftOnLeave,
    initialDivergeMode,
    resolveEffectiveDivergeMode,
  ]);

  // 从节点轮盘子扇区发起局部发散时，同步切换左侧发散模式胶囊（含当前已聚焦同一节点时）
  useEffect(() => {
    if (!initialDivergeMode) return;
    setMode(resolveEffectiveDivergeMode(focusedNode.kind, initialDivergeMode));
  }, [initialDivergeMode, focusNonce, focusedNode.kind, resolveEffectiveDivergeMode]);

  // 点击外部或按 Esc 收起「更多卡片操作」弹层
  useEffect(() => {
    if (!moreMenuOpen) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && moreMenuRef.current?.contains(target)) return;
      setMoreMenuOpen(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        setMoreMenuOpen(false);
      }
    };
    window.addEventListener('pointerdown', handlePointerDown);
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDown);
      window.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [moreMenuOpen]);

  // 按入口来源精准聚焦：双击/快捷编辑聚焦上方编辑框；发散输入框默认折叠不抢焦点，展开后自动聚焦
  useEffect(() => {
    if (focusTarget === 'none') return;
    const raf = requestAnimationFrame(() => {
      if (focusTarget === 'edit' && onUpdateNodeRef.current) {
        const el = editLabelRef.current;
        if (el) {
          el.focus();
          const len = el.value.length;
          el.setSelectionRange(len, len);
        }
        return;
      }
      if (promptOpen) {
        inputRef.current?.focus();
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [focusedNode.id, focusTarget, focusNonce, promptOpen]);

  const handleSelectModeChip = useCallback(
    (nextMode: DivergeMode) => {
      playUiSound('pill');
      if (!promptOpen) {
        setMode(nextMode);
        setPromptOpen(true);
        requestAnimationFrame(() => {
          inputRef.current?.focus();
        });
        return;
      }
      if (nextMode === mode) {
        setPromptOpen(false);
        return;
      }
      setMode(nextMode);
      requestAnimationFrame(() => {
        inputRef.current?.focus();
      });
    },
    [mode, promptOpen],
  );

  const handleExit = useCallback(() => {
    flushDraftOnLeave();
    onExitFocus();
  }, [flushDraftOnLeave, onExitFocus]);

  const handleSelectCrumb = useCallback(
    (nodeId: string) => {
      if (nodeId !== focusedNode.id) {
        flushDraftOnLeave();
      }
      onSelectFocusNode(nodeId);
    },
    [focusedNode.id, flushDraftOnLeave, onSelectFocusNode],
  );

  const handleSaveCard = useCallback(async () => {
    if (!onUpdateNode || savingCard) return;
    if (hasInvalidEditLatex) {
      setSaveFeedback('invalid_formula');
      return;
    }
    const cleanLabel = editLabel.trim();
    if (!cleanLabel) {
      setSaveFeedback('empty');
      editLabelRef.current?.focus();
      return;
    }
    draftRef.current.dirty = false;
    draftsMapRef.current.delete(focusedNode.id);
    pendingSaveSyncRef.current = focusedNode.id;
    setSavingCard(true);
    setSaveFeedback('idle');
    try {
      const result = await onUpdateNode({
        nodeId: focusedNode.id,
        label: cleanLabel,
        note: editNote,
        latex: normalizedEditLatex || null,
        kind: kindLocked ? undefined : editKind,
        tag: cleanCardTag(editTag) || null,
        icon: cleanCardIcon(editIcon) || null,
        adoptIfCandidate: isCandidate,
      });
      if (result && !result.updated) {
        pendingSaveSyncRef.current = null;
      }
      if (!isCandidate) {
        setSaveFeedback('saved');
        if (savedTimerRef.current !== null) {
          window.clearTimeout(savedTimerRef.current);
        }
        savedTimerRef.current = window.setTimeout(() => {
          setSaveFeedback('idle');
          savedTimerRef.current = null;
        }, 1600);
      }
    } catch (err) {
      pendingSaveSyncRef.current = null;
      throw err;
    } finally {
      setSavingCard(false);
    }
  }, [onUpdateNode, savingCard, hasInvalidEditLatex, editLabel, editNote, normalizedEditLatex, editKind, editTag, editIcon, kindLocked, isCandidate, focusedNode.id]);

  const handleRevertCard = useCallback(() => {
    pendingSaveSyncRef.current = null;
    draftsMapRef.current.delete(focusedNode.id);
    draftRef.current.dirty = false;
    setEditLabel(focusedNode.label);
    setEditNote(focusedNode.note ?? '');
    setEditLatex(focusedNode.latex ?? '');
    setEditKind(focusedNode.kind);
    setEditTag(focusedNode.tag ?? '');
    setEditIcon(focusedNode.icon ?? '');
    setNoteOpen(Boolean(focusedNode.note));
    setSaveFeedback('idle');
  }, [focusedNode.id, focusedNode.label, focusedNode.note, focusedNode.latex, focusedNode.kind, focusedNode.tag, focusedNode.icon]);

  // 计算根 → 当前聚焦节点的祖先路径
  const ancestorPath = useMemo(() => {
    const byId = new Map(graph.nodes.map((n) => [n.id, n]));
    const chain: ThinkingNode[] = [];
    const seen = new Set<string>();
    let cursor: ThinkingNode | undefined = focusedNode;
    while (cursor && !seen.has(cursor.id) && chain.length < 6) {
      seen.add(cursor.id);
      chain.push(cursor);
      cursor = cursor.parent_id ? byId.get(cursor.parent_id) : undefined;
    }
    chain.reverse();
    return chain;
  }, [graph.nodes, focusedNode]);

  // 收集当前节点及祖先路径上继承挂载的全部文献
  const inheritedRefs = useMemo(() => {
    const pathSet = new Set(ancestorPath.map((n) => n.id));
    const dedup = new Map<string, NodeReferenceItem>();
    for (const ref of nodeReferences) {
      if (pathSet.has(ref.node_id) && !dedup.has(ref.doc_id)) {
        dedup.set(ref.doc_id, ref);
      }
    }
    return Array.from(dedup.values());
  }, [ancestorPath, nodeReferences]);

  // 统计当前焦点下尚未采纳的候选子节点
  const pendingCandidates = useMemo(
    () =>
      graph.nodes.filter(
        (n) => n.parent_id === focusedNode.id && n.stage === 'candidate',
      ),
    [graph.nodes, focusedNode.id],
  );

  // 若当前聚焦的是含 >= 2 个已确认个人 option 的 issue（或其下属 option），展示轻量 IBIS 拍板倾向条
  const weighableContext = useMemo(
    () => findWeighableIssueContext(graph, focusedNode),
    [graph, focusedNode],
  );

  // 若当前卡片及父节点均含 latex 公式，异步比对两者代数等价性（仅此时按需加载 Compute Engine）
  const parentFormulaNode = useMemo(() => {
    if (!focusedNode.parent_id) return null;
    const parent = graph.nodes.find((n) => n.id === focusedNode.parent_id);
    if (!parent || !parent.latex?.trim()) return null;
    return parent;
  }, [graph.nodes, focusedNode.parent_id]);

  useEffect(() => {
    const curLatex = normalizeLatexInput(editLatex);
    const parentLatex = parentFormulaNode?.latex?.trim() ?? '';
    if (!curLatex || !parentLatex) {
      setParentFormulaEquiv(undefined);
      return;
    }
    let cancelled = false;
    checkFormulaEquivalence(parentLatex, curLatex)
      .then((status) => {
        if (!cancelled) setParentFormulaEquiv(status);
      })
      .catch(() => {
        if (!cancelled) setParentFormulaEquiv(undefined);
      });
    return () => {
      cancelled = true;
    };
  }, [editLatex, parentFormulaNode?.latex]);

  const handleRunDiverge = async (autoCommit: boolean) => {
    if (diverging) return;
    const clean = prompt.trim();
    if (autoCommit && !clean) return;
    // 若当前已确认卡片在上方编辑区有未保存改动，先静默落盘，确保 AI 发散读取最新内容
    if (!isCandidate && isDirty && editLabel.trim() && onUpdateNode) {
      await handleSaveCard();
    }
    const effectiveMode: DivergeMode = autoCommit ? 'free_prompt' : mode;
    const tier: EngineTier = useDeepApi ? 'deep_api' : 'local';
    await onDiverge({
      targetNodeId: focusedNode.id,
      mode: effectiveMode,
      userPrompt: clean,
      engineTier: tier,
      autoCommit,
    });
    if (autoCommit) {
      setPrompt('');
    }
  };

  const meta = getCardDisplayMeta(focusedNode);
  const activeKind: CardKind = kindLocked ? focusedNode.kind : editKind;
  const activeMeta = getCardMeta(activeKind);
  const activeKindShortLabel =
    normalizedEditTag ||
    EDITABLE_CARD_KINDS.find((item) => item.kind === activeKind)?.label ||
    activeMeta.badge;
  const parentPath = useMemo(() => ancestorPath.slice(0, -1), [ancestorPath]);
  const primaryDocId =
    (focusedNode.evidence?.source_type === 'inbox_doc' ? focusedNode.evidence.source_id : undefined) ??
    focusedNode.ref_doc_ids?.[0] ??
    inheritedRefs[0]?.doc_id;
  const isFocusedOptionPreferred = Boolean(weighedOptionNodeIds?.has(focusedNode.id));
  const showSingleOptionPreferBtn =
    focusedNode.kind === 'option' &&
    Boolean(onPreferOption) &&
    isPersonalEligibleNode(focusedNode) &&
    !weighableContext;
  const showInsertToBodyBtn = Boolean(
    onInsertNodeToBody && isPersonalEligibleNode(focusedNode),
  );
  const hasUtilityAction = Boolean(
    showInsertToBodyBtn ||
      (showSingleOptionPreferBtn && onPreferOption) ||
      (focusedNode.kind === 'source' && primaryDocId),
  );
  const showSaveActions = Boolean(onUpdateNode && (isDirty || isCandidate));
  const hasPromptText = prompt.trim().length > 0;
  const isCloudPrimary =
    capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false;
  const deepSwitchTitle = capabilities.deep_api_configured
    ? useDeepApi
      ? `当前已开启外部广域大模型 API（${capabilities.deep_model ?? '已配置'}），点击切回默认引擎`
      : `默认使用${isCloudPrimary ? '云端主模型' : '本地极速引擎'}；点击开启外部广域大模型 API（${capabilities.deep_model ?? '已配置'}）`
    : isCloudPrimary
      ? useDeepApi
        ? '当前已开启云端深度思考档位（high），点击切回常规档位'
        : '当前默认使用云端主模型；点击开启深度思考档位（high）'
      : useDeepApi
        ? '当前已开启本地深度思考档位（high），点击切回极速档位'
        : '当前默认使用本地极速引擎；点击开启深度思考档位（high）';

  const handleDismissOrExit = useCallback(() => {
    if (moreMenuOpen) {
      setMoreMenuOpen(false);
      return;
    }
    if (kindPickerOpen) {
      setKindPickerOpen(false);
      return;
    }
    if (promptOpen) {
      setPromptOpen(false);
      return;
    }
    handleExit();
  }, [moreMenuOpen, kindPickerOpen, promptOpen, handleExit]);

  return (
    <div className="tg-focus-panel" aria-label="节点局部聚焦发散面板">
      {/* 第 1 层：精简父路径导航（仅展示祖先链，避免重复当前卡片标题） */}
      <div className="tg-focus-header">
        <div className="tg-focus-nav">
          <button
            type="button"
            className={`tg-focus-back-btn${parentPath.length === 0 ? ' is-labeled' : ''}`}
            aria-label="返回自由写"
            title="退出节点聚焦，回到自由全局输入（Esc）"
            onClick={handleExit}
          >
            <span className="tg-focus-back-arrow" aria-hidden="true">←</span>
            {parentPath.length === 0 ? <span>返回自由写</span> : null}
          </button>
          {parentPath.length > 0 ? (
            <div className="tg-focus-breadcrumb" aria-label="思维路径面包屑">
              {parentPath.map((item, idx) => {
                const isDirectParent = idx === parentPath.length - 1;
                return (
                  <span key={item.id} className="tg-focus-crumb-wrap">
                    {idx > 0 ? <span className="tg-focus-sep" aria-hidden="true">/</span> : null}
                    <button
                      type="button"
                      className={`tg-focus-crumb${isDirectParent ? ' is-parent' : ''}`}
                      title={`切换到父卡片：${item.label}`}
                      onClick={() => handleSelectCrumb(item.id)}
                    >
                      {item.label}
                    </button>
                  </span>
                );
              })}
            </div>
          ) : null}
        </div>
        {isExternalReferenceNode(focusedNode) || (useDeepApi && capabilities.deep_api_configured) ? (
          <div className="tg-focus-header-right">
            {isExternalReferenceNode(focusedNode) ? (
              <span
                className="tg-external-fence-chip"
                title="外部资料参考节点，未经本人转化不计入个人判断模型"
              >
                外部参考
              </span>
            ) : null}
            {useDeepApi && capabilities.deep_api_configured ? (
              <span
                className="ps-badge ps-badge--issue"
                title={`已启用广域深推模型（结果仅作外部参考）：${capabilities.deep_model ?? '外部 API'}`}
              >
                广域深推 · 外部参考
              </span>
            ) : null}
          </div>
        ) : null}
      </div>

      {portalLinks.length > 0 && onNavigateBoardPortal ? (
        <div className="tg-focus-portal-banner" data-testid="tg-focus-portal-banner">
          <span className="tg-focus-portal-kicker">跨画板双向传送门</span>
          <div className="tg-focus-portal-actions">
            {portalLinks.map((portal) => (
              <button
                key={portal.route}
                type="button"
                className={`tg-board-portal-pill tg-board-portal-pill--${portal.direction}`}
                data-testid={`tg-focus-portal-${portal.direction}`}
                onClick={() => onNavigateBoardPortal(portal.route)}
              >
                <span aria-hidden="true">{portal.direction === 'to_child' ? '→' : '↖'}</span>
                <span>{portal.label}</span>
              </button>
            ))}
          </div>
        </div>
      ) : null}

      {weighableContext && onCaptureIbisWeighing ? (
        <IbisWeighingStrip
          context={weighableContext}
          savedSelection={weighedIssueSelections?.[weighableContext.issueNode.id]}
          onCapture={onCaptureIbisWeighing}
          onAuthorize={onAuthorizeIbisWeighing}
          reducedMotion={reducedMotion}
          compact
        />
      ) : null}

      {/* 第 2 层：当前语义卡片轻量直编区（类型徽章点击展开、备注/文献/保存条均按需披露） */}
      <section
        className={`tg-focus-card-editor${isCandidate ? ' is-candidate' : ''}`}
        aria-label="编辑当前卡片内容"
        onKeyDown={(e) => {
          if (isImeKeyEvent(e, { composing: editComposing })) return;
          if (e.key === 'Escape') {
            e.preventDefault();
            e.stopPropagation();
            handleDismissOrExit();
            return;
          }
          // 只接管 ⌘S；⌘⇧S 留给全局「打点」（保存检查点）
          if (onUpdateNode && isPrimaryModifierKey(e) && !e.shiftKey && e.key.toLowerCase() === 's') {
            e.preventDefault();
            e.stopPropagation();
            void handleSaveCard();
          }
        }}
      >
        <div className="tg-focus-card-toolbar">
          <div className="tg-focus-card-toolbar-left">
            {onUpdateNode && !kindLocked ? (
              <button
                type="button"
                className={`tg-focus-kind-trigger${kindPickerOpen ? ' is-open' : ''}`}
                aria-label={`切换卡片类型（当前：${activeKindShortLabel}）`}
                aria-expanded={kindPickerOpen}
                style={{ '--chip-accent': activeMeta.accentVar } as CSSProperties}
                title="点击切换卡片语义类型"
                onClick={() => setKindPickerOpen((prev) => !prev)}
              >
                <span className="tg-focus-kind-swatch" aria-hidden="true" />
                <span>{activeKindShortLabel}</span>
                <span className="tg-focus-kind-chevron" aria-hidden="true">
                  {kindPickerOpen ? '▴' : '▾'}
                </span>
              </button>
            ) : (
              <span
                className="tg-focus-kind-locked"
                style={{ '--chip-accent': meta.accentVar } as CSSProperties}
                title={kindLocked ? '当前类型已锁定' : undefined}
              >
                <span className="tg-focus-kind-swatch" aria-hidden="true" />
                <span>{kindLocked ? meta.badge : activeKindShortLabel}</span>
              </span>
            )}
            {isCandidate ? (
              <span className="tg-focus-candidate-tag">待确认候选</span>
            ) : null}
            {saveFeedback === 'saved' ? (
              <span className="tg-focus-saved-tag" role="status">已保存</span>
            ) : saveFeedback === 'empty' ? (
              <span className="tg-focus-error-tag" role="alert">内容不能为空</span>
            ) : saveFeedback === 'invalid_formula' ? (
              <span className="tg-focus-error-tag" role="alert">公式语法不完整</span>
            ) : null}
          </div>

          <div className="tg-focus-card-toolbar-right">
            {onUpdateNode ? (
              <button
                type="button"
                className={`tg-focus-ghost-btn${noteOpen || editNote.trim() ? ' is-active' : ''}`}
                aria-expanded={noteOpen}
                onClick={() => setNoteOpen((prev) => !prev)}
              >
                {noteOpen ? '收起备注' : editNote.trim() ? '备注' : '+ 备注'}
              </button>
            ) : null}
            {onAskNode ? (
              <button
                type="button"
                className="tg-focus-ghost-btn"
                aria-label="围绕此卡片提问"
                title="围绕这张卡片结合全文向 AI 提问（纯对话，不修改卡片内容）"
                onClick={() => onAskNode(focusedNode)}
              >
                提问
              </button>
            ) : null}
            <button
              type="button"
              className="tg-focus-ghost-btn"
              aria-label="+ 挂载参考文献"
              title="挂载本地文档、粘贴摘录或收件箱文献"
              onClick={() => onAttachReference(focusedNode)}
            >
              + 文献
            </button>
            {onSplitSubtree && !isCandidate && focusedNode.kind !== 'ghost_question' ? (
              <button
                type="button"
                className={`tg-focus-ghost-btn${splitPanelOpen ? ' is-active' : ''}`}
                data-testid="tg-open-split-subtree-btn"
                aria-expanded={splitPanelOpen}
                title="将当前节点及其子孙分支模块化拆分为独立专题子画板，并可在原画板折叠为单张穿梭传送门卡"
                onClick={() => {
                  setSplitPanelOpen((prev) => {
                    const next = !prev;
                    if (next) {
                      setSplitTitleDraft(focusedNode.label.slice(0, 80));
                      setSplitReplacePortal(true);
                      setSplitError('');
                    }
                    return next;
                  });
                }}
              >
                拆分子板{subtreeStats.descendantCount > 0 ? ` (${subtreeStats.nodeCount})` : ''}
              </button>
            ) : null}
            {hasUtilityAction ? (
              <div ref={moreMenuRef} className="tg-focus-more-wrap">
                <button
                  type="button"
                  className={`tg-focus-ghost-btn tg-focus-more-trigger${moreMenuOpen || isFocusedOptionPreferred ? ' is-active' : ''}`}
                  aria-label="更多卡片操作"
                  aria-haspopup="menu"
                  aria-expanded={moreMenuOpen}
                  title="更多卡片操作"
                  onClick={() => setMoreMenuOpen((prev) => !prev)}
                >
                  ⋯
                </button>
                {moreMenuOpen ? (
                  <div
                    className="tg-focus-more-popover"
                    role="menu"
                    aria-label="更多卡片操作菜单"
                  >
                    {showInsertToBodyBtn && onInsertNodeToBody ? (
                      <button
                        type="button"
                        role="menuitem"
                        className="tg-focus-more-item"
                        title="将该卡片按语义格式写入日记草稿（支持一键撤销）"
                        onClick={() => {
                          setMoreMenuOpen(false);
                          onInsertNodeToBody(focusedNode);
                        }}
                      >
                        插入草稿
                      </button>
                    ) : null}
                    {showSingleOptionPreferBtn && onPreferOption ? (
                      <button
                        type="button"
                        role="menuitem"
                        className={`tg-focus-more-item${isFocusedOptionPreferred ? ' is-active' : ''}`}
                        title="将该备选方案标记为当前倾向"
                        onClick={() => {
                          setMoreMenuOpen(false);
                          onPreferOption(focusedNode);
                        }}
                      >
                        {isFocusedOptionPreferred ? '★ 取消方案倾向' : '★ 设为倾向'}
                      </button>
                    ) : null}
                    {focusedNode.kind === 'source' && primaryDocId ? (
                      <button
                        type="button"
                        role="menuitem"
                        className="tg-focus-more-item"
                        title="打开侧边阅读器阅读文献原文并支持划词深挖"
                        onClick={() => {
                          setMoreMenuOpen(false);
                          onOpenReference(primaryDocId);
                        }}
                      >
                        阅读原文
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        </div>

        {splitPanelOpen && onSplitSubtree ? (
          <div className="tg-split-subtree-panel" data-testid="tg-split-subtree-panel">
            <div className="tg-split-subtree-head">
              <strong>拆分当前分支为独立专题子画板</strong>
              <span className="tg-split-subtree-stats" data-testid="tg-split-subtree-stats">
                收纳 {subtreeStats.nodeCount} 张卡片（子孙 {subtreeStats.descendantCount} 张） ·{' '}
                {subtreeStats.edgeCount} 条推演连线
                {subtreeStats.formulaCount > 0 ? ` · ${subtreeStats.formulaCount} 条公式` : ''}
                {subtreeStats.refDocCount > 0 ? ` · ${subtreeStats.refDocCount} 篇文献` : ''}
              </span>
            </div>
            <div className="tg-split-subtree-field">
              <label htmlFor="tg-split-title-input">新专题子画板标题</label>
              <input
                id="tg-split-title-input"
                type="text"
                className="tg-split-title-input"
                data-testid="tg-split-subtree-title-input"
                maxLength={120}
                value={splitTitleDraft}
                onCompositionStart={() => setEditComposing(true)}
                onCompositionEnd={() => setEditComposing(false)}
                onChange={(e) => setSplitTitleDraft(e.target.value)}
                placeholder="输入独立专题子画板标题…"
              />
            </div>
            <label className="tg-split-portal-toggle">
              <input
                type="checkbox"
                data-testid="tg-split-replace-portal-checkbox"
                checked={splitReplacePortal}
                onChange={(e) => setSplitReplacePortal(e.target.checked)}
              />
              <span>
                在原画板折叠为<strong>双向穿梭传送门卡</strong>
                {subtreeStats.descendantCount > 0
                  ? `（当场为原画板瘦身 ${subtreeStats.descendantCount} 张子孙卡）`
                  : '（保留一键跳转子画板入口）'}
              </span>
            </label>
            {splitError ? (
              <div className="tg-split-error" role="alert">
                {splitError}
              </div>
            ) : null}
            <div className="tg-split-subtree-actions">
              <button
                type="button"
                className="tg-focus-ghost-btn"
                disabled={splittingSubtree}
                onClick={() => setSplitPanelOpen(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="tg-focus-ghost-btn"
                data-testid="tg-split-and-stay-btn"
                disabled={splittingSubtree}
                onClick={() => {
                  setSplittingSubtree(true);
                  setSplitError('');
                  void onSplitSubtree({
                    rootNodeId: focusedNode.id,
                    title: splitTitleDraft.trim() || focusedNode.label.slice(0, 80),
                    replaceWithPortal: splitReplacePortal,
                    enterAfterSplit: false,
                  })
                    .then(() => {
                      setSplitPanelOpen(false);
                    })
                    .catch((err: unknown) => {
                      setSplitError(err instanceof Error ? err.message : '拆分子画板失败');
                    })
                    .finally(() => {
                      setSplittingSubtree(false);
                    });
                }}
              >
                拆分并留在本板
              </button>
              <button
                type="button"
                className="tg-split-primary-btn"
                data-testid="tg-split-and-enter-btn"
                disabled={splittingSubtree}
                onClick={() => {
                  setSplittingSubtree(true);
                  setSplitError('');
                  void onSplitSubtree({
                    rootNodeId: focusedNode.id,
                    title: splitTitleDraft.trim() || focusedNode.label.slice(0, 80),
                    replaceWithPortal: splitReplacePortal,
                    enterAfterSplit: true,
                  })
                    .then(() => {
                      setSplitPanelOpen(false);
                    })
                    .catch((err: unknown) => {
                      setSplitError(err instanceof Error ? err.message : '拆分子画板失败');
                    })
                    .finally(() => {
                      setSplittingSubtree(false);
                    });
                }}
              >
                {splittingSubtree ? '拆分中…' : '拆分并进入子画板 ↗'}
              </button>
            </div>
          </div>
        ) : null}

        {onUpdateNode && !kindLocked && kindPickerOpen ? (
          <div className="tg-focus-kind-popover-panel">
            <div className="tg-focus-kind-row" role="radiogroup" aria-label="卡片类型">
              {EDITABLE_CARD_KINDS.map((opt) => {
                const active = editKind === opt.kind;
                return (
                  <button
                    key={opt.kind}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    className={`tg-focus-kind-chip${active ? ' is-active' : ''}`}
                    style={active ? ({ '--chip-accent': getCardMeta(opt.kind).accentVar } as CSSProperties) : undefined}
                    onClick={() => {
                      if (opt.kind !== editKind) {
                        if (editTag === (focusedNode.tag ?? '')) {
                          setEditTag('');
                        }
                        if (editIcon === (focusedNode.icon ?? '')) {
                          setEditIcon('');
                        }
                      }
                      pendingSaveSyncRef.current = null;
                      setEditKind(opt.kind);
                      setSaveFeedback('idle');
                    }}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
            <div className="tg-focus-custom-tag-row">
              <input
                type="text"
                className="tg-focus-icon-input"
                aria-label="自定义卡片图标"
                maxLength={MAX_ICON_INPUT_UTF16_LENGTH}
                value={editIcon}
                placeholder={activeMeta.icon}
                title="输入单个 Emoji 或学科符号（留空回退默认图标）"
                onChange={(e) => {
                  pendingSaveSyncRef.current = null;
                  setEditIcon(e.target.value);
                  if (saveFeedback !== 'idle') setSaveFeedback('idle');
                }}
                onCompositionStart={() => setEditComposing(true)}
                onCompositionEnd={() => setEditComposing(false)}
              />
              <input
                type="text"
                className="tg-focus-tag-input"
                aria-label="自定义主题标签"
                maxLength={MAX_TAG_LENGTH}
                value={editTag}
                placeholder={`主题标签（默认：${activeMeta.badge}）`}
                onChange={(e) => {
                  pendingSaveSyncRef.current = null;
                  setEditTag(e.target.value);
                  if (saveFeedback !== 'idle') setSaveFeedback('idle');
                }}
                onCompositionStart={() => setEditComposing(true)}
                onCompositionEnd={() => setEditComposing(false)}
              />
              {editTag.trim() || editIcon.trim() ? (
                <button
                  type="button"
                  className="tg-focus-tag-reset"
                  title="清空自定义图标与标签，恢复默认徽标"
                  onClick={() => {
                    pendingSaveSyncRef.current = null;
                    setEditIcon('');
                    setEditTag('');
                    if (saveFeedback !== 'idle') setSaveFeedback('idle');
                  }}
                >
                  默认
                </button>
              ) : null}
            </div>
          </div>
        ) : null}

        {onUpdateNode ? (
          <textarea
            ref={editLabelRef}
            className="tg-focus-card-textarea"
            aria-label="当前卡片内容"
            rows={2}
            maxLength={240}
            value={editLabel}
            placeholder={activeKind === 'formula' ? '输入公式短标题（如「缩放点积注意力」）…' : '输入卡片核心内容…'}
            onChange={(e) => {
              pendingSaveSyncRef.current = null;
              setEditLabel(e.target.value);
              if (saveFeedback !== 'idle') setSaveFeedback('idle');
            }}
            onCompositionStart={() => setEditComposing(true)}
            onCompositionEnd={() => setEditComposing(false)}
          />
        ) : (
          <p className="tg-focus-card-readonly">{focusedNode.label}</p>
        )}

        {onUpdateNode && (activeKind === 'formula' || Boolean(editLatex.trim()) || Boolean(focusedNode.latex?.trim())) ? (
          <>
            <FormulaFieldEditor
              value={editLatex}
              disabled={savingCard}
              onChange={(next) => {
                pendingSaveSyncRef.current = null;
                setEditLatex(next);
                if (saveFeedback !== 'idle') setSaveFeedback('idle');
              }}
              onSaveShortcut={() => void handleSaveCard()}
              onComposingChange={setEditComposing}
            />
            {hasInvalidEditLatex ? (
              <p className="tg-focus-formula-error-hint" role="alert">
                公式语法不完整，暂无法保存；请修正后重试或清空转为「事实」卡片
              </p>
            ) : !kindLocked &&
              focusedNode.kind === 'formula' &&
              Boolean(normalizedSavedLatex) &&
              !hasRawEditLatex &&
              activeKind === 'formula' ? (
              <p className="tg-focus-formula-downgrade-hint" role="status">
                公式已清空，保存后将自动转为「事实」卡片
              </p>
            ) : null}
          </>
        ) : null}

        {editLatex.trim() || focusedNode.latex?.trim() ? (
          <FormulaComputePanel
            latex={onUpdateNode ? editLatex : (focusedNode.latex ?? '')}
            parentEquivalence={parentFormulaEquiv}
            parentFormulaLabel={parentFormulaNode?.label}
            onDeriveChildFormula={
              onDeriveChildFormula
                ? async (opts) => {
                    if (!isCandidate && isDirty && editLabel.trim() && onUpdateNode) {
                      await handleSaveCard();
                    }
                    await onDeriveChildFormula({
                      parentNodeId: focusedNode.id,
                      ...opts,
                    });
                  }
                : undefined
            }
          />
        ) : null}

        {onUpdateNode && noteOpen ? (
          <textarea
            className="tg-focus-card-note-input"
            aria-label="当前卡片备注"
            rows={2}
            maxLength={400}
            value={editNote}
            placeholder="补充说明或出处备注（留空保存可清空备注）…"
            onChange={(e) => {
              pendingSaveSyncRef.current = null;
              setEditNote(e.target.value);
              if (saveFeedback === 'saved') setSaveFeedback('idle');
            }}
            onCompositionStart={() => setEditComposing(true)}
            onCompositionEnd={() => setEditComposing(false)}
          />
        ) : null}

        {inheritedRefs.length > 0 ? (
          <div className="tg-focus-ref-strip" aria-label="已挂载参考文献">
            {inheritedRefs.map((ref) => (
              <button
                key={ref.doc_id}
                type="button"
                className="tg-focus-ref-pill"
                title={`点击阅读文献《${ref.title}》（共 ${ref.chunk_count} 个检索块）`}
                onClick={(e) => onOpenReference(ref.doc_id, e.currentTarget)}
              >
                {ref.title.slice(0, 16)}
              </button>
            ))}
          </div>
        ) : null}

        {focusedNode.ai_review ? (
          <div
            className={`tg-focus-ai-review${aiReviewOpen ? ' is-open' : ' is-collapsed'}`}
            aria-label="AI 评价参考"
          >
            <div className="tg-focus-ai-review-head">
              <button
                type="button"
                className="tg-focus-ai-review-toggle"
                aria-expanded={aiReviewOpen}
                title={
                  aiReviewOpen
                    ? '收起前提自检与 AI 评价'
                    : '按需展开：查看该判断的隐含前提与边界自检（AI 评价）'
                }
                onClick={() => setAiReviewOpen((prev) => !prev)}
              >
                <span className="tg-focus-ai-review-badge">前提自检 · AI 评价</span>
                <span aria-hidden="true">{aiReviewOpen ? '▴' : '▾'}</span>
              </button>
              {aiReviewOpen ? (
                <button
                  type="button"
                  className="tg-focus-ai-review-btn"
                  disabled={diverging}
                  title="顺着前提自检指出的盲区继续反向深挖子卡片"
                  onClick={() => {
                    void onDiverge({
                      targetNodeId: focusedNode.id,
                      mode: 'challenge',
                      userPrompt: focusedNode.ai_review
                        ? `请顺着这条审视评价深入拆解潜在风险与边界：${focusedNode.ai_review}`
                        : '',
                      engineTier: useDeepApi ? 'deep_api' : 'local',
                      autoCommit: false,
                    });
                  }}
                >
                  深挖盲区
                </button>
              ) : null}
            </div>
            {aiReviewOpen ? (
              <p className="tg-focus-ai-review-text">{focusedNode.ai_review}</p>
            ) : null}
          </div>
        ) : null}

        {showSaveActions ? (
          <div className="tg-focus-card-editor-actions">
            <span className="tg-focus-card-hint">
              {isCandidate
                ? '改完采纳转正式卡'
                : '⌘/Ctrl+S 保存 · 切走自动存'}
            </span>
            <div className="tg-focus-card-btns">
              {isDirty ? (
                <button
                  type="button"
                  className="tg-focus-card-revert-btn"
                  disabled={savingCard}
                  onClick={handleRevertCard}
                >
                  还原
                </button>
              ) : null}
              {isCandidate ? (
                <button
                  type="button"
                  className="tg-focus-card-save-btn is-adopt"
                  disabled={savingCard || !editLabel.trim() || hasInvalidEditLatex}
                  onClick={() => void handleSaveCard()}
                >
                  {savingCard ? '采纳中…' : '✓ 保存并采纳'}
                </button>
              ) : (
                <button
                  type="button"
                  className="tg-focus-card-save-btn"
                  disabled={savingCard || !editLabel.trim() || hasInvalidEditLatex}
                  onClick={() => void handleSaveCard()}
                >
                  {savingCard ? '保存中…' : '保存修改'}
                </button>
              )}
            </div>
          </div>
        ) : null}
      </section>

      {/* 第 3 & 4 层融合：向外发散一体舱（胶囊滑块方向轨 + 按需展收追问框 + 底部动作） */}
      <div
        className={`tg-focus-diverge-box${promptOpen ? ' is-prompt-open' : ''}`}
        data-prompt-open={promptOpen ? 'true' : 'false'}
      >
        <div className="tg-focus-mode-row">
          <div
            ref={modeCapsule.trackRef}
            className="tg-focus-mode-track"
            role="group"
            aria-label="发散方向"
            data-slider-ready={modeCapsule.ready ? 'true' : 'false'}
          >
            <SlidingCapsuleThumb
              geometry={modeCapsule.geometry}
              animate={modeCapsule.animate}
              reducedMotion={reducedMotion}
              className="tg-focus-mode-pill"
            />
            {focusConfig.modeChips.map((chip) => {
              const active = mode === chip.mode;
              return (
                <button
                  key={chip.mode}
                  ref={(el) => modeCapsule.setItemRef(chip.mode, el)}
                  type="button"
                  className={`tg-focus-mode-chip${active ? ' is-active' : ''}`}
                  aria-pressed={active}
                  aria-expanded={active ? promptOpen : false}
                  title={
                    active && promptOpen
                      ? `${chip.hint}（再次点击收起输入框）`
                      : `${chip.hint}（点击展开或切换输入框）`
                  }
                  onClick={() => handleSelectModeChip(chip.mode)}
                >
                  <span className="tg-focus-mode-chip-text">{chip.label}</span>
                </button>
              );
            })}
          </div>
        </div>

        <AnimatePresence initial={false}>
          {promptOpen ? (
            <motion.div
              key="tg-focus-prompt-collapse"
              className="tg-focus-input-collapse"
              initial={reducedMotion ? { opacity: 0 } : { height: 0, opacity: 0 }}
              animate={reducedMotion ? { opacity: 1 } : { height: 'auto', opacity: 1 }}
              exit={reducedMotion ? { opacity: 0 } : { height: 0, opacity: 0 }}
              transition={
                reducedMotion
                  ? { duration: 0.08 }
                  : { duration: 0.2, ease: EASE_OUT_EXPO }
              }
            >
              <div className="tg-focus-input-box">
                <textarea
                  ref={inputRef}
                  className="tg-focus-textarea"
                  rows={4}
                  value={prompt}
                  placeholder={
                    inheritedRefs.length > 0
                      ? focusConfig.refPlaceholder
                      : focusConfig.placeholder
                  }
                  onChange={(e) => setPrompt(e.target.value)}
                  onCompositionStart={() => setDivergeComposing(true)}
                  onCompositionEnd={() => setDivergeComposing(false)}
                  onKeyDown={(e) => {
                    if (e.nativeEvent.isComposing || divergeComposing) return;
                    if (e.key === 'Escape') {
                      e.preventDefault();
                      handleDismissOrExit();
                      return;
                    }
                    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                      e.preventDefault();
                      void handleRunDiverge(false);
                    }
                  }}
                />
              </div>
            </motion.div>
          ) : null}
        </AnimatePresence>

        <div className="tg-focus-footer">
          <div className="tg-focus-footer-left">
            <button
              type="button"
              role="switch"
              aria-checked={useDeepApi}
              className={`tg-tier-switch${useDeepApi ? ' is-deep' : ''}`}
              title={deepSwitchTitle}
              onClick={() => setUseDeepApi((prev) => !prev)}
            >
              <span className="tg-tier-switch-dot" aria-hidden="true" />
              <span>
                {useDeepApi
                  ? capabilities.deep_api_configured
                    ? '广域深推'
                    : '深度推演中'
                  : '深度推演'}
              </span>
            </button>
            {promptOpen ? (
              <button
                type="button"
                className="tg-focus-prompt-collapse-btn"
                aria-label="收起发散输入框"
                title="收起追问输入框（再次点击当前方向胶囊或按 Esc 也可收起）"
                onClick={() => {
                  playUiSound('pill');
                  setPromptOpen(false);
                }}
              >
                收起 ▴
              </button>
            ) : null}
          </div>

          <div className="tg-focus-actions">
            {promptOpen && hasPromptText ? (
              <button
                type="button"
                className="tg-focus-btn-secondary"
                disabled={diverging}
                title="把输入内容直接结构化为当前节点下的正式子节点"
                onClick={() => void handleRunDiverge(true)}
              >
                ✎ 记为子节点
              </button>
            ) : null}
            <button
              type="button"
              className="tg-focus-btn-primary"
              disabled={diverging}
              aria-label={
                diverging
                  ? '正在发散…'
                  : focusConfig.submitLabel === '向外发散'
                    ? '向外发散'
                    : `向外发散（${focusConfig.submitLabel}）`
              }
              onClick={() => void handleRunDiverge(false)}
            >
              {diverging ? '正在发散…' : focusConfig.submitLabel}
            </button>
          </div>
        </div>
      </div>

      {lastDivergeMeta && lastDivergeMeta.target_node_id === focusedNode.id ? (
        <div className="tg-focus-meta-strip" role="status">
          <span>
            上次发散：
            {lastDivergeMeta.tier_used === 'deep_api'
              ? '外部大模型'
              : isCloudPrimary
                ? '云端主模型'
                : '本地模型'}
            {lastDivergeMeta.fallback
              ? isCloudPrimary
                ? '（已自动使用云端主模型）'
                : '（已自动回退本地）'
              : ''}
          </span>
          {lastDivergeMeta.chunk_hits > 0 ? (
            <span>· 命中 {lastDivergeMeta.chunk_hits} 段文献原文</span>
          ) : null}
        </div>
      ) : null}

      {pendingCandidates.length > 0 ? (
        <div className="tg-focus-candidate-bar" role="status">
          <span>画布上有 {pendingCandidates.length} 张待确认候选卡</span>
          <div className="tg-focus-candidate-btns">
            <button
              type="button"
              className="tg-cand-btn tg-cand-btn--adopt"
              onClick={() => void onAdoptAllCandidates(pendingCandidates.map((n) => n.id))}
            >
              ✓ 全部采纳
            </button>
            <button
              type="button"
              className="tg-cand-btn tg-cand-btn--dismiss"
              onClick={() => onDismissAllCandidates(pendingCandidates.map((n) => n.id))}
            >
              清空候选
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
