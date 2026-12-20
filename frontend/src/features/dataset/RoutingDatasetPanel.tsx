import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { errorMessage } from '../../ui/errors';
import { SegmentedPill, type SegmentedOption } from '../../ui/motion';
import {
  downloadMergedRoutingExport,
  exportMergedRoutingCases,
  fetchRoutingCases,
} from '../thinking/api';
import type {
  ExportRoutingCasesResponse,
  RoutingCaseItem,
  RoutingCaseSummary,
} from '../thinking/types';
import { GatewayTuningCard } from './GatewayTuningCard';
import { RoutingCalibrationSection } from './RoutingCalibrationSection';

type RoutingFilter = 'all' | 'pending' | 'approved' | 'authorized';

const FILTER_OPTIONS: readonly SegmentedOption<RoutingFilter>[] = [
  { value: 'all', label: '全部' },
  { value: 'pending', label: '待核对' },
  { value: 'approved', label: '已确认' },
  { value: 'authorized', label: '已授权训练' },
];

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
 * 数据页「认知网关与图谱训练数据」卡片（Spec S2）：
 * - 跨日记全局查看三题型覆盖度、按纠偏分排序批量审核与独立训练授权；
 * - 一键预览并下载双通道（JudgmentCase + thinking_routing_cases）按 diary-{id} 防泄漏合流包。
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
  const [tuningRefreshToken, setTuningRefreshToken] = useState(0);
  const [listExpanded, setListExpanded] = useState(false);
  const latestSeq = useRef(0);

  const loadCases = useCallback(async () => {
    const seq = ++latestSeq.current;
    setLoading(true);
    setError('');
    try {
      const data = await fetchRoutingCases({ limit: 300 });
      if (seq !== latestSeq.current) return;
      setCases(data.cases);
      setSummary(data.summary);
    } catch (cause: unknown) {
      if (seq === latestSeq.current) setError(errorMessage(cause));
    } finally {
      if (seq === latestSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadCases();
  }, [loadCases]);

  const pendingCaseCount = useMemo(
    () => cases.filter((c) => c.status === 'draft' || c.status === 'needs_review').length,
    [cases],
  );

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
    try {
      const res = await exportMergedRoutingCases({
        include_judgments: true,
        include_routing: true,
      });
      setExportPreview(res);
    } catch (cause: unknown) {
      setExportError(errorMessage(cause));
    } finally {
      setExportBusy(false);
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
            </div>
            <div className="ps-focus-secondary-actions">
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
          {exportPreview.case_count === 0 ? (
            <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
              当前暂无同时满足「已确认」与「已授权训练」的样本。请先在下方确认并勾选训练授权。
            </p>
          ) : null}
        </div>
      ) : null}

      <div className="ps-toolbar">
        <button
          type="button"
          className="ps-btn ps-btn--ghost ps-btn--sm"
          aria-expanded={listExpanded}
          onClick={() => setListExpanded((open) => !open)}
        >
          {listExpanded
            ? `收起样本明细（共 ${cases.length} 条）▴`
            : `展开逐条核对与批量授权（共 ${cases.length} 条 · 待核 ${pendingCaseCount} 条）▾`}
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
          onRefresh={() => void loadCases()}
          onCaseUpdated={(updated) => {
            setExportPreview(null);
            setTuningRefreshToken((n) => n + 1);
            setCases((prev) => prev.map((c) => (c.case_id === updated.case_id ? updated : c)));
            void loadCases();
          }}
          onBatchUpdated={(updatedList) => {
            setExportPreview(null);
            setTuningRefreshToken((n) => n + 1);
            const byId = new Map(updatedList.map((u) => [u.case_id, u]));
            setCases((prev) => prev.map((c) => byId.get(c.case_id) ?? c));
            void loadCases();
          }}
        />
      ) : null}
    </section>
  );
}
