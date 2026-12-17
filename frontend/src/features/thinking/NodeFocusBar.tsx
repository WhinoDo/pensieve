import { useEffect, useMemo, useRef, useState } from 'react';
import { IbisWeighingStrip } from './IbisWeighingStrip';
import { findWeighableIssueContext } from './routingSampling';
import {
  CARD_META,
  DIVERGE_MODE_LABELS,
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
  onCaptureIbisWeighing?: (params: {
    issueNodeId: string;
    selectedOptionId: string;
    confidenceTier: PreferenceTier;
    primaryProb?: number | null;
  }) => Promise<RoutingCaseItem | null>;
  reducedMotion?: boolean;
}

const MODE_BUTTONS: DivergeMode[] = ['drill_down', 'challenge', 'actionize', 'broad_explore'];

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
  onCaptureIbisWeighing,
  reducedMotion = false,
}: NodeFocusBarProps) {
  const [mode, setMode] = useState<DivergeMode>('drill_down');
  const [prompt, setPrompt] = useState('');
  const [useDeepApi, setUseDeepApi] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, [focusedNode.id]);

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

  return (
    <div className="tg-focus-panel" aria-label="节点局部聚焦发散面板">
      <div className="tg-focus-header">
        <div className="tg-focus-breadcrumb" aria-label="思维路径面包屑">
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
        <button
          type="button"
          className="tg-focus-exit-btn"
          title="退出节点聚焦，回到自由全局输入（Esc）"
          onClick={onExitFocus}
        >
          返回自由写
        </button>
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
        <button
          type="button"
          className="tg-focus-attach-btn"
          onClick={() => onAttachReference(focusedNode)}
        >
          + 挂载参考文献
        </button>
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
        {MODE_BUTTONS.map((key) => {
          const active = mode === key;
          const item = DIVERGE_MODE_LABELS[key];
          return (
            <button
              key={key}
              type="button"
              className={`tg-focus-mode-chip${active ? ' is-active' : ''}`}
              aria-pressed={active}
              title={item.hint}
              onClick={() => setMode(key)}
            >
              {key === 'broad_explore' ? '🌐 ' : ''}
              {item.label}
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
              ? '输入围绕该节点或挂载文献的追问、深挖角度，或直接写下你的子思考…'
              : '写下围绕该节点的追问方向，或直接输入一条子想法（⌘/Ctrl+Enter 快速发散）…'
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
            onClick={() => void handleRunDiverge(false)}
          >
            {diverging ? '正在发散…' : '✦ 向外发散'}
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
