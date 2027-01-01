import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
  type WheelEvent as ReactWheelEvent,
} from 'react';
import { createPortal } from 'react-dom';
import {
  captureActiveTriggerElement,
  getFocusableElements,
  resolveFocusTrapTarget,
  restoreFocusTarget,
} from '../../ui/focusTrap';
import { isImeKeyEvent, readImeTimestamp } from '../../ui/ime';
import { recordLastEditedThinkingRoute } from '../writing/storageKeys';
import {
  createThinkingBoard,
  fetchWorkspaceKnowledgeAtlas,
  type AtlasBridgeEdge,
  type AtlasGraphHub,
  type WorkspaceKnowledgeAtlas,
} from './api';
import { FormulaRenderer } from './FormulaRenderer';
import {
  ATLAS_DOC_PILL_CO_CITED,
  ATLAS_DOC_PILL_SINGLE,
  ATLAS_STAGE_WIDTH,
  collectSelectionNeighborhood,
  computeKnowledgeAtlasLayout,
  computeVisibleAtlasLabelIds,
  groupAtlasDocCitationsByHub,
  measureAtlasLabelWidth,
  resolveAtlasDefaultSelection,
  resolveAtlasEmptyMode,
  truncateAtlasLabel,
  type AtlasLensMode,
  type AtlasSelection,
} from './knowledgeAtlasLayout';
import { formatKbModeLabel } from './types';
import './knowledge-atlas.css';

export interface KnowledgeAtlasModalProps {
  open: boolean;
  activeBoardId?: string | null;
  activeDiaryDate?: string | null;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  onNavigateRoute: (route: string) => void;
}

const DEFAULT_VISIBLE_CONCEPTS = 6;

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

