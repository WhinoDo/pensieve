import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { motion, useReducedMotion } from 'motion/react';
import { apiURL } from '../../api/base';
import { isObject } from '../../types/guards';
import { errorMessage } from '../../ui/errors';
import { isImeKeyEvent } from '../../ui/ime';
import { EASE_OUT_EXPO } from '../../ui/motion';
import { FormulaRenderer } from '../thinking/FormulaRenderer';
import { DEV_STATUS_META, type ThinkingNode } from '../thinking/types';
import {
  CARD_KIND_LABELS,
  CONFLICT_REASON_META,
  assembleMergedConflictGraph,
  createDefaultConflictSelection,
  formatChangedFieldLabel,
  type ConflictMergeSelection,
  type LiteConflictPreviewData,
  type LiteConflictResolution,
  type LiteSyncConflictItem,
  type ModifiedCardChoice,
  type ResolveLiteConflictPayload,
  type ResolveLiteConflictResult,
} from './liteConflictMerge';
import './lite-conflict-resolver.css';

function extractErrorDetail(body: unknown, fallback: string): string {
  if (isObject(body) && 'detail' in body) {
    const detail = body.detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (isObject(detail) && typeof detail.message === 'string' && detail.message.trim()) {
      return detail.message;
    }
  }
  return fallback;
}

async function conflictApiRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(apiURL(url), {
    ...init,
    credentials: 'same-origin',
    headers: {
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init?.headers ?? {}),
    },
  });
  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!res.ok) {
    throw new Error(extractErrorDetail(parsed, `请求失败（HTTP ${res.status}）`));
  }
  return parsed as T;
}

const INLINE_MATH_SEGMENT_RE = /(\$\$[\s\S]+?\$\$|\$[^$\n]+?\$)/g;

function renderTextWithInlineMath(raw: string) {
  if (!raw.includes('$')) return raw;
  const parts = raw.split(INLINE_MATH_SEGMENT_RE);
  if (parts.length <= 1) return raw;
  return parts.map((seg, idx) => {
    if (!seg) return null;
    if (
      (seg.startsWith('$$') && seg.endsWith('$$') && seg.length > 4) ||
      (seg.startsWith('$') && seg.endsWith('$') && seg.length > 2)
    ) {
      return (
        <FormulaRenderer
          key={`math-${idx}`}
          latex={seg}
          displayMode={false}
          compact
        />
      );
    }
    return <span key={`txt-${idx}`}>{seg}</span>;
  });
}

function ConflictCardBodyContent({ node }: { node: ThinkingNode }) {
  const hasDedicatedLatex = typeof node.latex === 'string' && node.latex.trim().length > 0;
  const hasAiReview = typeof node.ai_review === 'string' && node.ai_review.trim().length > 0;
  const cleanReview = hasAiReview
    ? node.ai_review!.trim().replace(/^AI\s*评价[：:]\s*/i, '')
    : '';
  return (
    <>
      <p className="ps-conflict-card-label">
        {hasDedicatedLatex ? node.label : renderTextWithInlineMath(node.label)}
      </p>
      {hasDedicatedLatex ? (
        <div className="ps-conflict-card-formula">
          <FormulaRenderer latex={node.latex} displayMode={false} compact />
        </div>
      ) : null}
      {cleanReview ? (
        <div className="ps-conflict-card-ai-review">
          <span className="ps-conflict-card-ai-review-kicker">AI 评价：</span>
          {renderTextWithInlineMath(cleanReview)}
        </div>
      ) : null}
      {node.note ? (
        <p className="ps-conflict-card-note">{renderTextWithInlineMath(node.note)}</p>
      ) : null}
    </>
  );
}

function CardMiniMeta({ node }: { node: ThinkingNode }) {
  const ds = node.dev_status ? DEV_STATUS_META[node.dev_status] : null;
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, alignItems: 'center' }}>
      <span className="ps-badge">
        {node.icon ? `${node.icon} ` : ''}
        {CARD_KIND_LABELS[node.kind] ?? node.kind}
      </span>
      {node.tag ? <span className="ps-badge">{node.tag}</span> : null}
      {ds ? (
        <span className="ps-badge ps-badge--issue">
          {ds.icon} {ds.label}
        </span>
      ) : null}
      {node.ref_doc_ids && node.ref_doc_ids.length > 0 ? (
        <span className="ps-badge">{node.ref_doc_ids.length} 篇文献</span>
      ) : null}
    </div>
  );
}

