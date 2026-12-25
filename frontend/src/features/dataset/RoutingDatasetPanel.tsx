import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { errorMessage } from '../../ui/errors';
import { SegmentedPill, type SegmentedOption } from '../../ui/motion';
import {
  downloadMergedRoutingExport,
  exportMergedRoutingCases,
  fetchRoutingCases,
} from '../thinking/api';
import {
  ROUTING_WORKFLOW_LABELS,
  type ExportRoutingCasesResponse,
  type RoutingCaseItem,
  type RoutingCaseSummary,
  type RoutingWorkflow,
} from '../thinking/types';
import { GatewayTuningCard } from './GatewayTuningCard';
import { RoutingCalibrationSection } from './RoutingCalibrationSection';
import {
  computeClientRoutingSummary,
  parseAgentJevPreviewSamples,
  summarizeMergedExportExclusions,
} from './routingCaseInspector';

type RoutingFilter = 'all' | 'pending' | 'approved' | 'authorized';

const FILTER_OPTIONS: readonly SegmentedOption<RoutingFilter>[] = [
  { value: 'all', label: '全部' },
  { value: 'pending', label: '待核对' },
  { value: 'approved', label: '已确认' },
  { value: 'authorized', label: '已授权训练' },
];

const WORKFLOW_BADGE_LABELS: Record<string, string> = {
  personal_choice: '原生判断',
  graph_choice: ROUTING_WORKFLOW_LABELS.graph_choice,
  thinking_gate: ROUTING_WORKFLOW_LABELS.thinking_gate,
  sidecar_rag: ROUTING_WORKFLOW_LABELS.sidecar_rag,
};

function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * 数据页「认知网关与图谱训练数据」卡片（Spec S2 + Iter16 深度治理工作台）：
 * - 折叠态挂载仅拉取 `summary_only=true` 轻量标量汇总（~380 B），展开审阅时按需加载完整样本列表；
 * - 单条/批量更新采用内存 O(N) 即时重算汇总，消除整表 300 条重拉与滚动跳动；
 * - 合流导出预览完整透视四通道题型分布、未入训排除原因分桶与真实 AgentJev 软概率训练样本。
 */
