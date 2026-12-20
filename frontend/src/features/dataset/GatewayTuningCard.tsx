import { useCallback, useEffect, useState } from 'react';
import { errorMessage } from '../../ui/errors';
import {
  fetchGatewayTuningStatus,
  rollbackGatewayTuning,
  runGatewayTuning,
} from '../thinking/api';
import type { GatewayTuningStatusResponse, RoutingCaseItem } from '../thinking/types';
import { DitherMetricChart } from './DitherMetricChart';

function formatNumber(val: number | null | undefined, digits = 3): string {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '—';
  return val.toFixed(digits);
}

/**
 * 个人 0.6B 认知网关进化舱卡片（Spec S3）：
 * - 展示三题型（choice / score / boolean）已授权样本覆盖度与独立日记组进度；
 * - 支持一键触发 3:1 通用锚定混训 + 温度校准 + 双门禁热重载与原子回退基线；
 * - 展示微调前后 dev 软交叉熵、锚定漂移、温度系数及 Before / After 路由翻转对比卡。
 */
export function GatewayTuningCard({
  refreshToken,
  cases = [],
}: {
  refreshToken: number;
  cases?: RoutingCaseItem[];
}) {
  const [status, setStatus] = useState<GatewayTuningStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [numSteps, setNumSteps] = useState(60);
  const [anchorMixRatio, setAnchorMixRatio] = useState(3.0);

  const loadStatus = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError('');
    try {
      const data = await fetchGatewayTuningStatus(signal);
      setStatus(data);
    } catch (cause: unknown) {
      if (signal?.aborted) return;
      setError(errorMessage(cause));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadStatus(controller.signal);
    return () => controller.abort();
  }, [loadStatus, refreshToken]);

  const handleRun = async () => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const safeSteps = Math.max(10, Math.min(300, Math.round(numSteps) || 60));
      const safeRatio = Math.max(0.5, Math.min(6.0, Number(anchorMixRatio) || 3.0));
      const res = await runGatewayTuning({
        backend: 'auto',
        num_steps: safeSteps,
        anchor_mix_ratio: safeRatio,
        hot_reload: Boolean(status?.decision_endpoint_configured),
      });
      setStatus(res.status);
      if (res.ok && res.run?.reloaded) {
        setNotice(`微调通过双门禁并已热重载至 ${res.run.run_id}（温度 T=${res.run.temperature_after.toFixed(2)}）`);
      } else if (res.ok) {
        setNotice(`微调与质量门禁已通过（${res.run?.run_id ?? 'ready'}），待连接 :30001 后即可热重载。`);
      } else {
        setNotice('本次微调未通过门禁，系统已保留基线权重（详情见下方诊断）。');
      }
    } catch (cause: unknown) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  const handleRollback = async () => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const res = await rollbackGatewayTuning();
      setStatus(res.status);
      setNotice(
        res.ok
          ? `已原子回退至基线模型（${res.active_version}）。`
          : `回退未完成：${res.reason}`,
      );
    } catch (cause: unknown) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  const authSummary = status?.authorized_summary;
  const qtypes = authSummary?.question_types ?? { choice: 0, score: 0, boolean: 0 };
  const latest = status?.latest_run ?? null;
  const caseProgressPct = status
    ? Math.min(100, Math.round((authSummary!.total_cases / Math.max(1, status.recommended_cases)) * 100))
    : 0;
  const groupProgressPct = status
    ? Math.min(100, Math.round((authSummary!.group_count / Math.max(1, status.recommended_groups)) * 100))
    : 0;

  return (
    <div className="ps-card-muted ps-stack" aria-label="0.6B 认知网关进化舱">
      <div className="ps-toolbar">
        <div className="ps-focus-tags">
          <strong>0.6B 认知网关进化舱</strong>
          <span className="ps-badge ps-badge--issue">
            当前版本：{status?.active_version ?? 'baseline'}
          </span>
          <span className="ps-badge">
            {status?.decision_model ?? 'Qwen/Qwen3-0.6B'} · {status?.hardware.profile ?? 'cpu'}
          </span>
          {status?.anchor_seed_ready ? (
            <span className="ps-badge ps-badge--pro">3:1 通用锚定集就绪</span>
          ) : (
            <span className="ps-badge ps-badge--con">缺少通用锚定集</span>
          )}
          {status ? (
            <span className={`ps-badge${status.decision_endpoint_configured ? ' ps-badge--pro' : ''}`}>
              {status.decision_endpoint_configured ? ':30001 热重载就绪' : '离线导出模式（未连接 :30001）'}
            </span>
          ) : null}
        </div>
        <div className="ps-focus-secondary-actions">
          <button
            type="button"
            className="ps-btn ps-btn--soft ps-btn--sm"
            disabled={busy || loading}
            onClick={() => void loadStatus()}
          >
            刷新
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            disabled={busy || !status || status.active_version === 'baseline'}
            onClick={() => void handleRollback()}
          >
            回退基线
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--primary ps-btn--sm"
            disabled={busy || !status?.can_train}
            onClick={() => void handleRun()}
          >
            {busy
              ? '微调校验中…'
              : status?.decision_endpoint_configured === false
                ? '一键微调并校验网关权重'
                : '一键微调并热重载 :30001'}
          </button>
        </div>
      </div>

      <details style={{ fontSize: '12px' }}>
        <summary style={{ cursor: 'pointer', color: 'var(--ink-secondary)', userSelect: 'none' }}>
          高级微调参数（步数 {numSteps} · 锚定混比 {anchorMixRatio.toFixed(1)}:1）
        </summary>
        <div className="ps-toolbar" style={{ marginTop: 8, justifyContent: 'flex-start', gap: 16 }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <span>训练步数</span>
            <input
              type="number"
              className="ps-input"
              style={{ width: 76, padding: '3px 8px' }}
              min={10}
              max={300}
              step={10}
              value={numSteps}
              disabled={busy}
              onChange={(e) => setNumSteps(Number(e.target.value))}
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <span>通用锚定混比</span>
            <input
              type="number"
              className="ps-input"
              style={{ width: 76, padding: '3px 8px' }}
              min={0.5}
              max={6.0}
              step={0.5}
              value={anchorMixRatio}
              disabled={busy}
              onChange={(e) => setAnchorMixRatio(Number(e.target.value))}
            />
          </label>
        </div>
      </details>

      {status ? (
        <div className="ps-stack" style={{ gap: '8px' }}>
          <div className="ps-focus-tags">
            <span className="ps-badge">
              已授权案例：{authSummary?.total_cases ?? 0} / 建议 {status.recommended_cases}（{caseProgressPct}%）
            </span>
            <span className="ps-badge">
              独立日记组：{authSummary?.group_count ?? 0} / 建议 {status.recommended_groups}（{groupProgressPct}%）
            </span>
            <span className="ps-badge">选择题 {qtypes.choice}</span>
            <span className="ps-badge">评分题 {qtypes.score}</span>
            <span className="ps-badge">是非题 {qtypes.boolean}</span>
          </div>
          {!status.can_train ? (
            <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
              至少需要来自 {status.min_groups_required} 篇不同日记的已确认且开启「训练授权」样本后方可启动防泄漏微调。
            </p>
          ) : null}
        </div>
      ) : null}

      {error ? (
        <p className="ps-banner ps-banner--error" role="alert">
          {error}
        </p>
      ) : null}

      {notice ? (
        <p className="ps-banner" role="status">
          {notice}
        </p>
      ) : null}

      {status ? (
        <details style={{ fontSize: '12px' }} open={Boolean(latest && !latest.overall_passed)}>
          <summary style={{ cursor: 'pointer', color: 'var(--ink-secondary)', userSelect: 'none' }}>
            查看分布趋势与微调轮次明细
            {latest ? `（最近 ${latest.run_id} · ${latest.status}）` : ''}
          </summary>
          <div className="ps-stack" style={{ gap: '10px', marginTop: 8 }}>
            <DitherMetricChart
              cases={cases}
              recentRuns={status.recent_runs}
              authorizedCount={authSummary?.total_cases ?? 0}
            />

            {latest ? (
              <div className="ps-stack" style={{ gap: '8px', borderTop: '1px solid var(--ps-border)', paddingTop: '10px' }}>
                <div className="ps-focus-tags">
                  <span className={latest.overall_passed ? 'ps-badge ps-badge--pro' : 'ps-badge ps-badge--con'}>
                    最近运行 {latest.run_id} · {latest.status}
                  </span>
                  <span className="ps-badge">
                    个人 Dev CE：{formatNumber(latest.personal_dev_ce_before)} → {formatNumber(latest.personal_dev_ce_after)}
                  </span>
                  <span className="ps-badge">
                    锚定漂移：{latest.anchor_dev_drift !== null && latest.anchor_dev_drift >= 0 ? '+' : ''}
                    {formatNumber(latest.anchor_dev_drift)}
                  </span>
                  <span className="ps-badge">
                    校准温度 T={formatNumber(latest.temperature_after, 2)}
                  </span>
                  {latest.probe_passed !== null ? (
                    <span className={latest.probe_passed ? 'ps-badge ps-badge--pro' : 'ps-badge ps-badge--con'}>
                      探针 {latest.probe_passed ? '通过' : '失败'}
                      {latest.probe_latency_ms !== null ? ` (${latest.probe_latency_ms.toFixed(1)} ms)` : ''}
                    </span>
                  ) : null}
                </div>

                {latest.quality_reasons.length > 0 ? (
                  <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
                    门禁说明：{latest.quality_reasons.join('；')}
                  </p>
                ) : null}

                {latest.probe_reason && latest.probe_reason !== 'ok' ? (
                  <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
                    探针/热重载诊断：{latest.probe_reason}
                  </p>
                ) : null}

                {latest.before_after_replay.length > 0 ? (
                  <div className="ps-stack" style={{ gap: '6px' }}>
                    <span className="ps-progress-label">微调前 vs 微调后 :30001 路由决策实测对比</span>
                    {latest.before_after_replay.map((diff) => (
                      <div
                        key={diff.item_id}
                        style={{
                          display: 'flex',
                          flexWrap: 'wrap',
                          gap: '8px',
                          alignItems: 'center',
                          fontSize: '12px',
                          padding: '6px 8px',
                          borderRadius: '8px',
                          background: 'var(--ps-surface)',
                        }}
                      >
                        <code>{diff.question_id ?? diff.item_id}</code>
                        <span>
                          原判 <strong>{diff.before_predicted ?? '—'}</strong>
                          {diff.before_prob !== null ? ` (${Math.round(diff.before_prob * 100)}%)` : ''} → 现判{' '}
                          <strong>{diff.after_predicted ?? '—'}</strong>
                          {diff.after_prob !== null ? ` (${Math.round(diff.after_prob * 100)}%)` : ''}
                        </span>
                        <span className={diff.aligned_after ? 'ps-badge ps-badge--pro' : 'ps-badge'}>
                          目标 {diff.gold_answer ?? '—'}
                          {diff.flipped ? ' · 已翻转' : ''}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        </details>
      ) : null}
    </div>
  );
}