export function KnowledgeAtlasModal({
  open,
  activeBoardId,
  activeDiaryDate,
  returnFocusRef,
  onClose,
  onNavigateRoute,
}: KnowledgeAtlasModalProps) {
  const [atlas, setAtlas] = useState<WorkspaceKnowledgeAtlas | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [lens, setLens] = useState<AtlasLensMode>('all');
  const [includeArchived, setIncludeArchived] = useState(false);
  const [hideIsolated, setHideIsolated] = useState(false);
  const [query, setQuery] = useState('');
  const [selection, setSelection] = useState<AtlasSelection>(null);
  const [hoveredSelection, setHoveredSelection] = useState<AtlasSelection>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [creatingBoard, setCreatingBoard] = useState(false);
  const [emptyActionError, setEmptyActionError] = useState('');
  const [showAllConcepts, setShowAllConcepts] = useState(false);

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
  const lastCompEndRef = useRef(0);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const modalRef = useRef<HTMLDivElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const jumpedRef = useRef(false);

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
    jumpedRef.current = false;
    previousFocusRef.current = captureActiveTriggerElement() ?? returnFocusRef?.current ?? null;
    const raf = requestAnimationFrame(() => searchInputRef.current?.focus());
    return () => {
      cancelAnimationFrame(raf);
      if (!jumpedRef.current) {
        const fallbackTrigger =
          returnFocusRef?.current ??
          document.querySelector<HTMLElement>(
            '[data-testid="desktop-open-atlas-btn"], [data-testid="web-open-atlas-btn"]',
          );
        restoreFocusTarget(previousFocusRef.current, fallbackTrigger);
      }
    };
  }, [open, returnFocusRef]);

  const layout = useMemo(() => {
    if (!atlas) return null;
    return computeKnowledgeAtlasLayout(atlas, { lens, query, hideIsolated });
  }, [atlas, lens, query, hideIsolated]);

  const maxZoom = useMemo(() => {
    if (!layout) return 2.6;
    return Math.max(2.6, Math.round((layout.width / ATLAS_STAGE_WIDTH) * 2.4 * 100) / 100);
  }, [layout]);

  useEffect(() => {
    if (!open) return;
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, [open, lens, hideIsolated, query]);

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

  const visibleLabels = useMemo(() => {
    if (!layout) {
      return {
        visibleHubIds: new Set<string>(),
        visibleDocIds: new Set<string>(),
        totalHubCount: 0,
        hiddenHubLabelCount: 0,
      };
    }
    return computeVisibleAtlasLabelIds(layout, {
      zoom,
      selection,
      hoveredSelection,
      activeHubIds: neighborhood.activeHubIds,
      activeDocIds: neighborhood.activeDocIds,
    });
  }, [layout, zoom, selection, hoveredSelection, neighborhood.activeHubIds, neighborhood.activeDocIds]);

  const orderedDocs = useMemo(() => {
    if (!layout) return [];
    const rank = (docId: string): number => {
      if (hoveredSelection?.kind === 'doc' && hoveredSelection.id === docId) return 3;
      if (selection?.kind === 'doc' && selection.id === docId) return 2;
      if (neighborhood.activeDocIds.has(docId)) return 1;
      return 0;
    };
    return [...layout.docs].sort((a, b) => rank(a.doc.doc_id) - rank(b.doc.doc_id));
  }, [layout, hoveredSelection, selection, neighborhood.activeDocIds]);

  const orderedHubs = useMemo(() => {
    if (!layout) return [];
    const rank = (hubId: string): number => {
      if (hoveredSelection?.kind === 'hub' && hoveredSelection.id === hubId) return 3;
      if (selection?.kind === 'hub' && selection.id === hubId) return 2;
      if (neighborhood.activeHubIds.has(hubId)) return 1;
      return 0;
    };
    return [...layout.hubs].sort((a, b) => rank(a.hub.hub_id) - rank(b.hub.hub_id));
  }, [layout, hoveredSelection, selection, neighborhood.activeHubIds]);

  const handleJump = useCallback(
    (route: string) => {
      jumpedRef.current = true;
      onNavigateRoute(route);
    },
    [onNavigateRoute],
  );

  const handleCreateFirstBoard = useCallback(async () => {
    if (creatingBoard) return;
    setCreatingBoard(true);
    setEmptyActionError('');
    try {
      const created = await createThinkingBoard();
      const route = `/write?board=${encodeURIComponent(created.board_id)}`;
      recordLastEditedThinkingRoute(route);
      handleJump(route);
    } catch (err: unknown) {
      setEmptyActionError(err instanceof Error ? err.message : '新建思考画板失败');
    } finally {
      setCreatingBoard(false);
    }
  }, [creatingBoard, handleJump]);

  const resetCamera = useCallback(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, []);

  const focusSelectedNode = useCallback(() => {
    if (!layout || !selection) return;
    const target =
      selection.kind === 'hub'
        ? layout.hubById.get(selection.id)
        : layout.docById.get(selection.id);
    if (!target) return;
    const targetZoom = Math.min(
      maxZoom,
      Math.max(1.35, Math.round((layout.width / ATLAS_STAGE_WIDTH) * 1.15 * 100) / 100),
    );
    setZoom(targetZoom);
    setPan({
      x: (layout.centerX - target.x) * targetZoom,
      y: (layout.centerY - target.y) * targetZoom,
    });
  }, [layout, selection, maxZoom]);

  const handleWheel = useCallback(
    (event: ReactWheelEvent<SVGSVGElement>) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.12 : 0.89;
      setZoom((prev) => Math.max(0.55, Math.min(maxZoom, Math.round(prev * factor * 100) / 100)));
    },
    [maxZoom],
  );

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

  const handlePointerMove = useCallback(
    (event: ReactPointerEvent<SVGSVGElement>) => {
      const drag = dragRef.current;
      if (!drag || drag.pointerId !== event.pointerId) return;
      const dx = event.clientX - drag.startX;
      const dy = event.clientY - drag.startY;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) drag.moved = true;
      const rect = event.currentTarget.getBoundingClientRect();
      const svgUnitsPerPx =
        layout && rect.width > 0 && rect.height > 0
          ? Math.max(layout.width / rect.width, layout.height / rect.height)
          : 1;
      setPan({
        x: drag.originPanX + dx * svgUnitsPerPx,
        y: drag.originPanY + dy * svgUnitsPerPx,
      });
    },
    [layout],
  );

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

  const groupedDocCitations = useMemo(
    () => (selectedDoc ? groupAtlasDocCitationsByHub(selectedDoc.citations) : []),
    [selectedDoc],
  );

  useEffect(() => {
    setShowAllConcepts(false);
  }, [selectedHub?.hub_id]);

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
  const emptyMode = resolveAtlasEmptyMode(atlas);
  const stageWidth = layout?.width ?? ATLAS_STAGE_WIDTH;
  const stageHeight = layout?.height ?? 600;
  const stageCx = layout?.centerX ?? stageWidth * 0.5;
  const stageCy = layout?.centerY ?? stageHeight * 0.5;
  const transformAttr = `translate(${pan.x.toFixed(1)} ${pan.y.toFixed(1)}) translate(${stageCx} ${stageCy}) scale(${zoom}) translate(${-stageCx} ${-stageCy})`;
  const denseBridges = Boolean(layout && layout.bridges.length > 40);
  const canToggleHideIsolated = Boolean(
    summary && summary.isolated_hub_count > 0 && summary.total_hubs > summary.isolated_hub_count,
  );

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
        tabIndex={-1}
        className="ka-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="knowledge-atlas-title"
        data-testid="knowledge-atlas-modal"
        onKeyDown={(event) => {
          if (
            isImeKeyEvent(event, {
              composing: composingRef.current,
              lastCompositionEndAt: lastCompEndRef.current,
            })
          ) {
            return;
          }
          if (event.key === 'Escape') {
            event.preventDefault();
            event.stopPropagation();
            onClose();
            return;
          }
          if (event.key === 'Tab' && modalRef.current) {
            const focusables = getFocusableElements(modalRef.current);
            const target = resolveFocusTrapTarget(
              focusables,
              document.activeElement,
              event.shiftKey,
              modalRef.current,
            );
            if (target) {
              event.preventDefault();
              target.focus();
            }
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
              共引文献网络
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
            <button
              type="button"
              className="ka-lens-btn"
              data-testid="atlas-lens-conclusions"
              aria-pressed={lens === 'conclusions'}
              onClick={() => setLens('conclusions')}
            >
              结论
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
                lastCompEndRef.current = readImeTimestamp();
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
                  viewBox={`0 0 ${layout.width} ${layout.height}`}
                  onWheel={handleWheel}
                  onPointerDown={handlePointerDown}
                  onPointerMove={handlePointerMove}
                  onPointerUp={handlePointerUp}
                >
                  <g transform={transformAttr}>
                    {layout.orbitGuides.map((guide, idx) => (
                      <ellipse
                        key={`orbit-${idx}-${guide.rx}-${guide.ry}`}
                        className="ka-orbit-guide"
                        cx={layout.centerX}
                        cy={layout.centerY}
                        rx={guide.rx}
                        ry={guide.ry}
                      />
                    ))}

                    {/* 跨画板共引与概念桥接曲线 */}
                    {layout.bridges.map((br) => {
                      const active = !hasFocusDimming || neighborhood.activeBridgeIds.has(br.edge.edge_id);
                      const isStrongBridge = br.edge.bridge_kind !== 'concept';
                      const bridgeOpacity = denseBridges
                        ? active
                          ? hasFocusDimming
                            ? 0.86
                            : isStrongBridge
                              ? 0.52
                              : 0.22
                          : isStrongBridge
                            ? 0.16
                            : 0.08
                        : active
                          ? 0.84
                          : 0.18;
                      return (
                        <path
                          key={br.edge.edge_id}
                          className={`ka-bridge-path ka-bridge-path--${br.edge.bridge_kind}`}
                          d={br.pathD}
                          strokeWidth={br.strokeWidth}
                          opacity={bridgeOpacity}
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
                          opacity={active ? 0.78 : 0.16}
                        />
                      );
                    })}

                    {/* 共引文献核心锚点（按选中/悬停 z-order 置顶渲染） */}
                    {orderedDocs.map((pDoc) => {
                      const isSelected =
                        selection?.kind === 'doc' && selection.id === pDoc.doc.doc_id;
                      const active =
                        !hasFocusDimming || neighborhood.activeDocIds.has(pDoc.doc.doc_id);
                      const showCaption = visibleLabels.visibleDocIds.has(pDoc.doc.doc_id);
                      const pill = pDoc.doc.is_co_cited
                        ? ATLAS_DOC_PILL_CO_CITED
                        : ATLAS_DOC_PILL_SINGLE;
                      const caption = truncateAtlasLabel(pDoc.doc.title, 15);
                      const captionW = measureAtlasLabelWidth(caption, 11);
                      const captionH = 16;
                      const captionY =
                        pDoc.labelPlacement === 'above'
                          ? -(pill.h / 2 + 12)
                          : pill.h / 2 + 13;
                      return (
                        <g
                          key={`doc:${pDoc.doc.doc_id}`}
                          className={`ka-node-group${active ? '' : ' ka-node-group--dimmed'}`}
                          data-atlas-node="true"
                          data-testid={`atlas-doc-node-${pDoc.doc.doc_id}`}
                          transform={`translate(${pDoc.x} ${pDoc.y})`}
                          onMouseEnter={() =>
                            setHoveredSelection({ kind: 'doc', id: pDoc.doc.doc_id })
                          }
                          onMouseLeave={() => setHoveredSelection(null)}
                          onClick={() => setSelection({ kind: 'doc', id: pDoc.doc.doc_id })}
                        >
                          <title>{pDoc.doc.title}</title>
                          <rect
                            className={`ka-doc-pill${isSelected ? ' ka-doc-pill--selected' : ''}`}
                            x={-pill.w / 2}
                            y={-pill.h / 2}
                            width={pill.w}
                            height={pill.h}
                            rx={8}
                          />
                          <text className="ka-node-count-text" x={0} y={0}>
                            引 ×{pDoc.doc.cited_hub_count}
                          </text>
                          {showCaption ? (
                            <>
                              <rect
                                className="ka-caption-bg"
                                x={-captionW / 2}
                                y={captionY - captionH / 2}
                                width={captionW}
                                height={captionH}
                                rx={4}
                              />
                              <text className="ka-doc-caption" x={0} y={captionY}>
                                {caption}
                              </text>
                            </>
                          ) : null}
                        </g>
                      );
                    })}

                    {/* 思考画板与日记图谱节点（按选中/悬停 z-order 置顶渲染） */}
                    {orderedHubs.map((pHub) => {
                      const isSelected =
                        selection?.kind === 'hub' && selection.id === pHub.hub.hub_id;
                      const active =
                        !hasFocusDimming || neighborhood.activeHubIds.has(pHub.hub.hub_id);
                      const showCaption = visibleLabels.visibleHubIds.has(pHub.hub.hub_id);
                      const r = pHub.radius;
                      const caption = truncateAtlasLabel(pHub.hub.title, 16);
                      const captionW = measureAtlasLabelWidth(caption, 11.5);
                      const captionH = 18;
                      const captionY =
                        pHub.labelPlacement === 'above' ? -(r + 14) : r + 15;
                      return (
                        <g
                          key={`hub:${pHub.hub.hub_id}`}
                          className={`ka-node-group${active ? '' : ' ka-node-group--dimmed'}`}
                          data-atlas-node="true"
                          data-testid={`atlas-hub-node-${pHub.hub.hub_id}`}
                          transform={`translate(${pHub.x} ${pHub.y})`}
                          onMouseEnter={() =>
                            setHoveredSelection({ kind: 'hub', id: pHub.hub.hub_id })
                          }
                          onMouseLeave={() => setHoveredSelection(null)}
                          onClick={() => setSelection({ kind: 'hub', id: pHub.hub.hub_id })}
                          onDoubleClick={() => handleJump(pHub.hub.route)}
                        >
                          <title>{pHub.hub.title}</title>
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
                            <>
                              <circle
                                className="ka-formula-badge-bg"
                                cx={-r * 0.74}
                                cy={-r * 0.72}
                                r={7}
                              />
                              <text
                                className="ka-formula-badge"
                                x={-r * 0.74}
                                y={-r * 0.72}
                              >
                                ∑
                              </text>
                            </>
                          ) : null}
                          {showCaption ? (
                            <>
                              <rect
                                className="ka-caption-bg"
                                x={-captionW / 2}
                                y={captionY - captionH / 2}
                                width={captionW}
                                height={captionH}
                                rx={5}
                              />
                              <text className="ka-node-caption" x={0} y={captionY}>
                                {caption}
                              </text>
                            </>
                          ) : null}
                        </g>
                      );
                    })}
                  </g>
                </svg>

                {visibleLabels.hiddenHubLabelCount > 0 ? (
                  <div className="ka-density-hint" data-testid="atlas-density-hint">
                    高密度视图已精简 {visibleLabels.hiddenHubLabelCount} 个次要标题 · 悬停或放大查看全部
                  </div>
                ) : null}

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
                    onClick={() => setZoom((z) => Math.min(maxZoom, Math.round(z * 1.14 * 100) / 100))}
                  >
                    +
                  </button>
                  {selection ? (
                    <button
                      type="button"
                      data-testid="atlas-focus-selected-btn"
                      aria-label="定位当前选中节点"
                      onClick={focusSelectedNode}
                    >
                      定位
                    </button>
                  ) : null}
                  {canToggleHideIsolated ? (
                    <button
                      type="button"
                      className={hideIsolated ? 'ka-stage-ctrl-active' : undefined}
                      data-testid="atlas-toggle-hide-isolated"
                      aria-pressed={hideIsolated}
                      aria-label="仅看有关联的画板"
                      onClick={() => setHideIsolated((prev) => !prev)}
                    >
                      {hideIsolated ? '已隐孤立' : '仅关联'}
                    </button>
                  ) : null}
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
            ) : emptyMode === 'workspace_empty' ? (
              <div className="ka-empty-stage" data-testid="knowledge-atlas-empty">
                <strong>尚未建立任何思考画板或引用文献</strong>
                <span>
                  新建第一张思考画板，或在资料库导入文献并挂载到语义卡片后，这里会自动织成跨画板共引网络。
                  {!includeArchived ? ' 若曾归档旧画板，可切换上方「隐藏归档」。' : ''}
                </span>
                <div className="ka-empty-actions">
                  <button
                    type="button"
                    className="ka-empty-action-btn"
                    data-testid="atlas-empty-create-board-btn"
                    disabled={creatingBoard}
                    onClick={() => void handleCreateFirstBoard()}
                  >
                    {creatingBoard ? '正在新建…' : '新建思考画板'}
                  </button>
                  <button
                    type="button"
                    className="ka-lens-btn"
                    data-testid="atlas-empty-open-inbox-btn"
                    onClick={() => handleJump('/inbox')}
                  >
                    前往资料库导入文献
                  </button>
                </div>
                {emptyActionError ? (
                  <p className="ka-empty-error" role="alert">
                    {emptyActionError}
                  </p>
                ) : null}
              </div>
            ) : (
              <div className="ka-empty-stage" data-testid="knowledge-atlas-empty">
                <strong>当前筛选条件下暂无匹配的画板或共引文献</strong>
                <span>可切换至「全部谱系」或清空筛选词查看全量思考图谱</span>
                <div className="ka-empty-actions">
                  <button
                    type="button"
                    className="ka-lens-btn"
                    data-testid="atlas-empty-reset-filter-btn"
                    onClick={() => {
                      setLens('all');
                      setQuery('');
                      setHideIsolated(false);
                    }}
                  >
                    重置为全部谱系
                  </button>
                </div>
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
                      {(showAllConcepts
                        ? selectedHub.concepts
                        : selectedHub.concepts.slice(0, DEFAULT_VISIBLE_CONCEPTS)
                      ).map((concept) => (
                        <button
                          key={concept}
                          type="button"
                          className="ka-concept-pill"
                          onClick={() => setQuery((prev) => (prev === concept ? '' : concept))}
                        >
                          #{concept}
                        </button>
                      ))}
                      {selectedHub.concepts.length > DEFAULT_VISIBLE_CONCEPTS ? (
                        <button
                          type="button"
                          className="ka-concept-pill ka-concept-pill--toggle"
                          aria-expanded={showAllConcepts}
                          onClick={() => setShowAllConcepts((prev) => !prev)}
                        >
                          {showAllConcepts
                            ? '收起'
                            : `+${selectedHub.concepts.length - DEFAULT_VISIBLE_CONCEPTS} 展开`}
                        </button>
                      ) : null}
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
                                ? '父子专题拆分'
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
                              {formatKbModeLabel(doc.kb_mode) ?? doc.kb_mode}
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
                          {hl.latex ? (
                            <div className="ka-latex-code">
                              <FormulaRenderer latex={hl.latex} displayMode={false} compact />
                            </div>
                          ) : null}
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
                      {selectedDoc.is_co_cited ? '跨画板共引文献' : '已挂载参考文献'}
                    </span>
                    <span>{formatKbModeLabel(selectedDoc.kb_mode) ?? selectedDoc.kb_mode}</span>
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
                    <span>
                      {groupedDocCitations.length} 画板 · {selectedDoc.citations.length} 处
                    </span>
                  </h4>
                  <ul className="ka-item-list">
                    {groupedDocCitations.map((group) => (
                      <li key={group.hubId} className="ka-item-card">
                        <div className="ka-citation-group-head">
                          <span className="ka-badge ka-citation-group-title">
                            {group.hubTitle}
                          </span>
                          <div className="ka-citation-group-meta">
                            <span className="ka-citation-group-count">
                              {group.citations.length} 处
                            </span>
                            {layout?.hubById.has(group.hubId) ? (
                              <button
                                type="button"
                                className="ka-mini-link-btn"
                                onClick={() => setSelection({ kind: 'hub', id: group.hubId })}
                              >
                                聚焦
                              </button>
                            ) : null}
                          </div>
                        </div>
                        <ul className="ka-citation-sublist">
                          {group.citations.map(({ citation: cit, originalIndex }) => (
                            <li
                              key={`${group.hubId}:${cit.node_id ?? originalIndex}`}
                              className="ka-citation-subitem"
                            >
                              <div className="ka-citation-subitem-body">
                                {cit.node_label ? (
                                  <div className="ka-item-card-title">{cit.node_label}</div>
                                ) : null}
                                {cit.anchor_quote ? (
                                  <div className="ka-item-card-sub">“{cit.anchor_quote}”</div>
                                ) : null}
                              </div>
                              <button
                                type="button"
                                className="ka-mini-link-btn"
                                data-testid={`atlas-doc-citation-jump-${originalIndex}`}
                                onClick={() => handleJump(cit.route)}
                              >
                                ↗ 直达引用卡
                              </button>
                            </li>
                          ))}
                        </ul>
                      </li>
                    ))}
                  </ul>
                </section>
              </>
            ) : emptyMode === 'workspace_empty' ? (
              <div className="ka-empty-stage">
                <strong>暂无可检视的知识节点</strong>
                <span>创建画板并沉淀结论、公式或文献引用后，可在此查看关联并直达卡片</span>
              </div>
            ) : (
              <div className="ka-empty-stage">
                <strong>点击左侧画板或共引文献</strong>
                <span>查看跨画板共引关系，一键直达对应语义卡片</span>
              </div>
            )}
          </aside>
        </div>
      </div>
    </div>,
    document.body,
  );
}
