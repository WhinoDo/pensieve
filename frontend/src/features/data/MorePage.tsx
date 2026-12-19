import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { apiURL } from '../../api/base';
import { archiveDiary, withdrawDiary } from '../../api/client';
import { isObject } from '../../types/label';
import { ConfirmDialog, EASE_OUT_EXPO, SegmentedPill, type SegmentedOption } from '../../ui/motion';
import { JudgmentDataset } from '../dataset/JudgmentDataset';
import { RoutingDatasetPanel } from '../dataset/RoutingDatasetPanel';
import { JsonlImport } from '../imports/JsonlImport';
import { purgeDiaryClientCache } from '../writing/storageKeys';

type Diary = {
  id: string;
  diary_date: string;
  version: number;
  content_preview?: string;
  chars?: number;
  withdrawn?: boolean;
  archived_at?: string | null;
};

type ExportResult = {
  id: string;
  manifest: { item_count: number; output_rows: number; recipe_skipped: number };
  files: Record<string, number>;
};

type DataTab = 'transfer' | 'backup' | 'diaries';
type DiaryArchiveFilter = 'active' | 'archived' | 'all';

const EXPORT_RECIPES = [
  {
    format: 'personal-jsonl',
    title: '个人数据集',
    badge: 'personal-dataset/1',
    desc: '包含全部已确认且来源有效的事实、偏好、事件与状态条目。',
  },
  {
    format: 'fact-qa-jsonl',
    title: '事实问答',
    badge: 'QA JSONL',
    desc: '仅提取可构成自洽问答对的事实与偏好，适合问答评测与检索。',
  },
  {
    format: 'decision-v2',
    title: '决策兼容格式',
    badge: 'decision-v2',
    desc: '输出决策与偏好兼容结构，适配历史训练脚本。',
  },
] as const;

async function request<T>(url: string, body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(
      apiURL(url),
      body === undefined
        ? { credentials: 'same-origin' }
        : {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          },
    );
  } catch {
    throw new Error('网络连接失败，请检查网络后重试');
  }
  if (!res.ok) {
    const detail = await res
      .json()
      .then((d) => (isObject(d) && typeof d.detail === 'string' ? d.detail : null))
      .catch(() => null);
    throw new Error(detail ?? `操作失败（${res.status}），请重试`);
  }
  if (res.status === 204) return { ok: true } as T;
  const data: unknown = await res.json().catch(() => null);
  if (!isObject(data)) throw new Error('服务响应结构异常，请重试');
  return data as T;
}

/** 读取并初步校验备份文件：必须是 pensieve-personal-backup 格式的 JSON 对象。 */
async function readBackup(file: File): Promise<unknown> {
  let parsed: unknown;
  try {
    parsed = JSON.parse(await file.text());
  } catch {
    throw new Error('备份文件不是合法 JSON');
  }
  if (
    !isObject(parsed) ||
    parsed.format !== 'pensieve-personal-backup' ||
    typeof parsed.version !== 'number' ||
    typeof parsed.checksum !== 'string'
  ) {
    throw new Error('不是有效的完整备份文件（缺少 pensieve-personal-backup 格式标记），请重新导出');
  }
  return parsed;
}

