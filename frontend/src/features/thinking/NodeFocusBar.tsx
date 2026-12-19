import { useEffect, useMemo, useRef, useState } from 'react';
import { resolveFocusNodeKindConfig } from './cardActions';
import { IbisWeighingStrip } from './IbisWeighingStrip';
import { findWeighableIssueContext, isPersonalEligibleNode } from './routingSampling';
import {
  CARD_META,
  type DivergeMetaPayload,
  type DivergeMode,
  type EngineTier,
  type NodeReferenceItem,
  type PreferenceTier,
  type RoutingCaseItem,
  type ThinkingCapabilities,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types';
import type { WeighedIssueSelection } from './useThinkingSession';

export interface NodeFocusBarProps {
  graph: ThinkingGraphState;
  focusedNode: ThinkingNode;
  nodeReferences: NodeReferenceItem[];
  capabilities: ThinkingCapabilities;
  diverging: boolean;
  lastDivergeMeta: DivergeMetaPayload | null;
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
  const [mode, setMode] = useState<DivergeMode>(() => focusConfig.defaultMode);
  const [prompt, setPrompt] = useState('');
  const [useDeepApi, setUseDeepApi] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    setMode(resolveFocusNodeKindConfig(focusedNode.kind).defaultMode);
    inputRef.current?.focus();
  }, [focusedNode.id, focusedNode.kind]);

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
  const isCloudPrimary =
    capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false;
  const hasSglangGate = capabilities.gate_mode === 'sglang_decisions';
  const hasUtilityAction = Boolean(
    (focusedNode.kind === 'action' && onInsertNodeToBody) ||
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
                  onClick={() => onSelectFocusNode(item.id)}
                >
                  {isLast ? `${meta.icon} ` : ''}
                  {item.label.slice(0, isLast ? 20 : 12)}
                </button>
              </span>
            );
          })}
        </div>
        <div className="tg-focus-header-right">
          <div className="tg-focus-presence-stack" aria-label="当前思考引擎状态">
            <span
              className={`tg-presence-dot tg-presence-dot--gate${hasSglangGate ? ' is-online' : ''}`}
              title={
                hasSglangGate
                  ? '本地 0.6B 决策网关在线（:30001）'
                  : isCloudPrimary
                    ? '云端防抖门控模式'
                    : '本地启发式门控模式'
              }
            >
              {hasSglangGate ? 'G' : 'H'}
            </span>
            <span
              className={`tg-presence-dot tg-presence-dot--primary${!useDeepApi ? ' is-active' : ''}`}
              title={isCloudPrimary ? '云端主思考模型' : '本地 SGLang 主思考模型（:30000）'}
            >
              {isCloudPrimary ? 'C' : 'M'}
            </span>
            {capabilities.deep_api_configured ? (
              <span
                className={`tg-presence-dot tg-presence-dot--deep${useDeepApi ? ' is-active' : ''}`}
                title={`广域大模型 API：${capabilities.deep_model ?? '已配置'}${useDeepApi ? '（已启用）' : '（待命）'}`}
              >
                D
              </span>
            ) : null}
            {inheritedRefs.length > 0 ? (
              <span
                className="tg-presence-dot tg-presence-dot--ref"
                title={`当前路径已继承 ${inheritedRefs.length} 篇参考文献`}
              >
                {inheritedRefs.length > 9 ? '9+' : inheritedRefs.length}
              </span>
            ) : null}
          </div>
          <span className="tg-focus-toolbar-divider" aria-hidden="true" />
          <button
            type="button"
            className="tg-focus-exit-btn"
            title="退出节点聚焦，回到自由全局输入（Esc）"
            onClick={onExitFocus}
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
          <span className="tg-focus-ref-empty">未挂文献（可基于当前语境发散，或挂载资料开卷深挖）</span>
        )}
        <div className="tg-focus-ref-actions tg-focus-action-group">
          {focusedNode.kind === 'action' && onInsertNodeToBody ? (
            <button
              type="button"
              className="tg-focus-utility-btn"
              title="将该行动计划作为待办项写入日记正文（支持一键撤销）"
              onClick={() => onInsertNodeToBody(focusedNode)}
            >
              📝 写入正文待办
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
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) return;
            if (e.key === 'Escape') {
              e.preventDefault();
              onExitFocus();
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
