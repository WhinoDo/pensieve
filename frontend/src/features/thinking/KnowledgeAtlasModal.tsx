import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type WheelEvent as ReactWheelEvent,
} from 'react';
import { createPortal } from 'react-dom';
import {
  fetchWorkspaceKnowledgeAtlas,
  type AtlasBridgeEdge,
  type AtlasGraphHub,
  type WorkspaceKnowledgeAtlas,
} from './api';
import {
  ATLAS_STAGE_HEIGHT,
  ATLAS_STAGE_WIDTH,
  collectSelectionNeighborhood,
  computeKnowledgeAtlasLayout,
  resolveAtlasDefaultSelection,
  type AtlasLensMode,
  type AtlasSelection,
} from './knowledgeAtlasLayout';
import './knowledge-atlas.css';

export interface KnowledgeAtlasModalProps {
  open: boolean;
  activeBoardId?: string | null;
  activeDiaryDate?: string | null;
  onClose: () => void;
  onNavigateRoute: (route: string) => void;
}

const KIND_LABELS: Record<string, string> = {
  issue: '核心问题',
  conclusion: '结论',
  formula: '公式推导',
  option: '方案',
  action: '行动',
  fact: '事实',
  pro: '优势',
  con: '风险',
  source: '文献',
  ghost_question: '追问',
};

const KB_MODE_LABELS: Record<string, string> = {
  context: '全局常驻',
  sidecar: '按需挂载',
  off: '仅存档',
};

function truncateLabel(raw: string, maxChars: number): string {
  const clean = raw.trim();
  if (clean.length <= maxChars) return clean;
  return `${clean.slice(0, Math.max(1, maxChars - 1))}…`;
}