export function MorePage({
  diaryRevision,
  onDiariesChanged,
}: { diaryRevision?: number; onDiariesChanged?: () => void } = {}) {
  const reduced = useReducedMotion();
  const [activeTab, setActiveTab] = useState<DataTab>('transfer');
  const [diaries, setDiaries] = useState<Diary[]>([]);
  const [diaryQuery, setDiaryQuery] = useState('');
  const [diaryArchiveFilter, setDiaryArchiveFilter] = useState<DiaryArchiveFilter>('active');
  const [itemCount, setItemCount] = useState(0);
  const [datasetVersion, setDatasetVersion] = useState(0);
  const [feedback, setFeedback] = useState<{ text: string; tone: 'info' | 'success' | 'error' } | null>(null);
  const [busy, setBusy] = useState(false);
  const [exported, setExported] = useState<ExportResult | null>(null);
  const [backup, setBackup] = useState<unknown>(null);
  const [backupFileName, setBackupFileName] = useState('');
  const [restoreConfirmed, setRestoreConfirmed] = useState(false);
  const [deleting, setDeleting] = useState<Diary | null>(null);

  const refresh = useCallback(async () => {
    const [d, i] = await Promise.all([
      request<{ diaries: Diary[] }>('/api/diaries'),
      request<{ items: unknown[]; dataset_version: number }>('/api/items?status='),
    ]);
    setDiaries([...d.diaries].sort((a, b) => b.diary_date.localeCompare(a.diary_date)));
    setItemCount(Array.isArray(i.items) ? i.items.length : 0);
    setDatasetVersion(i.dataset_version);
  }, []);

  useEffect(() => {
    void refresh().catch((e: Error) => setFeedback({ text: e.message, tone: 'error' }));
  }, [refresh, diaryRevision]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setFeedback(null);
    try {
      await action();
    } catch (e) {
      setFeedback({ text: (e as Error).message, tone: 'error' });
    } finally {
      setBusy(false);
    }
  }

  const activeDiaryCount = useMemo(
    () => diaries.filter((d) => !d.archived_at).length,
    [diaries],
  );
  const archivedDiaryCount = diaries.length - activeDiaryCount;

  const diaryFilterOptions: readonly SegmentedOption<DiaryArchiveFilter>[] = [
    { value: 'active', label: '活跃', count: activeDiaryCount },
    { value: 'archived', label: '已归档', count: archivedDiaryCount },
    { value: 'all', label: '全部', count: diaries.length },
  ];

  const visibleDiaries = useMemo(() => {
    const scoped = diaries.filter((d) => {
      if (diaryArchiveFilter === 'active') return !d.archived_at;
      if (diaryArchiveFilter === 'archived') return Boolean(d.archived_at);
      return true;
    });
    const q = diaryQuery.trim().toLocaleLowerCase();
    if (!q) return scoped;
    return scoped.filter((d) =>
      `${d.diary_date} ${d.content_preview ?? ''}`.toLocaleLowerCase().includes(q),
    );
  }, [diaries, diaryArchiveFilter, diaryQuery]);

  const tabOptions: readonly SegmentedOption<DataTab>[] = [
    { value: 'transfer', label: '导出与导入' },
    { value: 'backup', label: '备份与恢复' },
    { value: 'diaries', label: '日记归档', count: diaries.length },
  ];

  const subtitle = (() => {
    if (activeTab === 'transfer') {
      return `当前数据集版本 v${datasetVersion}（共 ${itemCount} 条条目）；快照导出与结构化导入集中在此。`;
    }
    if (activeTab === 'backup') {
      return '完整冷备涵盖日记、资料库与核对数据；恢复仅允许写入空数据库。';
    }
    return `已保存 ${diaries.length} 篇历史日记，支持快速定位或永久清除单篇记录。`;
  })();

  return (
    <div className="ps-page ps-page--narrow">
      <header className="ps-page-header">
        <div className="ps-page-title-group">
          <h1>数据</h1>
          <p>{subtitle}</p>
        </div>
        <div className="ps-page-header-right">
          <SegmentedPill
            options={tabOptions}
            value={activeTab}
            onChange={(next) => {
              setActiveTab(next);
              setFeedback(null);
            }}
            ariaLabel="数据管理分区"
            layoutId="data-page-tabs"
            asTabs
          />
        </div>
      </header>

      <AnimatePresence mode="popLayout">
        {feedback ? (
          <motion.div
            key={feedback.text}
            className={`ps-banner ${
              feedback.tone === 'error'
                ? 'ps-banner--error'
                : feedback.tone === 'success'
                  ? 'ps-banner--success'
                  : ''
            }`}
            style={{ marginBottom: 14 }}
            role={feedback.tone === 'error' ? 'alert' : 'status'}
            initial={reduced ? false : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.14 }}
          >
            <span>{feedback.text}</span>
            <button
              type="button"
              className="ps-btn ps-btn--ghost ps-btn--sm"
              onClick={() => setFeedback(null)}
            >
              知道了
            </button>
          </motion.div>
        ) : null}
      </AnimatePresence>

      <AnimatePresence mode="wait">
        {activeTab === 'transfer' ? (
          <motion.div
            key="data-transfer"
            className="ps-stack"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            <section className="ps-card ps-stack" aria-labelledby="export-snapshots-heading">
              <div className="ps-section-head" style={{ marginBottom: 0 }}>
                <div className="ps-focus-tags">
                  <h2 id="export-snapshots-heading">制作与下载快照</h2>
                  <span className="ps-badge">v{datasetVersion}</span>
                </div>
                <Link to="/answer" className="ps-btn ps-btn--ghost ps-btn--sm">
                  管理已沉淀条目 →
                </Link>
              </div>
              <p className="ps-section-desc" style={{ marginBottom: 0 }}>
                只导出已确认且来源有效的内容。每次生成会锁定当前数据快照，避免下载中途漂移。
              </p>

              <div className="ps-data-grid">
                {EXPORT_RECIPES.map((recipe) => (
                  <div key={recipe.format} className="ps-card-muted ps-export-card">
                    <div>
                      <div className="ps-toolbar" style={{ marginBottom: 4 }}>
                        <h3>{recipe.title}</h3>
                        <span className="ps-badge">{recipe.badge}</span>
                      </div>
                      <p>{recipe.desc}</p>
                    </div>
                    <button
                      type="button"
                      className="ps-btn ps-btn--sm"
                      disabled={busy}
                      onClick={() =>
                        void run(async () => {
                          const data = await request<ExportResult>('/api/datasets/exports', {
                            format: recipe.format,
                            expected_version: datasetVersion,
                          });
                          setExported(data);
                          setFeedback({
                            text: `生成 ${data.manifest.output_rows} 条数据；${data.manifest.recipe_skipped} 条未满足该格式的要求。`,
                            tone: 'success',
                          });
                        })
                      }
                    >
                      生成{recipe.title}
                    </button>
                  </div>
                ))}
              </div>

              <AnimatePresence initial={false}>
                {exported ? (
                  <motion.div
                    key={exported.id}
                    className="ps-banner ps-banner--success"
                    style={{ flexWrap: 'wrap' }}
                    initial={reduced ? false : { opacity: 0, y: 4 }}
                    animate={{ opacity: 1, y: 0 }}
                    exit={reduced ? { opacity: 0 } : { opacity: 0 }}
                    transition={{ duration: 0.15 }}
                  >
                    <span>快照已就绪（{exported.manifest.output_rows} 条）：</span>
                    <div className="ps-focus-secondary-actions">
                      {Object.keys(exported.files).map((file) => (
                        <a
                          key={file}
                          className="ps-btn ps-btn--primary ps-btn--sm"
                          download
                          href={apiURL(`/api/datasets/exports/${exported.id}?file=${file}`)}
                        >
                          {file}
                        </a>
                      ))}
                      <a
                        className="ps-btn ps-btn--sm"
                        download
                        href={apiURL(`/api/datasets/exports/${exported.id}`)}
                      >
                        来源与校验清单
                      </a>
                    </div>
                  </motion.div>
                ) : null}
              </AnimatePresence>
            </section>

            <JudgmentDataset />

            <RoutingDatasetPanel />

            <JsonlImport onImported={() => void refresh()} />
          </motion.div>
        ) : activeTab === 'backup' ? (
          <motion.div
            key="data-backup"
            className="ps-two-col"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            <section className="ps-card ps-stack" aria-labelledby="backup-download-heading">
              <div className="ps-section-head" style={{ marginBottom: 0 }}>
                <h2 id="backup-download-heading">下载完整备份</h2>
                <span className="ps-badge ps-badge--pro">离线冷备</span>
              </div>
              <p className="ps-section-desc" style={{ marginBottom: 4 }}>
                完整备份包含日记草稿与正文、资料库原文及导入批次、问题、回答和所有已确认数据。建议版本升级或换机前留存一份。
              </p>
              <div>
                <a className="ps-btn ps-btn--primary" download href={apiURL('/api/backup')}>
                  下载完整备份
                </a>
              </div>
            </section>

            <section className="ps-card ps-stack" aria-labelledby="backup-restore-heading">
              <div className="ps-section-head" style={{ marginBottom: 0 }}>
                <h2 id="backup-restore-heading">从备份恢复</h2>
                <span className="ps-badge ps-badge--con">仅限空库</span>
              </div>
              <p className="ps-section-desc" style={{ marginBottom: 4 }}>
                为防止误覆盖现有记录，恢复操作只允许写入空数据库，并会自动校验文件格式与校验和。
              </p>
              <label className="ps-payload-field">
                <span>选择备份文件（.json）</span>
                <input
                  type="file"
                  className="ps-input"
                  accept=".json,application/json"
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    if (file) {
                      void run(async () => {
                        const parsed = await readBackup(file);
                        setBackup(parsed);
                        setBackupFileName(file.name);
                        setRestoreConfirmed(false);
                        setFeedback({ text: '备份已读取并校验通过，请确认恢复位置。', tone: 'info' });
                      });
                    }
                  }}
                />
              </label>

              {backup !== null ? (
                <div className="ps-card-muted ps-stack">
                  <span className="ps-badge ps-badge--issue">已就绪：{backupFileName || '备份文件'}</span>
                  <label className="ps-check-row">
                    <input
                      type="checkbox"
                      checked={restoreConfirmed}
                      onChange={(e) => setRestoreConfirmed(e.target.checked)}
                    />
                    <span>确认恢复到当前空数据库</span>
                  </label>
                  <div>
                    <button
                      type="button"
                      className="ps-btn ps-btn--primary ps-btn--sm"
                      disabled={!restoreConfirmed || busy}
                      onClick={() =>
                        void run(async () => {
                          await request('/api/backups/restore', { backup, confirm: true });
                          onDiariesChanged?.();
                          setBackup(null);
                          setBackupFileName('');
                          setRestoreConfirmed(false);
                          await refresh();
                          setFeedback({ text: '恢复完成', tone: 'success' });
                        })
                      }
                    >
                      恢复备份
                    </button>
                  </div>
                </div>
              ) : null}
            </section>
          </motion.div>
        ) : (
          <motion.section
            key="data-diaries"
            className="ps-stack"
            aria-label="历史日记归档"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            <div className="ps-toolbar" style={{ flexWrap: 'wrap', gap: 10 }}>
              <SegmentedPill
                options={diaryFilterOptions}
                value={diaryArchiveFilter}
                onChange={setDiaryArchiveFilter}
                ariaLabel="日记归档状态筛选"
                layoutId="more-diary-archive-filter"
              />
              <input
                type="search"
                className="ps-input ps-search-input"
                aria-label="筛选历史日记"
                placeholder="按日期或内容摘要筛选…"
                value={diaryQuery}
                onChange={(e) => setDiaryQuery(e.target.value)}
              />
              <span className="ps-progress-label">
                显示 {visibleDiaries.length} / {diaries.length} 篇
              </span>
            </div>

            {visibleDiaries.length === 0 ? (
              <div className="ps-empty">
                <span className="ps-empty-orb" aria-hidden="true" />
                <h3>
                  {diaries.length === 0
                    ? '还没有历史日记'
                    : diaryArchiveFilter === 'archived' && !diaryQuery.trim()
                      ? '暂无已归档日记'
                      : diaryArchiveFilter === 'active' && !diaryQuery.trim() && archivedDiaryCount > 0
                        ? '活跃日记均已收纳至「已归档」'
                        : '没有匹配的日记'}
                </h3>
                <p>
                  {diaries.length === 0
                    ? '写下第一篇日记后，会在这里按日期归档展示。'
                    : diaryArchiveFilter === 'active' && !diaryQuery.trim() && archivedDiaryCount > 0
                      ? '可切换上方「已归档」查看与恢复，或前往思考图谱记录新篇。'
                      : '尝试切换归档筛选或清空搜索关键词。'}
                </p>
                {diaries.length === 0 ? (
                  <Link to="/write" className="ps-btn ps-btn--primary">
                    前往思考图谱
                  </Link>
                ) : null}
              </div>
            ) : (
              <ul className="ps-diary-table">
                {visibleDiaries.map((d) => (
                  <li key={d.id} className="ps-diary-row">
                    <div className="ps-diary-row-main">
                      <Link to={`/write?date=${encodeURIComponent(d.diary_date)}`} className="ps-diary-date-link">
                        {d.diary_date}
                      </Link>
                      {d.content_preview ? (
                        <span className="ps-diary-preview">{d.content_preview}</span>
                      ) : null}
                    </div>
                    <div className="ps-focus-secondary-actions" style={{ flexShrink: 0 }}>
                      {d.archived_at ? <span className="ps-badge">已归档</span> : null}
                      {d.withdrawn ? <span className="ps-badge">已撤回来源</span> : null}
                      {typeof d.chars === 'number' ? (
                        <span className="ps-badge">{d.chars.toLocaleString()} 字</span>
                      ) : null}
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        disabled={busy}
                        onClick={() => {
                          const nextArchived = !d.archived_at;
                          void run(async () => {
                            await archiveDiary(d.id, nextArchived);
                            onDiariesChanged?.();
                            await refresh();
                            setFeedback({
                              text: nextArchived ? `已归档 ${d.diary_date}` : `已取消归档 ${d.diary_date}`,
                              tone: 'success',
                            });
                          });
                        }}
                      >
                        {d.archived_at ? '取消归档' : '归档'}
                      </button>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        disabled={busy}
                        onClick={() => setDeleting(d)}
                      >
                        清除这篇日记
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </motion.section>
        )}
      </AnimatePresence>

      <ConfirmDialog
        open={deleting !== null}
        title={deleting ? `永久清除 ${deleting.diary_date}？` : ''}
        onClose={() => {
          if (!busy) setDeleting(null);
        }}
      >
        <p>
          永久清除 {deleting?.diary_date} 的原文、关联思考图谱和派生条目、题目、答案、记忆。若只需让该日退出个人数据集与召回但保留原文，可选择「仅撤回来源」。
        </p>
        <div className="ps-modal-actions">
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            autoFocus
            disabled={busy}
            onClick={() => setDeleting(null)}
          >
            取消
          </button>
          {deleting && !deleting.withdrawn ? (
            <button
              type="button"
              className="ps-btn ps-btn--ghost ps-btn--sm"
              disabled={busy}
              onClick={() => {
                const target = deleting;
                void run(async () => {
                  await withdrawDiary(target.id, target.version);
                  onDiariesChanged?.();
                  setDeleting(null);
                  await refresh();
                  setFeedback({ text: `已撤回 ${target.diary_date} 的来源资格`, tone: 'success' });
                });
              }}
            >
              仅撤回来源
            </button>
          ) : null}
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            disabled={busy}
            onClick={() => {
              if (!deleting) return;
              const target = deleting;
              void run(async () => {
                await request(`/api/diaries/${target.id}/purge`, {
                  scope: 'all',
                  confirm: true,
                  expected_version: target.version,
                });
                purgeDiaryClientCache(target.diary_date);
                onDiariesChanged?.();
                setDeleting(null);
                await refresh();
                setFeedback({ text: '已永久清除', tone: 'success' });
              });
            }}
          >
            确认永久清除
          </button>
        </div>
      </ConfirmDialog>
    </div>
  );
}