export interface LiteConflictResolverModalProps {
  open: boolean;
  conflicts: LiteSyncConflictItem[];
  initialConflictId?: string | null;
  onClose: () => void;
  onResolved: (result: ResolveLiteConflictResult) => void;
  onTriggerSync?: () => Promise<void>;
}

export function LiteConflictResolverModal({
  open,
  conflicts,
  initialConflictId,
  onClose,
  onResolved,
  onTriggerSync,
}: LiteConflictResolverModalProps) {
  const reduced = useReducedMotion();
  const [selectedConflictId, setSelectedConflictId] = useState<string | null>(
    initialConflictId ?? conflicts[0]?.conflict_id ?? null,
  );
  const [preview, setPreview] = useState<LiteConflictPreviewData | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selection, setSelection] = useState<ConflictMergeSelection>({
    includedDesktopOnlyIds: new Set(),
    includedLiteOnlyIds: new Set(),
    modifiedChoices: {},
  });
  const [mergedTitle, setMergedTitle] = useState('');
  const [mergedBody, setMergedBody] = useState('');
  const dialogRef = useRef<HTMLDivElement>(null);
  const originFocusRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (!open) return;
    originFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const raf = window.requestAnimationFrame(() => {
      const root = dialogRef.current;
      if (!root) return;
      if (root.contains(document.activeElement)) return;
      const firstFocusable = root.querySelector<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      if (firstFocusable) firstFocusable.focus();
      else root.focus();
    });
    return () => {
      window.cancelAnimationFrame(raf);
      const prev = originFocusRef.current;
      if (prev && prev.isConnected) {
        window.requestAnimationFrame(() => prev.focus());
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    if (initialConflictId && conflicts.some((c) => c.conflict_id === initialConflictId)) {
      setSelectedConflictId(initialConflictId);
    } else if (conflicts.length > 0 && !conflicts.some((c) => c.conflict_id === selectedConflictId)) {
      setSelectedConflictId(conflicts[0]?.conflict_id ?? null);
    }
  }, [open, initialConflictId, conflicts, selectedConflictId]);

  const loadPreview = useCallback(async (conflictId: string) => {
    setLoading(true);
    setError(null);
    try {
      const data = await conflictApiRequest<LiteConflictPreviewData>(
        `/api/thinking/lite-conflicts/${encodeURIComponent(conflictId)}/preview`,
      );
      setPreview(data);
      setSelection(createDefaultConflictSelection(data));
      setMergedTitle(data.suggested_merge.title);
      setMergedBody(data.suggested_merge.body);
    } catch (cause) {
      setError(errorMessage(cause));
      setPreview(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open || !selectedConflictId) return;
    void loadPreview(selectedConflictId);
  }, [open, selectedConflictId, loadPreview]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event)) return;
      if (event.key === 'Escape' && !submitting) {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === 'Tab' && dialogRef.current) {
        const focusables = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        ).filter((el) => el.offsetParent !== null);
        if (focusables.length === 0) return;
        const first = focusables[0]!;
        const last = focusables[focusables.length - 1]!;
        if (event.shiftKey && (document.activeElement === first || !dialogRef.current.contains(document.activeElement))) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, submitting, onClose]);

  const liveMergedGraph = useMemo(() => {
    if (!preview || preview.conflict.reason !== 'both_modified') {
      return { nodes: [], edges: [] };
    }
    return assembleMergedConflictGraph(
      preview.desktop.graph,
      preview.lite.graph,
      selection,
      mergedBody,
    );
  }, [preview, selection, mergedBody]);

  const toggleDesktopOnlyCard = useCallback((nodeId: string) => {
    setSelection((prev) => {
      const next = new Set(prev.includedDesktopOnlyIds);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return { ...prev, includedDesktopOnlyIds: next };
    });
  }, []);

  const toggleLiteOnlyCard = useCallback((nodeId: string) => {
    setSelection((prev) => {
      const next = new Set(prev.includedLiteOnlyIds);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return { ...prev, includedLiteOnlyIds: next };
    });
  }, []);

  const setModifiedCardChoice = useCallback((nodeId: string, choice: ModifiedCardChoice) => {
    setSelection((prev) => ({
      ...prev,
      modifiedChoices: {
        ...prev.modifiedChoices,
        [nodeId]: choice,
      },
    }));
  }, []);

  const setAllModifiedCardChoices = useCallback(
    (choice: ModifiedCardChoice) => {
      if (!preview) return;
      const nextChoices: Record<string, ModifiedCardChoice> = {};
      for (const item of preview.diff.modified_cards) {
        nextChoices[item.node_id] = choice;
      }
      setSelection((prev) => ({ ...prev, modifiedChoices: nextChoices }));
    },
    [preview],
  );

  const handleResolve = useCallback(
    async (resolution: LiteConflictResolution) => {
      if (!preview) return;
      setSubmitting(true);
      setError(null);
      try {
        const payload: ResolveLiteConflictPayload = {
          resolution,
          expected_conflict_revision: preview.conflict.conflict_revision,
        };
        if (preview.conflict.reason === 'both_modified') {
          payload.expected_desktop_state_token = preview.conflict.desktop_state_token;
        }
        if (resolution === 'merged') {
          payload.title = mergedTitle.trim() || preview.suggested_merge.title;
          payload.body = mergedBody;
          payload.mood = preview.suggested_merge.mood;
          payload.energy = preview.suggested_merge.energy;
          payload.graph = liveMergedGraph;
        }
        const result = await conflictApiRequest<ResolveLiteConflictResult>(
          `/api/thinking/lite-conflicts/${encodeURIComponent(preview.conflict.conflict_id)}/resolve`,
          {
            method: 'POST',
            body: JSON.stringify(payload),
          },
        );
        onResolved(result);
      } catch (cause) {
        setError(errorMessage(cause));
      } finally {
        setSubmitting(false);
      }
    },
    [preview, mergedTitle, mergedBody, liveMergedGraph, onResolved],
  );

  if (!open) return null;

  const activeReason = preview?.conflict.reason ?? 'both_modified';
  const reasonMeta = CONFLICT_REASON_META[activeReason];
  const hasUnresolvedDocs = (preview?.lite.unresolved_lite_doc_ids.length ?? 0) > 0;

  return (
    <div
      className="ps-conflict-backdrop"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <motion.div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="lite-conflict-workbench-title"
        data-testid="lite-conflict-resolver-modal"
        className="ps-conflict-dialog"
        initial={reduced ? false : { opacity: 0, scale: 0.985, y: 8 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
      >
        <header className="ps-conflict-header">
          <div className="ps-conflict-header-title">
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
              <h2 id="lite-conflict-workbench-title">离线插件副库冲突审阅与无损合流工作台</h2>
              <span className="ps-badge ps-badge--issue">{reasonMeta.badge}</span>
              {conflicts.length > 1 ? (
                <span className="ps-badge">待处理 {conflicts.length} 项</span>
              ) : null}
            </div>
            <p className="ps-conflict-header-sub">{reasonMeta.summary}</p>
          </div>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            {selectedConflictId ? (
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={loading || submitting}
                onClick={() => void loadPreview(selectedConflictId)}
              >
                刷新快照
              </button>
            ) : null}
            <button
              type="button"
              className="ps-btn ps-btn--ghost ps-btn--sm"
              disabled={submitting}
              onClick={onClose}
            >
              关闭
            </button>
          </div>
        </header>

        <div className="ps-conflict-layout">
          {conflicts.length > 1 ? (
            <aside className="ps-conflict-rail" aria-label="待解决冲突队列">
              {conflicts.map((item) => {
                const active = item.conflict_id === selectedConflictId;
                return (
                  <button
                    key={item.conflict_id}
                    type="button"
                    className="ps-conflict-rail-item"
                    data-active={active ? 'true' : undefined}
                    data-testid={`conflict-rail-item-${item.conflict_id}`}
                    onClick={() => setSelectedConflictId(item.conflict_id)}
                  >
                    <strong style={{ fontSize: 12.5 }}>
                      {item.source_title || item.target_board_id}
                    </strong>
                    <span style={{ fontSize: 11.5, color: 'var(--ps-text-muted)' }}>
                      {CONFLICT_REASON_META[item.reason]?.badge ?? item.reason}
                    </span>
                  </button>
                );
              })}
            </aside>
          ) : null}

          <div className="ps-conflict-body">
            {error ? (
              <div className="ps-banner ps-banner--error" role="alert">
                <span>{error}</span>
                {selectedConflictId ? (
                  <button
                    type="button"
                    className="ps-btn ps-btn--sm"
                    onClick={() => void loadPreview(selectedConflictId)}
                  >
                    重新读取最新版本
                  </button>
                ) : null}
              </div>
            ) : null}

            {loading && !preview ? (
              <p className="ps-section-desc" role="status" style={{ margin: 0 }}>
                正在加载双端检查点快照与三路卡片语义差异…
              </p>
            ) : preview && preview.conflict.reason === 'both_modified' ? (
              <>
                <div className="ps-conflict-metrics" data-testid="conflict-diff-metrics">
                  <span className="ps-conflict-metric-pill">
                    共同无变化 <strong>{preview.diff.shared_unchanged_count}</strong> 张
                  </span>
                  <span className="ps-conflict-metric-pill">
                    桌面独有{' '}
                    <strong>
                      {selection.includedDesktopOnlyIds.size}/{preview.diff.desktop_only_cards.length}
                    </strong>{' '}
                    张
                  </span>
                  <span className="ps-conflict-metric-pill">
                    插件新增{' '}
                    <strong>
                      {selection.includedLiteOnlyIds.size}/{preview.diff.lite_only_cards.length}
                    </strong>{' '}
                    张
                  </span>
                  <span className="ps-conflict-metric-pill">
                    同卡双端修改 <strong>{preview.diff.modified_cards.length}</strong> 张
                  </span>
                  <span
                    className="ps-conflict-metric-pill ps-conflict-metric-pill--accent"
                    data-testid="conflict-merged-total-badge"
                  >
                    合流预览：{liveMergedGraph.nodes.length} 张卡片 · {liveMergedGraph.edges.length} 条连线
                  </span>
                </div>

                {hasUnresolvedDocs ? (
                  <div className="ps-banner ps-banner--error" role="status">
                    <span>
                      插件分支包含尚未同步入库的离线文献（
                      <code>{preview.lite.unresolved_lite_doc_ids.join(', ')}</code>
                      ），请先触发副库同步补齐文献后再合入。
                    </span>
                    {onTriggerSync ? (
                      <button
                        type="button"
                        className="ps-btn ps-btn--sm"
                        disabled={submitting}
                        onClick={() => {
                          void onTriggerSync().then(() => {
                            if (selectedConflictId) void loadPreview(selectedConflictId);
                          });
                        }}
                      >
                        补同步文献
                      </button>
                    ) : null}
                  </div>
                ) : null}

                {preview.diff.modified_cards.length > 0 ? (
                  <section className="ps-conflict-section" aria-label="同卡双端修改逐卡裁决">
                    <div className="ps-conflict-section-head">
                      <h3>同卡双端修改（{preview.diff.modified_cards.length} 张，点击任一侧选择保留版本，文献挂载自动取并集）</h3>
                      <div style={{ display: 'flex', gap: 6 }}>
                        <button
                          type="button"
                          className="ps-btn ps-btn--ghost ps-btn--sm"
                          onClick={() => setAllModifiedCardChoices('desktop')}
                        >
                          全部取桌面版
                        </button>
                        <button
                          type="button"
                          className="ps-btn ps-btn--ghost ps-btn--sm"
                          data-testid="conflict-prefer-all-lite-btn"
                          onClick={() => setAllModifiedCardChoices('lite')}
                        >
                          全部取插件版
                        </button>
                      </div>
                    </div>

                    {preview.diff.modified_cards.map((item) => {
                      const choice = selection.modifiedChoices[item.node_id] ?? 'desktop';
                      return (
                        <div
                          key={item.node_id}
                          className="ps-conflict-mod-card"
                          data-testid={`conflict-modified-card-${item.node_id}`}
                        >
                          <div className="ps-conflict-mod-top">
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                              <code>{item.node_id}</code>
                              {item.changed_fields.map((field) => (
                                <span key={field} className="ps-badge ps-badge--issue">
                                  变更：{formatChangedFieldLabel(field)}
                                </span>
                              ))}
                            </div>
                            <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
                              当前选择：{choice === 'lite' ? '插件副库版本' : '桌面端版本'}
                            </span>
                          </div>

                          <div className="ps-conflict-compare-grid">
                            <div
                              role="button"
                              tabIndex={0}
                              className="ps-conflict-side-box"
                              data-selected={choice === 'desktop' ? 'true' : undefined}
                              data-testid={`conflict-card-choice-desktop-${item.node_id}`}
                              onClick={() => setModifiedCardChoice(item.node_id, 'desktop')}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter' || e.key === ' ') {
                                  e.preventDefault();
                                  setModifiedCardChoice(item.node_id, 'desktop');
                                }
                              }}
                            >
                              <div className="ps-conflict-side-head">
                                <span>桌面端当前版本</span>
                                <span>{choice === 'desktop' ? '✓ 已选用' : '点击选用'}</span>
                              </div>
                              <CardMiniMeta node={item.desktop_node} />
                              <ConflictCardBodyContent node={item.desktop_node} />
                            </div>

                            <div
                              role="button"
                              tabIndex={0}
                              className="ps-conflict-side-box"
                              data-selected={choice === 'lite' ? 'true' : undefined}
                              data-testid={`conflict-card-choice-lite-${item.node_id}`}
                              onClick={() => setModifiedCardChoice(item.node_id, 'lite')}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter' || e.key === ' ') {
                                  e.preventDefault();
                                  setModifiedCardChoice(item.node_id, 'lite');
                                }
                              }}
                            >
                              <div className="ps-conflict-side-head">
                                <span>插件副库离线版本</span>
                                <span>{choice === 'lite' ? '✓ 已选用' : '点击选用'}</span>
                              </div>
                              <CardMiniMeta node={item.lite_node} />
                              <ConflictCardBodyContent node={item.lite_node} />
                            </div>
                          </div>
                        </div>
                      );
                    })}
                  </section>
                ) : null}

                {preview.diff.desktop_only_cards.length > 0 || preview.diff.lite_only_cards.length > 0 ? (
                  <section className="ps-conflict-section" aria-label="双端独有卡片勾选合流">
                    <div className="ps-conflict-section-head">
                      <h3>双端独有卡片并集合流（默认全选保留两侧全部新增思路与排障记录）</h3>
                    </div>
                    <div className="ps-conflict-compare-grid">
                      <div className="ps-stack" style={{ gap: 8 }}>
                        <strong style={{ fontSize: 12.5 }}>
                          桌面端独有卡片（{selection.includedDesktopOnlyIds.size}/
                          {preview.diff.desktop_only_cards.length}）
                        </strong>
                        {preview.diff.desktop_only_cards.length === 0 ? (
                          <p className="ps-conflict-card-note">无桌面端独有卡片</p>
                        ) : (
                          <div className="ps-conflict-check-list">
                            {preview.diff.desktop_only_cards.map((node) => {
                              const checked = selection.includedDesktopOnlyIds.has(node.id);
                              return (
                                <label
                                  key={node.id}
                                  className="ps-conflict-check-item"
                                  data-testid={`conflict-desktop-only-${node.id}`}
                                >
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => toggleDesktopOnlyCard(node.id)}
                                  />
                                  <div className="ps-stack" style={{ gap: 4, minWidth: 0 }}>
                                    <CardMiniMeta node={node} />
                                    <ConflictCardBodyContent node={node} />
                                  </div>
                                </label>
                              );
                            })}
                          </div>
                        )}
                      </div>

                      <div className="ps-stack" style={{ gap: 8 }}>
                        <strong style={{ fontSize: 12.5 }}>
                          插件副库新增卡片（{selection.includedLiteOnlyIds.size}/
                          {preview.diff.lite_only_cards.length}）
                        </strong>
                        {preview.diff.lite_only_cards.length === 0 ? (
                          <p className="ps-conflict-card-note">无插件副库新增卡片</p>
                        ) : (
                          <div className="ps-conflict-check-list">
                            {preview.diff.lite_only_cards.map((node) => {
                              const checked = selection.includedLiteOnlyIds.has(node.id);
                              return (
                                <label
                                  key={node.id}
                                  className="ps-conflict-check-item"
                                  data-testid={`conflict-lite-only-${node.id}`}
                                >
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => toggleLiteOnlyCard(node.id)}
                                  />
                                  <div className="ps-stack" style={{ gap: 4, minWidth: 0 }}>
                                    <CardMiniMeta node={node} />
                                    <ConflictCardBodyContent node={node} />
                                  </div>
                                </label>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    </div>
                  </section>
                ) : null}

                <section className="ps-conflict-section" aria-label="画板标题与正文合并预览">
                  <div className="ps-conflict-section-head">
                    <h3>画板标题与正文无损合并草案（保持桌面既有原文证据区间零偏移）</h3>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() => setMergedBody(preview.suggested_merge.body)}
                      >
                        无损并集正文（推荐）
                      </button>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() => setMergedBody(preview.desktop.body)}
                      >
                        仅用桌面正文
                      </button>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() => setMergedBody(preview.lite.body)}
                      >
                        仅用插件正文
                      </button>
                    </div>
                  </div>

                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
                    <label className="ps-stack" style={{ gap: 4, flex: '1 1 280px' }}>
                      <span style={{ fontSize: 12, fontWeight: 550 }}>合流后画板标题</span>
                      <input
                        type="text"
                        className="ps-input"
                        maxLength={120}
                        value={mergedTitle}
                        onChange={(e) => setMergedTitle(e.target.value)}
                      />
                    </label>
                    {preview.diff.title_changed ? (
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() => setMergedTitle(preview.lite.title)}
                      >
                        改用插件标题「{preview.lite.title}」
                      </button>
                    ) : null}
                  </div>

                  <textarea
                    className="ps-input"
                    rows={5}
                    data-testid="conflict-merged-body-textarea"
                    value={mergedBody}
                    onChange={(e) => setMergedBody(e.target.value)}
                    style={{ fontFamily: 'inherit', lineHeight: 1.55, resize: 'vertical' }}
                  />
                </section>
              </>
            ) : preview ? (
              <section className="ps-conflict-section" aria-label="副库身份与归属裁决">
                <div className="ps-card-muted ps-stack" style={{ gap: 10 }}>
                  <h3 style={{ margin: 0, fontSize: 14 }}>{reasonMeta.title}</h3>
                  <p style={{ margin: 0, fontSize: 13, lineHeight: 1.6 }}>
                    来源副库键：<code>{preview.conflict.store_key}</code> · 来源画板：
                    <code>{preview.conflict.source_board_id}</code> · 候选目标桌面画板：
                    <code>{preview.conflict.target_board_id}</code>（当前标题「{preview.desktop.title}」）。
                  </p>
                  <p style={{ margin: 0, fontSize: 12.5, color: 'var(--ps-text-muted)', lineHeight: 1.6 }}>
                    若确认该副库即为原先同步同一画板的本机客户端，可点击「绑定至现有桌面画板」；若来自另一台设备或独立副本，建议点击「拆分为独立新画板」，两侧数据零覆盖。
                  </p>
                </div>
              </section>
            ) : null}
          </div>
        </div>

        <footer className="ps-conflict-footer">
          <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
            乐观并发保护（CAS）：提交时自动校验冲突修订号与桌面实时状态令牌，防止盲目覆盖期间新编辑。
          </span>
          {preview && preview.conflict.reason === 'both_modified' ? (
            <div className="ps-conflict-footer-actions">
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                data-testid="resolve-conflict-keep-desktop-btn"
                disabled={submitting}
                onClick={() => void handleResolve('keep_desktop')}
              >
                保留桌面端版本
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--soft ps-btn--sm"
                data-testid="resolve-conflict-accept-lite-btn"
                disabled={submitting || hasUnresolvedDocs}
                onClick={() => void handleResolve('accept_lite')}
              >
                全盘采纳插件版本
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--primary ps-btn--sm"
                data-testid="resolve-conflict-merged-btn"
                disabled={submitting || hasUnresolvedDocs}
                onClick={() => void handleResolve('merged')}
              >
                {submitting
                  ? '正在原子合流…'
                  : `执行无损并集合流（${liveMergedGraph.nodes.length} 张卡片）`}
              </button>
            </div>
          ) : preview ? (
            <div className="ps-conflict-footer-actions">
              <button
                type="button"
                className="ps-btn ps-btn--soft ps-btn--sm"
                data-testid="resolve-conflict-bind-existing-btn"
                disabled={submitting}
                onClick={() => void handleResolve('bind_existing')}
              >
                绑定至现有桌面画板
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--primary ps-btn--sm"
                data-testid="resolve-conflict-keep-separate-btn"
                disabled={submitting}
                onClick={() => void handleResolve('keep_separate')}
              >
                拆分为独立新画板（推荐）
              </button>
            </div>
          ) : null}
        </footer>
      </motion.div>
    </div>
  );
}