export function KnowledgeAtlasModal({
  open,
  activeBoardId,
  activeDiaryDate,
  onClose,
  onNavigateRoute,
}: KnowledgeAtlasModalProps) {
  const [atlas, setAtlas] = useState<WorkspaceKnowledgeAtlas | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [lens, setLens] = useState<AtlasLensMode>('all');
  const [includeArchived, setIncludeArchived] = useState(false);
  const [query, setQuery] = useState('');
  const [selection, setSelection] = useState<AtlasSelection>(null);
  const [hoveredSelection, setHoveredSelection] = useState<AtlasSelection>(null);
  const [reloadNonce, setReloadNonce] = useState(0);

  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originPanX: number;
    originPanY: number;
    moved: boolean;
  } | null>(null);
  const composingRef = useRef(false);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const modalRef = useRef<HTMLDivElement>(null);

  const preferredHubId = useMemo(() => {
    if (activeBoardId) return activeBoardId;
    if (activeDiaryDate) return `diary:${activeDiaryDate}`;
    return null;
  }, [activeBoardId, activeDiaryDate]);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void fetchWorkspaceKnowledgeAtlas(
      { includeArchived, includeDiaries: true, limit: 140 },
      controller.signal,
    )
      .then((data) => {
        if (controller.signal.aborted) return;
        setAtlas(data);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : '读取跨画板知识谱系失败');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [open, includeArchived, reloadNonce]);

  useEffect(() => {
    if (!open) return;
    const raf = requestAnimationFrame(() => searchInputRef.current?.focus());
    return () => cancelAnimationFrame(raf);
  }, [open]);

  const layout = useMemo(() => {
    if (!atlas) return null;
    return computeKnowledgeAtlasLayout(atlas, { lens, query });
  }, [atlas, lens, query]);

  useEffect(() => {
    if (!layout) return;
    setSelection((prev) => {
      if (prev?.kind === 'hub' && layout.hubById.has(prev.id)) return prev;
      if (prev?.kind === 'doc' && layout.docById.has(prev.id)) return prev;
      return resolveAtlasDefaultSelection(layout, preferredHubId);
    });
  }, [layout, preferredHubId]);

  const focusSelection = hoveredSelection ?? selection;
  const neighborhood = useMemo(() => {
    if (!layout) {
      return {
        activeHubIds: new Set<string>(),
        activeDocIds: new Set<string>(),
        activeBridgeIds: new Set<string>(),
        activeTetherIds: new Set<string>(),
      };
    }
    return collectSelectionNeighborhood(layout, focusSelection);
  }, [layout, focusSelection]);

  const hasFocusDimming =
    Boolean(focusSelection) &&
    (neighborhood.activeHubIds.size > 0 || neighborhood.activeDocIds.size > 0);

  const handleJump = useCallback(
    (route: string) => {
      onClose();
      onNavigateRoute(route);
    },
    [onClose, onNavigateRoute],
  );

  const resetCamera = useCallback(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, []);

  const handleWheel = useCallback((event: ReactWheelEvent<SVGSVGElement>) => {
    event.preventDefault();
    const factor = event.deltaY < 0 ? 1.1 : 0.91;
    setZoom((prev) => Math.max(0.55, Math.min(2.4, Math.round(prev * factor * 100) / 100)));
  }, []);

  const handlePointerDown = useCallback(
    (event: ReactPointerEvent<SVGSVGElement>) => {
      if (event.button !== 0) return;
      const target = event.target as Element | null;
      if (target?.closest('[data-atlas-node="true"]')) return;
      event.currentTarget.setPointerCapture(event.pointerId);
      dragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        originPanX: pan.x,
        originPanY: pan.y,
        moved: false,
      };
    },
    [pan.x, pan.y],
  );

  const handlePointerMove = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) drag.moved = true;
    setPan({
      x: drag.originPanX + dx,
      y: drag.originPanY + dy,
    });
  }, []);

  const handlePointerUp = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    dragRef.current = null;
  }, []);

  const selectedHub = useMemo(() => {
    if (!layout || selection?.kind !== 'hub') return null;
    return layout.hubById.get(selection.id)?.hub ?? null;
  }, [layout, selection]);

  const selectedDoc = useMemo(() => {
    if (!layout || selection?.kind !== 'doc') return null;
    return layout.docById.get(selection.id)?.doc ?? null;
  }, [layout, selection]);

  const selectedHubBridges = useMemo(() => {
    if (!atlas || !selectedHub) return [] as Array<{ bridge: AtlasBridgeEdge; peer: AtlasGraphHub }>;
    const hubMap = new Map(atlas.hubs.map((h) => [h.hub_id, h]));
    const out: Array<{ bridge: AtlasBridgeEdge; peer: AtlasGraphHub }> = [];
    for (const br of atlas.bridges) {
      if (br.source_hub_id === selectedHub.hub_id) {
        const peer = hubMap.get(br.target_hub_id);
        if (peer) out.push({ bridge: br, peer });
      } else if (br.target_hub_id === selectedHub.hub_id) {
        const peer = hubMap.get(br.source_hub_id);
        if (peer) out.push({ bridge: br, peer });
      }
    }
    return out;
  }, [atlas, selectedHub]);

  if (!open || typeof document === 'undefined') return null;

  const summary = atlas?.summary;
  const transformAttr = `translate(${pan.x.toFixed(1)} ${pan.y.toFixed(1)}) translate(${ATLAS_STAGE_WIDTH / 2} ${ATLAS_STAGE_HEIGHT / 2}) scale(${zoom}) translate(${-ATLAS_STAGE_WIDTH / 2} ${-ATLAS_STAGE_HEIGHT / 2})`;

  return createPortal(
    <div
      className="ka-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={modalRef}
        className="ka-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="knowledge-atlas-title"
        data-testid="knowledge-atlas-modal"
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || composingRef.current) return;
          if (event.key === 'Escape') {
            event.preventDefault();
            event.stopPropagation();
            onClose();
          }
        }}
      >
        <header className="ka-header">
          <div className="ka-title-group">
            <span className="ka-title-icon" aria-hidden="true">
              ⬡
            </span>
            <div>
              <h2 id="knowledge-atlas-title">跨画板知识谱系与共引网络</h2>
            </div>
          </div>

          {summary ? (
            <div className="ka-summary-chips" data-testid="knowledge-atlas-summary">
              <span className="ka-stat-chip">
                画板与图谱 <strong>{summary.total_hubs}</strong>
              </span>
              <span className="ka-stat-chip">
                语义卡片 <strong>{summary.total_cards}</strong>
              </span>
              <span className="ka-stat-chip ka-stat-chip--gold">
                共引文献 <strong>{summary.co_cited_doc_count}</strong> / {summary.cited_doc_count}
              </span>
              <span className="ka-stat-chip">
                跨画板桥接 <strong>{summary.bridge_edge_count}</strong>
              </span>
              {summary.total_open_issues > 0 ? (
                <span className="ka-stat-chip ka-stat-chip--danger">
                  未闭环问题 <strong>{summary.total_open_issues}</strong>
                </span>
              ) : null}
            </div>
          ) : null}
        </header>

        <div className="ka-toolbar">
          <div className="ka-lens-group" role="group" aria-label="知识谱系聚焦透镜">
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-lens-all"
              aria-pressed={lens === 'all'}
              onClick={() => setLens('all')}
            >
              全部谱系
            </button>
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-lens-co_citation"
              aria-pressed={lens === 'co_citation'}
              onClick={() => setLens('co_citation')}
            >
              📚 共引文献网络
            </button>
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-lens-open_issues"
              aria-pressed={lens === 'open_issues'}
              onClick={() => setLens('open_issues')}
            >
              未闭环问题
            </button>
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-lens-formulas"
              aria-pressed={lens === 'formulas'}
              onClick={() => setLens('formulas')}
            >
              ∑ 公式与推导
            </button>
          </div>

          <div className="ka-toolbar-right">
            <input
              ref={searchInputRef}
              type="search"
              className="ka-search-input"
              data-testid="atlas-search-input"
              aria-label="筛选画板、文献、概念或卡片"
              placeholder="筛选画板、共引文献、概念或公式…"
              value={query}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onChange={(event) => setQuery(event.target.value)}
            />
            <button
              type="button"
              className="ka-lens-btn"
              aria-pressed={includeArchived}
              onClick={() => setIncludeArchived((prev) => !prev)}
            >
              {includeArchived ? '含已归档' : '隐藏归档'}
            </button>
            <button
              type="button"
              className="ka-lens-btn"
              aria-label="刷新知识谱系"
              onClick={() => setReloadNonce((n) => n + 1)}
            >
              刷新
            </button>
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-close-btn"
              aria-label="关闭知识谱系"
              onClick={onClose}
            >
              Esc 关闭
            </button>
          </div>
        </div>

        <div className="ka-body">
          <div className="ka-stage-wrap">
            {loading && !atlas ? (
              <div className="ka-empty-stage" role="status">
                <strong>正在聚合全工作区知识谱系…</strong>
                <span>扫描活跃思考检查点与文献引用拓扑</span>
              </div>
            ) : error ? (
              <div className="ka-empty-stage" role="alert">
                <strong>读取失败</strong>
                <span>{error}</span>
              </div>
            ) : layout && (layout.hubs.length > 0 || layout.docs.length > 0) ? (
              <>
                <svg
                  className="ka-stage-svg"
                  data-testid="knowledge-atlas-svg"
                  viewBox={`0 0 ${ATLAS_STAGE_WIDTH} ${ATLAS_STAGE_HEIGHT}`}
                  onWheel={handleWheel}
                  onPointerDown={handlePointerDown}
                  onPointerMove={handlePointerMove}
                  onPointerUp={handlePointerUp}
                >
                  <g transform={transformAttr}>
                    {layout.hubs.length > 2 ? (
                      <>
                        <ellipse
                          className="ka-orbit-guide"
                          cx={layout.centerX}
                          cy={layout.centerY}
                          rx={216}
                          ry={172}
                        />
                        {layout.docs.some((d) => d.doc.is_co_cited) ? (
                          <ellipse
                            className="ka-orbit-guide"
                            cx={layout.centerX}
                            cy={layout.centerY}
                            rx={96}
                            ry={76}
                          />
                        ) : null}
                      </>
                    ) : null}

                    {/* 跨画板共引与概念桥接曲线 */}
                    {layout.bridges.map((br) => {
                      const active = !hasFocusDimming || neighborhood.activeBridgeIds.has(br.edge.edge_id);
                      return (
                        <path
                          key={br.edge.edge_id}
                          className={`ka-bridge-path ka-bridge-path--${br.edge.bridge_kind}`}
                          d={br.pathD}
                          strokeWidth={br.strokeWidth}
                          opacity={active ? 0.78 : 0.12}
                        />
                      );
                    })}

                    {/* 文献锚点系留线 */}
                    {layout.tethers.map((t) => {
                      const active = !hasFocusDimming || neighborhood.activeTetherIds.has(t.id);
                      return (
                        <path
                          key={t.id}
                          className="ka-tether-path"
                          d={t.pathD}
                          opacity={active ? 0.72 : 0.1}
                        />
                      );
                    })}

                    {/* 共引文献核心锚点 */}
                    {layout.docs.map((pDoc) => {
                      const isSelected =
                        selection?.kind === 'doc' && selection.id === pDoc.doc.doc_id;
                      const active =
                        !hasFocusDimming || neighborhood.activeDocIds.has(pDoc.doc.doc_id);
                      const pillW = pDoc.doc.is_co_cited ? 56 : 44;
                      const pillH = pDoc.doc.is_co_cited ? 28 : 24;
                      return (
                        <g
                          key={`doc:${pDoc.doc.doc_id}`}
                          className="ka-node-group"
                          data-atlas-node="true"
                          data-testid={`atlas-doc-node-${pDoc.doc.doc_id}`}
                          transform={`translate(${pDoc.x} ${pDoc.y})`}
                          opacity={active ? 1 : 0.22}
                          onMouseEnter={() =>
                            setHoveredSelection({ kind: 'doc', id: pDoc.doc.doc_id })
                          }
                          onMouseLeave={() => setHoveredSelection(null)}
                          onClick={() => setSelection({ kind: 'doc', id: pDoc.doc.doc_id })}
                        >
                          <rect
                            className={`ka-doc-pill${isSelected ? ' ka-doc-pill--selected' : ''}`}
                            x={-pillW / 2}
                            y={-pillH / 2}
                            width={pillW}
                            height={pillH}
                            rx={8}
                          />
                          <text className="ka-node-count-text" x={0} y={0}>
                            📚 ×{pDoc.doc.cited_hub_count}
                          </text>
                          <text className="ka-doc-caption" x={0} y={pillH / 2 + 13}>
                            {truncateLabel(pDoc.doc.title, 15)}
                          </text>
                        </g>
                      );
                    })}

                    {/* 思考画板与日记图谱节点 */}
                    {layout.hubs.map((pHub) => {
                      const isSelected =
                        selection?.kind === 'hub' && selection.id === pHub.hub.hub_id;
                      const active =
                        !hasFocusDimming || neighborhood.activeHubIds.has(pHub.hub.hub_id);
                      const r = pHub.radius;
                      return (
                        <g
                          key={`hub:${pHub.hub.hub_id}`}
                          className="ka-node-group"
                          data-atlas-node="true"
                          data-testid={`atlas-hub-node-${pHub.hub.hub_id}`}
                          transform={`translate(${pHub.x} ${pHub.y})`}
                          opacity={active ? 1 : 0.24}
                          onMouseEnter={() =>
                            setHoveredSelection({ kind: 'hub', id: pHub.hub.hub_id })
                          }
                          onMouseLeave={() => setHoveredSelection(null)}
                          onClick={() => setSelection({ kind: 'hub', id: pHub.hub.hub_id })}
                          onDoubleClick={() => handleJump(pHub.hub.route)}
                        >
                          <circle
                            className={`ka-hub-circle${
                              pHub.hub.hub_kind === 'diary' ? ' ka-hub-circle--diary' : ''
                            }${isSelected ? ' ka-hub-circle--selected' : ''}`}
                            r={r}
                          />
                          <text className="ka-node-count-text" x={0} y={0}>
                            {pHub.hub.node_count}
                          </text>
                          {pHub.hub.open_issue_count > 0 ? (
                            <circle
                              className="ka-issue-dot"
                              cx={r * 0.72}
                              cy={-r * 0.72}
                              r={5.5}
                            />
                          ) : null}
                          {pHub.hub.formula_count > 0 ? (
                            <text
                              className="ka-formula-badge"
                              x={-r * 0.74}
                              y={-r * 0.72}
                            >
                              ∑
                            </text>
                          ) : null}
                          <text className="ka-node-caption" x={0} y={r + 15}>
                            {truncateLabel(pHub.hub.title, 16)}
                          </text>
                        </g>
                      );
                    })}
                  </g>
                </svg>

                <div className="ka-stage-controls" aria-label="谱系画布缩放控制">
                  <button
                    type="button"
                    aria-label="缩小谱系视图"
                    onClick={() => setZoom((z) => Math.max(0.55, Math.round(z * 0.88 * 100) / 100))}
                  >
                    −
                  </button>
                  <button
                    type="button"
                    aria-label="重置谱系视角"
                    onClick={resetCamera}
                  >
                    {Math.round(zoom * 100)}%
                  </button>
                  <button
                    type="button"
                    aria-label="放大谱系视图"
                    onClick={() => setZoom((z) => Math.min(2.4, Math.round(z * 1.14 * 100) / 100))}
                  >
                    +
                  </button>
                </div>

                <div className="ka-stage-legend" aria-hidden="true">
                  <span className="ka-legend-item">
                    <i className="ka-legend-swatch ka-legend-swatch--gold" />
                    共引文献桥接
                  </span>
                  <span className="ka-legend-item">
                    <i className="ka-legend-swatch ka-legend-swatch--concept" />
                    共享概念桥接
                  </span>
                  <span className="ka-legend-item">
                    <i className="ka-legend-dot" />
                    含未闭环问题
                  </span>
                  <span className="ka-legend-item">双击圆盘直达画板</span>
                </div>
              </>
            ) : (
              <div className="ka-empty-stage" data-testid="knowledge-atlas-empty">
                <strong>当前筛选条件下暂无匹配的画板或共引文献</strong>
                <span>可切换至「全部谱系」或清空筛选词查看全量思考图谱</span>
              </div>
            )}
          </div>

          <aside className="ka-inspector" data-testid="knowledge-atlas-inspector">
            {selectedHub ? (
              <>
                <div className="ka-inspector-head">
                  <div className="ka-inspector-kicker">
                    <span className={`ka-badge${selectedHub.hub_kind === 'diary' ? ' ka-badge--teal' : ''}`}>
                      {selectedHub.hub_kind === 'board' ? '独立思考画板' : '日记思考图谱'}
                    </span>
                    {selectedHub.archived ? <span className="ka-badge">已归档</span> : null}
                  </div>
                  <h3>{selectedHub.title}</h3>
                  <button
                    type="button"
                    className="ka-primary-open-btn"
                    data-testid="atlas-open-board-btn"
                    onClick={() => handleJump(selectedHub.route)}
                  >
                    进入该画板 →
                  </button>
                </div>

                <div className="ka-metrics-grid">
                  <div className="ka-metric-box">
                    <strong>{selectedHub.node_count}</strong>
                    <span>语义卡片</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedHub.conclusion_count}</strong>
                    <span>已沉淀结论</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedHub.open_issue_count}</strong>
                    <span>未闭环问题</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedHub.formula_count}</strong>
                    <span>公式推导</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedHub.cited_doc_count}</strong>
                    <span>挂载文献</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedHub.shared_bridge_count}</strong>
                    <span>跨画板桥接</span>
                  </div>
                </div>

                {selectedHub.concepts.length > 0 ? (
                  <section className="ka-section">
                    <h4 className="ka-section-title">
                      <span>核心领域概念（点击筛选同主题画板）</span>
                    </h4>
                    <div className="ka-concept-pills">
                      {selectedHub.concepts.map((concept) => (
                        <button
                          key={concept}
                          type="button"
                          className="ka-concept-pill"
                          onClick={() => setQuery((prev) => (prev === concept ? '' : concept))}
                        >
                          #{concept}
                        </button>
                      ))}
                    </div>
                  </section>
                ) : null}

                {selectedHubBridges.length > 0 ? (
                  <section className="ka-section">
                    <h4 className="ka-section-title">
                      <span>跨画板关联与共引桥接</span>
                      <span>{selectedHubBridges.length}</span>
                    </h4>
                    <ul className="ka-item-list">
                      {selectedHubBridges.slice(0, 6).map(({ bridge, peer }) => (
                        <li key={bridge.edge_id} className="ka-item-card">
                          <div className="ka-item-card-top">
                            <span
                              className={`ka-badge${
                                bridge.bridge_kind === 'subboard'
                                  ? ' ka-badge--teal'
                                  : bridge.shared_doc_titles.length > 0
                                    ? ' ka-badge--gold'
                                    : ''
                              }`}
                            >
                              {bridge.bridge_kind === 'subboard'
                                ? '🧭 父子专题拆分'
                                : bridge.bridge_kind === 'hybrid'
                                  ? '共引 + 概念'
                                  : bridge.bridge_kind === 'co_citation'
                                    ? '共引文献'
                                    : '共享概念'}
                            </span>
                            <div style={{ display: 'flex', gap: '4px' }}>
                              <button
                                type="button"
                                className="ka-mini-link-btn"
                                onClick={() => setSelection({ kind: 'hub', id: peer.hub_id })}
                              >
                                聚焦
                              </button>
                              <button
                                type="button"
                                className="ka-mini-link-btn"
                                onClick={() => handleJump(peer.route)}
                              >
                                直达 →
                              </button>
                            </div>
                          </div>
                          <div className="ka-item-card-title">{peer.title}</div>
                          {bridge.shared_doc_titles.length > 0 ? (
                            <div className="ka-item-card-sub">
                              共引文献：{bridge.shared_doc_titles.join('、')}
                            </div>
                          ) : null}
                          {bridge.shared_concepts.length > 0 ? (
                            <div className="ka-item-card-sub">
                              共享概念：{bridge.shared_concepts.join(' · ')}
                            </div>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </section>
                ) : null}

                {selectedHub.cited_docs.length > 0 ? (
                  <section className="ka-section">
                    <h4 className="ka-section-title">
                      <span>已挂载参考文献</span>
                      <span>{selectedHub.cited_docs.length}</span>
                    </h4>
                    <ul className="ka-item-list">
                      {selectedHub.cited_docs.map((doc) => (
                        <li key={doc.doc_id} className="ka-item-card">
                          <div className="ka-item-card-top">
                            <span className="ka-badge ka-badge--gold">
                              📚 {KB_MODE_LABELS[doc.kb_mode] ?? doc.kb_mode}
                            </span>
                            <div style={{ display: 'flex', gap: '4px' }}>
                              {layout?.docById.has(doc.doc_id) ? (
                                <button
                                  type="button"
                                  className="ka-mini-link-btn"
                                  onClick={() => setSelection({ kind: 'doc', id: doc.doc_id })}
                                >
                                  查看共引
                                </button>
                              ) : null}
                              <button
                                type="button"
                                className="ka-mini-link-btn"
                                onClick={() => handleJump(doc.route)}
                              >
                                ↗ 引用卡
                              </button>
                            </div>
                          </div>
                          <div className="ka-item-card-title">{doc.title}</div>
                        </li>
                      ))}
                    </ul>
                  </section>
                ) : null}

                {selectedHub.highlights.length > 0 ? (
                  <section className="ka-section">
                    <h4 className="ka-section-title">
                      <span>精选结论、公式与未闭环问题</span>
                      <span>{selectedHub.highlights.length}</span>
                    </h4>
                    <ul className="ka-item-list">
                      {selectedHub.highlights.map((hl) => (
                        <li key={hl.node_id} className="ka-item-card">
                          <div className="ka-item-card-top">
                            <span
                              className={`ka-badge${
                                hl.is_open_issue
                                  ? ' ka-badge--danger'
                                  : hl.kind === 'formula' || hl.latex
                                    ? ' ka-badge--teal'
                                    : ''
                              }`}
                            >
                              {hl.is_open_issue
                                ? '未闭环问题'
                                : hl.tag || KIND_LABELS[hl.kind] || hl.kind}
                            </span>
                            <button
                              type="button"
                              className="ka-mini-link-btn"
                              data-testid={`atlas-jump-card-${hl.node_id}`}
                              onClick={() => handleJump(hl.route)}
                            >
                              ↗ 直达卡片
                            </button>
                          </div>
                          <div className="ka-item-card-title">{hl.label}</div>
                          {hl.latex ? <code className="ka-latex-code">{hl.latex}</code> : null}
                        </li>
                      ))}
                    </ul>
                  </section>
                ) : null}
              </>
            ) : selectedDoc ? (
              <>
                <div className="ka-inspector-head">
                  <div className="ka-inspector-kicker">
                    <span className="ka-badge ka-badge--gold">
                      📚 {selectedDoc.is_co_cited ? '跨画板共引文献' : '已挂载参考文献'}
                    </span>
                    <span>{KB_MODE_LABELS[selectedDoc.kb_mode] ?? selectedDoc.kb_mode}</span>
                  </div>
                  <h3>{selectedDoc.title}</h3>
                  <button
                    type="button"
                    className="ka-primary-open-btn"
                    onClick={() => handleJump('/inbox')}
                  >
                    前往资料库查看原文 →
                  </button>
                </div>

                <div className="ka-metrics-grid">
                  <div className="ka-metric-box">
                    <strong>{selectedDoc.cited_hub_count}</strong>
                    <span>引用画板数</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedDoc.citations.length}</strong>
                    <span>节点引用锚点</span>
                  </div>
                  <div className="ka-metric-box">
                    <strong>{selectedDoc.source_kind === 'file' ? '文件' : '粘贴'}</strong>
                    <span>导入来源</span>
                  </div>
                </div>

                <section className="ka-section">
                  <h4 className="ka-section-title">
                    <span>跨画板引用对照表</span>
                    <span>{selectedDoc.citations.length}</span>
                  </h4>
                  <ul className="ka-item-list">
                    {selectedDoc.citations.map((cit, index) => (
                      <li
                        key={`${cit.hub_id}:${cit.node_id ?? index}`}
                        className="ka-item-card"
                      >
                        <div className="ka-item-card-top">
                          <span className="ka-badge">{cit.hub_title}</span>
                          <button
                            type="button"
                            className="ka-mini-link-btn"
                            data-testid={`atlas-doc-citation-jump-${index}`}
                            onClick={() => handleJump(cit.route)}
                          >
                            ↗ 直达引用卡
                          </button>
                        </div>
                        {cit.node_label ? (
                          <div className="ka-item-card-title">{cit.node_label}</div>
                        ) : null}
                        {cit.anchor_quote ? (
                          <div className="ka-item-card-sub">“{cit.anchor_quote}”</div>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                </section>
              </>
            ) : (
              <div className="ka-empty-stage">
                <strong>点击左侧任意思考画板或共引文献</strong>
                <span>查看跨画板共引关系并一键直达具体语义卡片</span>
              </div>
            )}
          </aside>
        </div>
      </div>
    </div>,
    document.body,
  );
}