export function RoutingDatasetPanel() {
  const [cases, setCases] = useState<RoutingCaseItem[]>([]);
  const [summary, setSummary] = useState<RoutingCaseSummary | null>(null);
  const [filter, setFilter] = useState<RoutingFilter>('all');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [exportBusy, setExportBusy] = useState(false);
  const [exportPreview, setExportPreview] = useState<ExportRoutingCasesResponse | null>(null);
  const [exportError, setExportError] = useState('');
  const [activeSampleIdx, setActiveSampleIdx] = useState(0);
  const [copiedJsonl, setCopiedJsonl] = useState(false);
  const [tuningRefreshToken, setTuningRefreshToken] = useState(0);
  const [listExpanded, setListExpanded] = useState(false);
  const hasLoadedFullCasesRef = useRef(false);
  const latestSeq = useRef(0);

  const loadSummaryOnly = useCallback(async () => {
    const seq = ++latestSeq.current;
    setLoading(true);
    setError('');
    try {
      const data = await fetchRoutingCases({ limit: 300, summaryOnly: true });
      if (seq !== latestSeq.current) return;
      setSummary(data.summary);
    } catch (cause: unknown) {
      if (seq === latestSeq.current) setError(errorMessage(cause));
    } finally {
      if (seq === latestSeq.current) setLoading(false);
    }
  }, []);

  const loadFullCases = useCallback(async () => {
    const seq = ++latestSeq.current;
    setLoading(true);
    setError('');
    try {
      const data = await fetchRoutingCases({ limit: 300 });
      if (seq !== latestSeq.current) return;
      hasLoadedFullCasesRef.current = true;
      setCases(data.cases);
      setSummary(data.summary);
    } catch (cause: unknown) {
      if (seq === latestSeq.current) setError(errorMessage(cause));
    } finally {
      if (seq === latestSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSummaryOnly();
  }, [loadSummaryOnly]);

  const handleToggleExpand = () => {
    const nextOpen = !listExpanded;
    setListExpanded(nextOpen);
    if (nextOpen && !hasLoadedFullCasesRef.current) {
      void loadFullCases();
    }
  };

  const totalCaseCount = hasLoadedFullCasesRef.current ? cases.length : (summary?.total ?? 0);
  const pendingCaseCount = useMemo(() => {
    if (hasLoadedFullCasesRef.current) {
      return cases.filter((c) => c.status === 'draft' || c.status === 'needs_review').length;
    }
    const byStatus = summary?.by_status ?? {};
    return Number(byStatus.draft ?? 0) + Number(byStatus.needs_review ?? 0);
  }, [cases, summary]);

  const filteredCases = useMemo(() => {
    if (filter === 'pending') {
      return cases.filter((c) => c.status === 'draft' || c.status === 'needs_review');
    }
    if (filter === 'approved') {
      return cases.filter((c) => c.status === 'approved');
    }
    if (filter === 'authorized') {
      return cases.filter((c) => c.status === 'approved' && c.training_authorized);
    }
    return cases;
  }, [cases, filter]);

  const handlePreviewExport = async () => {
    setExportBusy(true);
    setExportError('');
    setCopiedJsonl(false);
    try {
      const res = await exportMergedRoutingCases({
        include_judgments: true,
        include_routing: true,
      });
      setActiveSampleIdx(0);
      setExportPreview(res);
    } catch (cause: unknown) {
      setExportError(errorMessage(cause));
    } finally {
      setExportBusy(false);
    }
  };

  const handleCopyJsonl = async () => {
    if (!exportPreview?.cases_jsonl) return;
    try {
      await navigator.clipboard.writeText(exportPreview.cases_jsonl);
      setCopiedJsonl(true);
      window.setTimeout(() => setCopiedJsonl(false), 2000);
    } catch {
      setExportError('复制 JSONL 到剪贴板失败，请直接点击下载 JSONL');
    }
  };

  const handleDownload = async (format: 'jsonl' | 'zip') => {
    setExportBusy(true);
    setExportError('');
    try {
      const { blob, filename } = await downloadMergedRoutingExport(format, {
        include_judgments: true,
        include_routing: true,
      });
      triggerBlobDownload(blob, filename);
    } catch (cause: unknown) {
      setExportError(errorMessage(cause));
    } finally {
      setExportBusy(false);
    }
  };

  const manifestSources =
    exportPreview &&
    exportPreview.manifest.sources &&
    typeof exportPreview.manifest.sources === 'object'
      ? (exportPreview.manifest.sources as Record<string, unknown>)
      : null;

  const manifestWorkflows =
    exportPreview &&
    exportPreview.manifest.workflows &&
    typeof exportPreview.manifest.workflows === 'object'
      ? (exportPreview.manifest.workflows as Record<string, unknown>)
      : null;

  const manifestSha =
    exportPreview && typeof exportPreview.manifest.cases_sha256 === 'string'
      ? exportPreview.manifest.cases_sha256.slice(0, 12)
      : null;

  const exclusionBuckets = useMemo(
    () => (exportPreview ? summarizeMergedExportExclusions(exportPreview.manifest) : []),
    [exportPreview],
  );
  const totalExcludedCount = useMemo(
    () => exclusionBuckets.reduce((acc, b) => acc + b.count, 0),
    [exclusionBuckets],
  );
  const samplePreviews = useMemo(
    () => (exportPreview ? parseAgentJevPreviewSamples(exportPreview.cases, 5) : []),
    [exportPreview],
  );
  const activeSample =
    samplePreviews[Math.min(activeSampleIdx, Math.max(0, samplePreviews.length - 1))] ?? null;

  return (
    <section className="ps-card ps-stack" aria-labelledby="routing-dataset-heading">
      <div className="ps-section-head" style={{ marginBottom: 0 }}>
        <div className="ps-focus-tags">
          <h2 id="routing-dataset-heading">0.6B 认知网关与图谱软标签数据</h2>
          <span className="ps-badge ps-badge--pro">
            已授权 {summary?.authorized_count ?? 0} 条 · {summary?.authorized_group_count ?? 0} 篇日记组
          </span>
        </div>
        <div className="ps-focus-secondary-actions">
          <button
            type="button"
            className="ps-btn ps-btn--soft ps-btn--sm"
            disabled={exportBusy}
            onClick={() => void handlePreviewExport()}
          >
            {exportBusy ? '统计中…' : '预览双通道合流导出'}
          </button>
        </div>
      </div>

      <p className="ps-section-desc" style={{ marginBottom: 0 }}>
        仅收录经本人核对且单独开启「训练授权」的图谱方案权衡、网关门控纠偏与旁路参考样本，导出时与原生判断案例按 <code>diary-&#123;id&#125;</code> 同源锁区合流，防跨区泄漏。
      </p>

      <GatewayTuningCard refreshToken={tuningRefreshToken} cases={cases} />

      {exportError ? (
        <p className="ps-banner ps-banner--error" role="alert">
          {exportError}
        </p>
      ) : null}

      {exportPreview ? (
        <div className="ps-card-muted ps-stack">
          <div className="ps-toolbar">
            <div className="ps-focus-tags">
              <span className="ps-badge ps-badge--pro">
                可合流导出 {exportPreview.case_count} 条案例 / {exportPreview.question_count} 题
              </span>
              <span className="ps-badge ps-badge--issue">
                {exportPreview.group_count} 个独立日记组
              </span>
              {manifestSources ? (
                <span className="ps-badge">
                  原生判断 {Number(manifestSources.judgment_cases ?? 0)} · 图谱路由{' '}
                  {Number(manifestSources.routing_cases ?? 0)}
                </span>
              ) : null}
              {totalExcludedCount > 0 ? (
                <span className="ps-badge">未入训过滤 {totalExcludedCount} 条</span>
              ) : null}
              {manifestSha ? (
                <span className="ps-badge" title="合流 JSONL SHA-256 指纹">
                  SHA {manifestSha}
                </span>
              ) : null}
            </div>
            <div className="ps-focus-secondary-actions">
              {exportPreview.case_count > 0 ? (
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  disabled={exportBusy}
                  onClick={() => void handleCopyJsonl()}
                >
                  {copiedJsonl ? '✓ 已复制 JSONL' : '📋 复制 JSONL'}
                </button>
              ) : null}
              <button
                type="button"
                className="ps-btn ps-btn--sm"
                disabled={exportBusy || exportPreview.case_count === 0}
                onClick={() => void handleDownload('jsonl')}
              >
                下载 JSONL
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--primary ps-btn--sm"
                disabled={exportBusy || exportPreview.case_count === 0}
                onClick={() => void handleDownload('zip')}
              >
                下载合流包（ZIP）
              </button>
            </div>
          </div>

          {manifestWorkflows && Object.keys(manifestWorkflows).length > 0 ? (
            <div className="ps-focus-tags">
              {Object.entries(manifestWorkflows).map(([wf, count]) => (
                <span key={wf} className="ps-badge">
                  {WORKFLOW_BADGE_LABELS[wf as RoutingWorkflow] ?? wf}：{Number(count ?? 0)} 条
                </span>
              ))}
            </div>
          ) : null}

          {exportPreview.case_count === 0 ? (
            <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
              当前暂无同时满足「已确认」与「已授权训练」的样本。请先在下方确认并勾选训练授权。
            </p>
          ) : null}

          {exclusionBuckets.length > 0 || samplePreviews.length > 0 ? (
            <div className="rc-export-inspector">
              {exclusionBuckets.length > 0 ? (
                <details>
                  <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
                    未进入合流训练集的原因分布（共 {totalExcludedCount} 条被安全过滤）
                  </summary>
                  <ul className="rc-exclusion-list">
                    {exclusionBuckets.map((bucket) => (
                      <li key={bucket.reasonCode}>
                        <strong>{bucket.label}</strong>：{bucket.count} 条
                        {bucket.sampleCaseIds.length > 0 ? (
                          <span className="muted">
                            {' '}
                            （例：{bucket.sampleCaseIds.map((id) => id.slice(-8)).join(', ')}）
                          </span>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                </details>
              ) : null}

              {samplePreviews.length > 0 && activeSample ? (
                <details>
                  <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
                    查看训推同构 AgentJev 软概率训练样本（前 {samplePreviews.length} 条）
                  </summary>
                  <div className="rc-sample-tabs" role="tablist" aria-label="切换预览训练样本">
                    <div style={{ display: 'inline-flex', gap: 5, flexWrap: 'wrap' }}>
                      {samplePreviews.map((sample, idx) => (
                        <button
                          key={sample.id}
                          type="button"
                          role="tab"
                          aria-selected={activeSample.id === sample.id}
                          className={`rc-mini-pill${activeSample.id === sample.id ? ' is-active' : ''}`}
                          onClick={() => setActiveSampleIdx(idx)}
                        >
                          #{idx + 1} {WORKFLOW_BADGE_LABELS[sample.workflow] ?? sample.workflow}
                        </button>
                      ))}
                    </div>
                    <span className="ps-progress-label">
                      组 <code>{activeSample.groupId}</code>
                    </span>
                  </div>
                  <pre className="ps-code-pre" style={{ marginTop: 8, maxHeight: 240, overflow: 'auto' }}>
                    {activeSample.formattedJson}
                  </pre>
                </details>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="ps-toolbar">
        <button
          type="button"
          className="ps-btn ps-btn--ghost ps-btn--sm"
          aria-expanded={listExpanded}
          onClick={handleToggleExpand}
        >
          {listExpanded
            ? `收起样本明细（共 ${totalCaseCount} 条）▴`
            : `展开逐条核对与批量授权（共 ${totalCaseCount} 条 · 待核 ${pendingCaseCount} 条）▾`}
        </button>
        {listExpanded ? (
          <div className="ps-focus-secondary-actions">
            <SegmentedPill
              options={FILTER_OPTIONS}
              value={filter}
              onChange={setFilter}
              ariaLabel="筛选认知路由样本"
              layoutId="routing-dataset-filter"
              size="sm"
            />
            <span className="ps-progress-label">
              {filteredCases.length} / {cases.length}
            </span>
          </div>
        ) : null}
      </div>

      {listExpanded ? (
        <RoutingCalibrationSection
          cases={filteredCases}
          summary={summary}
          loading={loading}
          error={error}
          onRefresh={() => void loadFullCases()}
          onCaseUpdated={(updated) => {
            setExportPreview(null);
            setTuningRefreshToken((n) => n + 1);
            setCases((prev) => {
              const next = prev.map((c) => (c.case_id === updated.case_id ? updated : c));
              setSummary(computeClientRoutingSummary(next));
              return next;
            });
          }}
          onBatchUpdated={(updatedList) => {
            setExportPreview(null);
            setTuningRefreshToken((n) => n + 1);
            const byId = new Map(updatedList.map((u) => [u.case_id, u]));
            setCases((prev) => {
              const next = prev.map((c) => byId.get(c.case_id) ?? c);
              setSummary(computeClientRoutingSummary(next));
              return next;
            });
          }}
        />
      ) : null}
    </section>
  );
}
