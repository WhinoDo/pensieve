import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { resolveFocusNodeKindConfig } from './cardActions';
import { IbisWeighingStrip } from './IbisWeighingStrip';
import { findWeighableIssueContext, isPersonalEligibleNode } from './routingSampling';
import {
  CARD_META,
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
  kind: CardKind;
}

const EDITABLE_CARD_KINDS: ReadonlyArray<{ kind: CardKind; label: string }> = [
  { kind: 'issue', label: '议题' },
  { kind: 'conclusion', label: '判断' },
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
  candidateDrafts?: Map<string, CardEditDraft>;
  onUpdateNode?: (options: {
    nodeId: string;
    label: string;
    note?: string | null;
    kind?: CardKind;
    adoptIfCandidate?: boolean;
  }) => Promise<{ updated: boolean; adopted: boolean }> | void;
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
  onOpenReference: (docId: string) => void;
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
  }) => Promise<RoutingCaseItem | null>;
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
  candidateDrafts,
  onUpdateNode,
  onExitFocus,
  onSelectFocusNode,
  onDiverge,
  onAttachReference,
  onOpenReference,
  onAdoptAllCandidates,
  onDismissAllCandidates,
  weighedIssueSelections,
  weighedOptionNodeIds,
  onPreferOption,
  onInsertNodeToBody,
  onCaptureIbisWeighing,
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
      kind: focusedNode.kind,
    };
  };

  const [mode, setMode] = useState<DivergeMode>(() => focusConfig.defaultMode);
  const [prompt, setPrompt] = useState('');
  const [useDeepApi, setUseDeepApi] = useState(false);
  const [editLabel, setEditLabel] = useState(() => initialDraft().label);
  const [editNote, setEditNote] = useState(() => initialDraft().note);
  const [editKind, setEditKind] = useState<CardKind>(() => initialDraft().kind);
  const [noteOpen, setNoteOpen] = useState(() => Boolean(initialDraft().note));
  const [editComposing, setEditComposing] = useState(false);
  const [divergeComposing, setDivergeComposing] = useState(false);
  const [savingCard, setSavingCard] = useState(false);
  const [saveFeedback, setSaveFeedback] = useState<'idle' | 'saved' | 'empty'>('idle');

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const editLabelRef = useRef<HTMLTextAreaElement>(null);
  const savedTimerRef = useRef<number | null>(null);
  const onUpdateNodeRef = useRef(onUpdateNode);
  onUpdateNodeRef.current = onUpdateNode;
  const prevNodeIdRef = useRef<string>(focusedNode.id);
  const prevStageRef = useRef<NodeStage>(focusedNode.stage ?? 'committed');

  const renderedForCurrentNode = prevNodeIdRef.current === focusedNode.id;
  const isDirty =
    renderedForCurrentNode &&
    (editLabel.trim() !== focusedNode.label.trim() ||
      editNote.trim() !== (focusedNode.note ?? '').trim() ||
      (!kindLocked && editKind !== focusedNode.kind));

  const draftRef = useRef<{
    nodeId: string;
    stage: NodeStage;
    kindLocked: boolean;
    label: string;
    note: string;
    kind: CardKind;
    dirty: boolean;
  }>({
    nodeId: focusedNode.id,
    stage: focusedNode.stage ?? 'committed',
    kindLocked,
    label: editLabel,
    note: editNote,
    kind: editKind,
    dirty: isDirty,
  });
  // 切换卡片的过渡渲染帧严禁把上一张卡的本地草稿误写到新卡 nodeId 上
  if (renderedForCurrentNode) {
    draftRef.current = {
      nodeId: focusedNode.id,
      stage: focusedNode.stage ?? 'committed',
      kindLocked,
      label: editLabel,
      note: editNote,
      kind: editKind,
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
        kind: snap.kind,
      });
      return;
    }
    const cleanLabel = snap.label.trim();
    if (!cleanLabel || !onUpdateNodeRef.current) return;
    snap.dirty = false;
    void onUpdateNodeRef.current({
      nodeId: snap.nodeId,
      label: cleanLabel,
      note: snap.note,
      kind: snap.kindLocked ? undefined : snap.kind,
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
      prevNodeIdRef.current = focusedNode.id;
      prevStageRef.current = nextStage;
      const savedDraft = nextStage === 'candidate' ? draftsMapRef.current.get(focusedNode.id) : undefined;
      const nextLabel = savedDraft ? savedDraft.label : focusedNode.label;
      const nextNote = savedDraft ? savedDraft.note : (focusedNode.note ?? '');
      const nextKind = savedDraft ? savedDraft.kind : focusedNode.kind;
      const nextKindLocked = focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question';
      draftRef.current = {
        nodeId: focusedNode.id,
        stage: nextStage,
        kindLocked: nextKindLocked,
        label: nextLabel,
        note: nextNote,
        kind: nextKind,
        dirty:
          nextLabel.trim() !== focusedNode.label.trim() ||
          nextNote.trim() !== (focusedNode.note ?? '').trim() ||
          (!nextKindLocked && nextKind !== focusedNode.kind),
      };
      setEditLabel(nextLabel);
      setEditNote(nextNote);
      setEditKind(nextKind);
      setNoteOpen(Boolean(nextNote));
      setSaveFeedback('idle');
      setMode(resolveFocusNodeKindConfig(focusedNode.kind).defaultMode);
      return;
    }

    if (stagePromoted) {
      prevStageRef.current = nextStage;
      draftsMapRef.current.delete(focusedNode.id);
      draftRef.current = {
        nodeId: focusedNode.id,
        stage: nextStage,
        kindLocked: focusedNode.kind === 'source' || focusedNode.kind === 'ghost_question',
        label: focusedNode.label,
        note: focusedNode.note ?? '',
        kind: focusedNode.kind,
        dirty: false,
      };
      setEditLabel(focusedNode.label);
      setEditNote(focusedNode.note ?? '');
      setEditKind(focusedNode.kind);
      setNoteOpen(Boolean(focusedNode.note));
      setSaveFeedback('idle');
      return;
    }

    prevStageRef.current = nextStage;
    if (!draftRef.current.dirty) {
      setEditLabel(focusedNode.label);
      setEditNote(focusedNode.note ?? '');
      setEditKind(focusedNode.kind);
      if (focusedNode.note) setNoteOpen(true);
    }
  }, [
    focusedNode.id,
    focusedNode.kind,
    focusedNode.label,
    focusedNode.note,
    focusedNode.stage,
    flushDraftOnLeave,
  ]);

  // 按入口来源精准聚焦：双击/快捷编辑聚焦上方编辑框；轮盘 AI 发散聚焦下方追问框；画布单选/方向键游走保持画布焦点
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
      inputRef.current?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [focusedNode.id, focusTarget, focusNonce]);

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
    const cleanLabel = editLabel.trim();
    if (!cleanLabel) {
      setSaveFeedback('empty');
      editLabelRef.current?.focus();
      return;
    }
    draftRef.current.dirty = false;
    draftsMapRef.current.delete(focusedNode.id);
    setSavingCard(true);
    setSaveFeedback('idle');
    try {
      await onUpdateNode({
        nodeId: focusedNode.id,
        label: cleanLabel,
        note: editNote,
        kind: kindLocked ? undefined : editKind,
        adoptIfCandidate: isCandidate,
      });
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
    } finally {
      setSavingCard(false);
    }
  }, [onUpdateNode, savingCard, editLabel, editNote, editKind, kindLocked, isCandidate, focusedNode.id]);

  const handleRevertCard = useCallback(() => {
    draftsMapRef.current.delete(focusedNode.id);
    draftRef.current.dirty = false;
    setEditLabel(focusedNode.label);
    setEditNote(focusedNode.note ?? '');
    setEditKind(focusedNode.kind);
    setNoteOpen(Boolean(focusedNode.note));
    setSaveFeedback('idle');
  }, [focusedNode.id, focusedNode.label, focusedNode.note, focusedNode.kind]);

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

  const meta = CARD_META[focusedNode.kind];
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

  return (
    <div className="tg-focus-panel" aria-label="节点局部聚焦发散面板">
      <div className="tg-focus-header">
        <div className="tg-focus-breadcrumb" aria-label="思维路径面包屑">
          <span
            className="tg-focus-kind-dot"
            style={{ background: meta.accentVar }}
            aria-hidden="true"
          />
          {ancestorPath.map((item, idx) => {
            const isLast = idx === ancestorPath.length - 1;
            return (
              <span key={item.id} className="tg-focus-crumb-wrap">
                {idx > 0 ? <span className="tg-focus-sep" aria-hidden="true">/</span> : null}
                <button
                  type="button"
                  className={`tg-focus-crumb${isLast ? ' is-current' : ''}`}
                  title={item.label}
                  onClick={() => handleSelectCrumb(item.id)}
                >
                  {isLast ? `${meta.icon} ` : ''}
                  {item.label.slice(0, isLast ? 20 : 12)}
                </button>
              </span>
            );
          })}
        </div>
        <div className="tg-focus-header-right">
          {useDeepApi && capabilities.deep_api_configured ? (
            <span
              className="ps-badge ps-badge--issue"
              title={`已启用广域深推模型：${capabilities.deep_model ?? '外部 API'}`}
            >
              广域深推
            </span>
          ) : null}
          <button
            type="button"
            className="tg-focus-exit-btn"
            title="退出节点聚焦，回到自由全局输入（Esc）"
            onClick={handleExit}
          >
            返回自由写
          </button>
        </div>
      </div>

      <div className="tg-focus-ref-row">
        {inheritedRefs.length > 0 ? (
          <div className="tg-focus-ref-list">
            {inheritedRefs.map((ref) => (
              <button
                key={ref.doc_id}
                type="button"
                className="tg-focus-ref-pill"
                title={`点击阅读文献《${ref.title}》（共 ${ref.chunk_count} 个检索块）`}
                onClick={() => onOpenReference(ref.doc_id)}
              >
                📚 {ref.title.slice(0, 16)}
              </button>
            ))}
          </div>
        ) : (
          <span />
        )}
        <div className="tg-focus-ref-actions tg-focus-action-group">
          {showInsertToBodyBtn && onInsertNodeToBody ? (
            <button
              type="button"
              className="tg-focus-utility-btn"
              title="将该卡片按语义格式写入日记草稿（支持一键撤销）"
              onClick={() => onInsertNodeToBody(focusedNode)}
            >
              📝 插入草稿
            </button>
          ) : null}
          {showSingleOptionPreferBtn && onPreferOption ? (
            <button
              type="button"
              className={`tg-focus-utility-btn${isFocusedOptionPreferred ? ' is-active' : ''}`}
              title="将该备选方案标记为当前倾向"
              onClick={() => onPreferOption(focusedNode)}
            >
              {isFocusedOptionPreferred ? '★ 已标为倾向' : '★ 设为倾向'}
            </button>
          ) : null}
          {focusedNode.kind === 'source' && primaryDocId ? (
            <button
              type="button"
              className="tg-focus-utility-btn"
              title="打开侧边阅读器阅读文献原文并支持划词深挖"
              onClick={() => onOpenReference(primaryDocId)}
            >
              📖 阅读原文
            </button>
          ) : null}
          {hasUtilityAction ? (
            <span className="tg-focus-toolbar-divider" aria-hidden="true" />
          ) : null}
          <button
            type="button"
            className="tg-focus-attach-btn"
            onClick={() => onAttachReference(focusedNode)}
          >
            + 挂载参考文献
          </button>
        </div>
      </div>

      {weighableContext && onCaptureIbisWeighing ? (
        <IbisWeighingStrip
          context={weighableContext}
          savedSelection={weighedIssueSelections?.[weighableContext.issueNode.id]}
          onCapture={onCaptureIbisWeighing}
          reducedMotion={reducedMotion}
          compact
        />
      ) : null}

      {onUpdateNode ? (
        <section
          className={`tg-focus-card-editor${isCandidate ? ' is-candidate' : ''}`}
          aria-label="编辑当前卡片内容"
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || editComposing) return;
            if (e.key === 'Escape') {
              e.preventDefault();
              e.stopPropagation();
              handleExit();
              return;
            }
            // 只接管 ⌘S；⌘⇧S 留给全局「打点」（保存检查点）
            if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key.toLowerCase() === 's') {
              e.preventDefault();
              e.stopPropagation();
              void handleSaveCard();
            }
          }}
        >
          <div className="tg-focus-card-editor-head">
            <div className="tg-focus-card-editor-title">
              <span>当前卡片</span>
              {isCandidate ? (
                <span className="tg-focus-candidate-tag">待确认候选</span>
              ) : null}
              {saveFeedback === 'saved' ? (
                <span className="tg-focus-saved-tag" role="status">已保存</span>
              ) : saveFeedback === 'empty' ? (
                <span className="tg-focus-error-tag" role="alert">内容不能为空</span>
              ) : null}
            </div>
            <button
              type="button"
              className="tg-focus-note-toggle"
              aria-expanded={noteOpen}
              onClick={() => setNoteOpen((prev) => !prev)}
            >
              {noteOpen ? '收起备注' : editNote.trim() ? '查看备注' : '+ 备注'}
            </button>
          </div>

          {kindLocked ? (
            <div className="tg-focus-kind-locked">
              <span>{meta.icon} {meta.badge}（类型已锁定）</span>
            </div>
          ) : (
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
                    style={active ? ({ '--chip-accent': CARD_META[opt.kind].accentVar } as CSSProperties) : undefined}
                    onClick={() => {
                      setEditKind(opt.kind);
                      setSaveFeedback('idle');
                    }}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          )}

          <textarea
            ref={editLabelRef}
            className="tg-focus-card-textarea"
            aria-label="当前卡片内容"
            rows={2}
            maxLength={240}
            value={editLabel}
            placeholder="输入卡片核心内容…"
            onChange={(e) => {
              setEditLabel(e.target.value);
              if (saveFeedback !== 'idle') setSaveFeedback('idle');
            }}
            onCompositionStart={() => setEditComposing(true)}
            onCompositionEnd={() => setEditComposing(false)}
          />

          {noteOpen ? (
            <textarea
              className="tg-focus-card-note-input"
              aria-label="当前卡片备注"
              rows={2}
              maxLength={400}
              value={editNote}
              placeholder="补充说明或出处备注（留空保存可清空备注）…"
              onChange={(e) => {
                setEditNote(e.target.value);
                if (saveFeedback === 'saved') setSaveFeedback('idle');
              }}
              onCompositionStart={() => setEditComposing(true)}
              onCompositionEnd={() => setEditComposing(false)}
            />
          ) : null}

          {focusedNode.ai_review ? (
            <div className="tg-focus-ai-review" aria-label="AI 评价参考">
              <div className="tg-focus-ai-review-head">
                <span className="tg-focus-ai-review-badge">✦ AI 评价</span>
                <button
                  type="button"
                  className="tg-focus-ai-review-btn"
                  disabled={diverging}
                  title="顺着 AI 评价指出的盲区继续反向深挖子卡片"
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
                  ⚡ 深挖盲区
                </button>
              </div>
              <p className="tg-focus-ai-review-text">{focusedNode.ai_review}</p>
            </div>
          ) : null}

          <div className="tg-focus-card-editor-actions">
            <span className="tg-focus-card-hint">
              {isCandidate
                ? '改完点采纳转实线'
                : isDirty
                  ? '⌘/Ctrl+S 保存 · 切走自动存'
                  : '切走自动保存改动'}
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
                  disabled={savingCard || !editLabel.trim()}
                  onClick={() => void handleSaveCard()}
                >
                  {savingCard ? '采纳中…' : '✓ 保存并采纳'}
                </button>
              ) : (
                <button
                  type="button"
                  className="tg-focus-card-save-btn"
                  disabled={savingCard || !isDirty || !editLabel.trim()}
                  onClick={() => void handleSaveCard()}
                >
                  {savingCard ? '保存中…' : '保存修改'}
                </button>
              )}
            </div>
          </div>
        </section>
      ) : null}

      <div className="tg-focus-diverge-head">
        <span>继续向外发散</span>
      </div>

      <div className="tg-focus-mode-row" role="group" aria-label="发散方向">
        {focusConfig.modeChips.map((chip) => {
          const active = mode === chip.mode;
          return (
            <button
              key={chip.mode}
              type="button"
              className={`tg-focus-mode-chip${active ? ' is-active' : ''}`}
              aria-pressed={active}
              title={chip.hint}
              onClick={() => setMode(chip.mode)}
            >
              {chip.label}
            </button>
          );
        })}
      </div>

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
              handleExit();
              return;
            }
            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
              e.preventDefault();
              void handleRunDiverge(false);
            }
          }}
        />
      </div>

      <div className="tg-focus-footer">
        <label
          className={`tg-tier-toggle${useDeepApi ? ' is-deep' : ''}`}
          title={
            capabilities.deep_api_configured
              ? `启用外部广域大模型 API（${capabilities.deep_model ?? '已配置'}）`
              : capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false
                ? '当前已直连云端主模型 API，开启后将使用深度思考档位（high）'
                : '尚未配置外部大模型 API，开启后将自动回退本地深度思考档位（high）'
          }
        >
          <input
            type="checkbox"
            checked={useDeepApi}
            onChange={(e) => setUseDeepApi(e.target.checked)}
          />
          <span>
            {useDeepApi
              ? capabilities.deep_api_configured
                ? '🌐 广域大模型 API'
                : capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false
                  ? '🌐 深度思考（云端主模型）'
                  : '🌐 广域深推（离线回退本地）'
              : capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false
                ? '☁️ 云端主模型'
                : '⚡ 本地极速引擎'}
          </span>
        </label>

        <div className="tg-focus-actions">
          <button
            type="button"
            className="tg-focus-btn-secondary"
            disabled={diverging || !prompt.trim()}
            title="把输入内容直接结构化为当前节点下的正式子节点"
            onClick={() => void handleRunDiverge(true)}
          >
            ✎ 记为子节点
          </button>
          <button
            type="button"
            className="tg-focus-btn-primary"
            disabled={diverging}
            aria-label={
              diverging
                ? '正在发散…'
                : focusConfig.submitLabel === '✦ 向外发散'
                  ? '✦ 向外发散'
                  : `✦ 向外发散（${focusConfig.submitLabel.replace(/^✦\s*/, '')}）`
            }
            onClick={() => void handleRunDiverge(false)}
          >
            {diverging ? '正在发散…' : focusConfig.submitLabel}
          </button>
        </div>
      </div>

      {lastDivergeMeta && lastDivergeMeta.target_node_id === focusedNode.id ? (
        <div className="tg-focus-meta-strip" role="status">
          <span>
            上次发散：
            {lastDivergeMeta.tier_used === 'deep_api'
              ? '🌐 外部大模型'
              : capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false
                ? '☁️ 云端主模型'
                : '⚡ 本地模型'}
            {lastDivergeMeta.fallback
              ? capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false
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
