import { downloadApiFile } from '../../ui/desktopDownload';
import { errorMessage } from '../../ui/errors';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { apiURL } from '../../api/base';
import {
  listJudgments,
  previewJudgmentExport,
  createJudgmentExport,
  type ExportPreview,
  type ExportResult,
} from '../writing/api';

const PARTITION_LABELS: Record<string, string> = {
  train: '训练',
  dev: '验证',
  calibration: '校准',
  test: '测试',
};

const EXCLUSION_LABELS: Record<string, string> = {
  needs_user_label: '未确认或未允许训练',
  source_changed: '来源已变化',
  partition_conflict: '同源分区冲突',
  training_input_too_long: '情境或选项过长，请缩短后重新整理',
};

export type JudgmentExportHistoryEntry = {
  id: string;
  created_at: string;
  manifest: {
    members?: string[];
  };
};

export function JudgmentDataset({
  pastExports = [],
  onExportCreated,
}: {
  pastExports?: readonly JudgmentExportHistoryEntry[];
  onExportCreated?: () => void;
} = {}) {
  const [total, setTotal] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<ExportPreview | null>(null);
  const [result, setResult] = useState<ExportResult | null>(null);
  const latestLoad = useRef(0);

  const loadCount = useCallback(async (): Promise<void> => {
    const seq = ++latestLoad.current;
    const data = await listJudgments(0);
    if (seq === latestLoad.current) {
      setTotal(data.total);
    }
  }, []);

  useEffect(() => {
    let stopped = false;
    loadCount().catch((e: Error) => {
      if (!stopped) setError(e.message);
    });
    return () => {
      stopped = true;
    };
  }, [loadCount]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const exportableTotal = preview
    ? Object.values(preview.counts).reduce((sum, c) => sum + c.cases, 0)
    : 0;

  return (
    <section className="ps-card ps-stack" aria-labelledby="judgment-export-heading">
      <div className="ps-section-head" style={{ marginBottom: 0 }}>
        <div className="ps-focus-tags">
          <h2 id="judgment-export-heading">判断训练包</h2>
          <span className="ps-badge">{total} 条案例</span>
        </div>
        <div className="ps-focus-secondary-actions">
          <Link to="/answer" className="ps-btn ps-btn--ghost ps-btn--sm">
            前往核对判断 →
          </Link>
          <button
            type="button"
            className="ps-btn ps-btn--soft ps-btn--sm"
            disabled={busy}
            onClick={() =>
              void run(async () => {
                setResult(null);
                setPreview(null);
                await loadCount();
                setPreview(await previewJudgmentExport());
              })
            }
          >
            {busy ? '正在检查…' : '预览判断训练导出'}
          </button>
        </div>
      </div>

      <p className="ps-section-desc" style={{ marginBottom: 0 }}>
        只收录本人确认、允许训练且来源有效的判断。按来源固定分区，下载不会重新切分。
      </p>

      {error ? (
        <p className="ps-banner ps-banner--error" role="alert">
          {error}
        </p>
      ) : null}

      {preview ? (
        <div className="ps-card-muted ps-stack">
          <div className="ps-toolbar">
            <div className="ps-focus-tags">
              <span className="ps-badge ps-badge--pro">可导出 {exportableTotal} 条</span>
              <span className="ps-badge">排除 {preview.exclusions.length} 条</span>
              {Object.entries(preview.counts).map(([name, count]) => (
                <span key={name} className="ps-badge ps-badge--issue">
                  {PARTITION_LABELS[name] ?? name} {count.cases} 条 / {count.lineage_groups} 组
                </span>
              ))}
            </div>
            <button
              type="button"
              className="ps-btn ps-btn--primary ps-btn--sm"
              disabled={busy || exportableTotal === 0}
              onClick={() =>
                void run(async () => {
                  const created = await createJudgmentExport(preview);
                  setResult(created);
                  onExportCreated?.();
                })
              }
            >
              生成固定训练包
            </button>
          </div>

          <p className="muted" style={{ margin: 0, fontSize: '11.5px' }}>
            少量数据仅作开发样本；下载后的文件或已训练模型不会自动撤回。
          </p>

          {preview.exclusions.length > 0 ? (
            <details>
              <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
                未导出的原因（{preview.exclusions.length}）
              </summary>
              <ul style={{ margin: '6px 0 0', paddingLeft: 18, fontSize: '12px', color: 'var(--ink-secondary)' }}>
                {preview.exclusions.map((e) => (
                  <li key={e.case.case_id}>
                    <code>{e.case.case_id.slice(-8)}</code>：
                    {e.reasons.map((r) => EXCLUSION_LABELS[r] ?? '其他原因').join('、')}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}

          <details>
            <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
              查看训练输入样例
            </summary>
            <pre className="ps-code-pre" style={{ marginTop: 8 }}>
              {JSON.stringify(
                preview.preview_samples.map((s) => s.model_input),
                null,
                2,
              )}
            </pre>
          </details>
        </div>
      ) : null}

      {result?.manifest_ref ? (
        <div className="ps-banner ps-banner--success">
          <span>固定训练包已生成。</span>
          <a
            className="ps-btn ps-btn--primary ps-btn--sm"
            download="pensieve-judgment-export.zip"
            href={apiURL(result.manifest_ref)}
            onClick={(e) => {
              if (window.pensieveWorkspace?.saveFile && result.manifest_ref) {
                e.preventDefault();
                void downloadApiFile(apiURL(result.manifest_ref), 'pensieve-judgment-export.zip');
              }
            }}
          >
            下载判断训练包（ZIP）
          </a>
        </div>
      ) : null}

      {pastExports.length > 0 ? (
        <details className="ps-card-muted">
          <summary style={{ cursor: 'pointer', fontSize: '12.5px', fontWeight: 550 }}>
            历史判断训练包（{pastExports.length}）
          </summary>
          <ul className="ps-diary-table" style={{ marginTop: 10 }}>
            {pastExports.slice(0, 10).map((ex) => (
              <li key={ex.id} className="ps-diary-row">
                <div className="ps-diary-row-main">
                  <strong>{ex.id}</strong>
                  <span className="ps-diary-preview">
                    {ex.created_at.replace('T', ' ').slice(0, 16)}
                    {Array.isArray(ex.manifest?.members)
                      ? ` · ${ex.manifest.members.length} 个归档成员`
                      : ''}
                  </span>
                </div>
                <div className="ps-focus-secondary-actions">
                  <a
                    className="ps-btn ps-btn--sm"
                    download={`pensieve-judgment-${ex.id}.zip`}
                    href={apiURL(`/api/dataset-exports/${encodeURIComponent(ex.id)}/download`)}
                    onClick={(e) => {
                      if (window.pensieveWorkspace?.saveFile) {
                        e.preventDefault();
                        void downloadApiFile(
                          apiURL(`/api/dataset-exports/${encodeURIComponent(ex.id)}/download`),
                          `pensieve-judgment-${ex.id}.zip`,
                        );
                      }
                    }}
                  >
                    下载 ZIP
                  </a>
                </div>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}
