import { errorMessage } from '../ui/errors';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  createDiary,
  deleteDiary,
  extractDiary,
  extractJobState,
  getDiary,
  listDiaries,
  updateDiary,
} from '../api/client';
import {
  ExtractAbortedError,
  type PendingExtractKey,
  resolveExtractKey,
  runKeyedExtract,
} from '../api/extractJob';
import { type DiaryDetail, type DiarySummary, type ExtractedRowSummary, type ExtractResult } from '../types/diary';
import { type LabelRow, workflowLabelOf } from '../types/label';
import { useToast } from '../ui/toast';
import { type ConfirmRequest, DialogHost, useConfirm } from '../ui/confirm';

/** 标注页待审核深链：拆解结果卡片与已拆列表共用一处定义。 */
const LABEL_PENDING_HREF = '/label?filter=pending';

/** 统一错误信息提取：Error 取 message，其余 String 化。 */

/** 本地时区的今天，YYYY-MM-DD（type=date 输入的原生格式）。 */
function todayStr(): string {
  const now = new Date();
  const month = String(now.getMonth() + 1).padStart(2, '0');
  const day = String(now.getDate()).padStart(2, '0');
  return `${now.getFullYear()}-${month}-${day}`;
}

/** 同一用户意图的稳定拆解键（1–128）：只在明确的新意图时更换。 */
function newExtractKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `ex-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** gold 预填的实际选择，映射成可读文案。 */
function goldAnswerText(row: LabelRow): string {
  const gold = row.gold['next_action'];
  if (!gold) return '无';
  const question = row.questions['next_action'];
  const label =
    question && question.type === 'choice'
      ? question.criteria[String(gold.answer)]
      : undefined;
  return label ? `选了「${label}」` : String(gold.answer);
}

type Draft = { id: string | null; date: string; content: string };

function emptyDraft(): Draft {
  return { id: null, date: todayStr(), content: '' };
}

/** 「日记」页：每天一篇 → AI 拆解成待审核决策场景 → 标注页确认。 */
export function DiaryPage() {
  const toast = useToast();
  const [confirmRequest, setConfirmRequest] = useState<ConfirmRequest | null>(null);
  const confirm = useConfirm(setConfirmRequest);

  const [diaries, setDiaries] = useState<DiarySummary[]>([]);
  const [detail, setDetail] = useState<DiaryDetail | null>(null);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [extract, setExtract] = useState<ExtractResult | null>(null);
  const [saving, setSaving] = useState(false);
  const [extracting, setExtracting] = useState(false);
  const [error, setError] = useState('');
  // 稳定任务键按「日记 + 读取版本」复用：失败/丢响应/202 轮询后的重试不换键，
  // 保存新版本或切换日记才是新意图。页面卸载时中断轮询。
  const pendingExtract = useRef<PendingExtractKey | null>(null);
  const extractAbort = useRef<AbortController | null>(null);
  const cancelExtract = useCallback(() => {
    extractAbort.current?.abort();
    extractAbort.current = null;
    setExtracting(false);
  }, []);

  useEffect(() => {
    return () => {
      extractAbort.current?.abort();
    };
  }, []);

  const refresh = useCallback(async () => {
    setDiaries(await listDiaries());
  }, []);

  useEffect(() => {
    refresh().catch((cause: unknown) => setError(errorMessage(cause)));
  }, [refresh]);

  // 统一按去首尾空白比较：纯空白的改动不视为未保存，与保存前的非空校验同一口径。
  const dirty = detail
    ? draft.content.trim() !== detail.content.trim()
    : draft.content.trim().length > 0;

  const openDiary = useCallback(async (id: string) => {
    cancelExtract();
    try {
      const item = await getDiary(id);
      setDetail(item);
      setDraft({ id: item.id, date: item.diary_date, content: item.content });
      setExtract(null);
      setError('');
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }, [cancelExtract]);

  /** 切换/新建前拦截未保存修改，与全局「以服务端为准」的数据观念一致。 */
  const guarded = useCallback(
    (message: string, action: () => void) => {
      if (!dirty) {
        action();
        return;
      }
      confirm('放弃未保存的修改？', message, action);
    },
    [confirm, dirty],
  );

  const selectDiary = useCallback(
    (id: string) => {
      guarded('切换后将打开另一篇日记。', () => void openDiary(id));
    },
    [guarded, openDiary],
  );

  const startToday = useCallback(() => {
    guarded('将开始写新的一篇。', () => {
      cancelExtract();
      const existing = diaries.find((item) => item.diary_date === todayStr());
      if (existing) {
        void openDiary(existing.id);
        return;
      }
      setDetail(null);
      setDraft(emptyDraft());
      setExtract(null);
      setError('');
    });
  }, [diaries, guarded, openDiary, cancelExtract]);

  const save = useCallback(async () => {
    if (!draft.content.trim()) {
      setError('日记内容不能为空');
      return;
    }
    cancelExtract();
    setSaving(true);
    setError('');
    try {
      const saved = draft.id
        ? await updateDiary(draft.id, draft.content, detail?.version ?? 0)
        : await createDiary({ diary_date: draft.date, content: draft.content });
      setDetail(saved);
      setDraft({ id: saved.id, date: saved.diary_date, content: saved.content });
      toast.show('日记已保存');
      await refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setSaving(false);
    }
  }, [draft, detail, refresh, toast, cancelExtract]);

  const handleDelete = useCallback(() => {
    if (!detail) return;
    confirm(
      '删除日记',
      `确定删除 ${detail.diary_date} 的日记？已拆解出的场景会保留在标注页。`,
      () => {
        void (async () => {
          cancelExtract();
          await deleteDiary(detail.id, detail.version);
          setDetail(null);
          setDraft(emptyDraft());
          setExtract(null);
          toast.show('日记已删除');
          await refresh();
        })().catch((cause: unknown) => setError(errorMessage(cause)));
      },
    );
  }, [confirm, detail, refresh, toast, cancelExtract]);

  // 写作页惯例：Cmd/Ctrl+S 直接保存
  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
        event.preventDefault();
        if (dirty && !saving) void save();
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [dirty, saving, save]);

  const runExtract = useCallback(async () => {
    if (!detail || extractAbort.current) return;
    const intent = { diaryId: detail.id, version: detail.version };
    const entry = resolveExtractKey(pendingExtract.current, intent, newExtractKey);
    pendingExtract.current = entry;
    const controller = new AbortController();
    extractAbort.current = controller;
    setExtracting(true);
    setError('');
    try {
      const result = await runKeyedExtract(
        intent,
        entry.key,
        {
          request: (target, key, signal) => extractDiary(target.diaryId, target.version, key, signal),
          jobState: extractJobState,
        },
        controller.signal,
      );
      // 只有拿到已提交结果才结束当前意图；之后再点就是一次新拆解。
      pendingExtract.current = null;
      setExtract(result);
      toast.show(
        result.accepted > 0
          ? `已拆出 ${result.accepted} 条待审核场景`
          : '没有从日记里拆出可信的场景',
      );
      await refresh();
      // 刷新详情让已拆解面板 / 上次拆解时间同步（保留结果卡片，不清空）
      const updated = await getDiary(detail.id);
      if (!controller.signal.aborted) setDetail(updated);
    } catch (cause) {
      // 页面卸载触发的取消不是错误，也不能再改已卸载组件的状态。
      if (controller.signal.aborted || cause instanceof ExtractAbortedError) return;
      // 其它失败（含 202 轮询超时/网络中断）保留同一个键：重试复用同一意图。
      setError(errorMessage(cause));
    } finally {
      if (extractAbort.current === controller) {
        extractAbort.current = null;
        setExtracting(false);
      }
    }
  }, [detail, refresh, toast]);

  // 拆解按钮旁的状态提示：优先级为 拆解中 > 未保存日记 > 有未保存修改（替代嵌套三元）。
  let extractHint = '';
  if (extracting) extractHint = '模型拆解最长约 2 分钟，请稍候';
  else if (!detail) extractHint = '先保存日记';
  else if (dirty) extractHint = '有未保存的修改，请先保存';

  return (
    <div className="diary-page">
      <div className="page-heading row between">
        <div>
          <h1>每日日记</h1>
          <p className="muted label">记录一天，AI 拆解成决策场景，确认后进入训练数据集。</p>
        </div>
        {detail?.last_extracted_at ? (
          <span className="small muted" data-testid="last-extracted-at">
            上次拆解 {detail.last_extracted_at.slice(0, 16).replace('T', ' ')}
          </span>
        ) : null}
      </div>

      {error ? <p className="error label" role="alert">{error}</p> : null}

      <div className="label-layout">
        <aside className="panel label-sidebar">
          <div className="panel-body stack">
            <button type="button" className="primary" data-testid="diary-new" onClick={startToday}>
              ＋ 写今天
            </button>
            <div className="case-list" data-testid="diary-list">
              {diaries.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="case-item"
                  aria-current={item.id === draft.id}
                  onClick={() => selectDiary(item.id)}
                >
                  <span className="title">
                    {item.diary_date}
                    {item.diary_date === todayStr() ? ' · 今日' : ''}
                  </span>
                  <span className="meta">
                    <span>{item.extracted_count > 0 ? `已拆 ${item.extracted_count} 条` : '未拆解'}</span>
                    <span>{item.chars} 字</span>
                  </span>
                </button>
              ))}
              {diaries.length === 0 ? (
                <p className="muted small">还没有日记，写下第一篇吧。</p>
              ) : null}
            </div>
          </div>
        </aside>

        <section className="workspace">
          <article className="panel">
            <div className="panel-head row between">
              <h2>{detail ? '编辑日记' : '新的日记'}</h2>
              {detail ? (
                <button type="button" className="danger" data-testid="diary-delete" onClick={handleDelete}>
                  删除
                </button>
              ) : null}
            </div>
            <div className="panel-body stack">
              <label>
                日期（每天一篇）
                <input
                  type="date"
                  data-testid="diary-date"
                  value={draft.date}
                  disabled={detail !== null}
                  onChange={(event) => setDraft({ ...draft, date: event.target.value })}
                />
              </label>
              <label>
                内容
                <textarea
                  rows={12}
                  data-testid="diary-content"
                  placeholder="今天发生了什么、你面临哪些取舍、实际怎么选的……细节越具体，拆解越准。"
                  value={draft.content}
                  onChange={(event) => setDraft({ ...draft, content: event.target.value })}
                />
              </label>
              <div className="row between">
                <span className="small muted">
                  {draft.content.length} 字{dirty ? ' · 未保存' : ''}
                </span>
                <button
                  type="button"
                  className="primary"
                  data-testid="diary-save"
                  disabled={saving || !dirty}
                  onClick={() => void save()}
                >
                  {saving ? '保存中…' : '保存日记'}
                </button>
              </div>
            </div>
          </article>

          <article className="panel">
            <div className="panel-head">
              <h2>AI 拆解</h2>
            </div>
            <div className="panel-body stack">
              <p className="muted label">
                从日记提取真实决策场景（gold 按你的实际做法预填），进入待审核队列；在标注页确认后才会进入导出。
              </p>
              <div className="row">
                <button
                  type="button"
                  className="primary"
                  data-testid="diary-extract"
                  disabled={extracting || !detail || dirty}
                  onClick={() => void runExtract()}
                >
                  {extracting ? '拆解中…' : 'AI 拆解这篇日记'}
                </button>
                {extractHint ? <span className="small muted">{extractHint}</span> : null}
              </div>
              {extract ? <ExtractCard result={extract} /> : null}
              {detail && detail.extracted_rows.length > 0 ? (
                <ExtractedRows rows={detail.extracted_rows} />
              ) : null}
            </div>
          </article>
        </section>
      </div>

      <DialogHost request={confirmRequest} onClose={() => setConfirmRequest(null)} />
    </div>
  );
}

/** 已拆解场景面板：该日记拆出的全部场景与审核状态，可直达标注页。 */
function ExtractedRows({ rows }: { rows: ExtractedRowSummary[] }) {
  const pending = rows.filter((row) => !row.reviewed).length;
  return (
    <div className="stack" data-testid="extracted-rows">
      <p className="label">
        该日记已拆出 <strong>{rows.length}</strong> 条场景
        {pending > 0 ? <>，其中 {pending} 条待审核</> : '，全部已确认'}
      </p>
      <div className="preview-list">
        {rows.map((row) => (
          <div key={row.id} className="preview-card">
            <div className="row between">
              <span className="badge">{workflowLabelOf(row.workflow)}</span>
              <span className={row.reviewed ? 'small muted' : 'small'}>
                {row.reviewed ? '已确认' : '待审核'}
              </span>
            </div>
            <strong className="small">{row.current_goal ?? '（无目标描述）'}</strong>
          </div>
        ))}
      </div>
      {pending > 0 ? (
        <Link to={LABEL_PENDING_HREF} className="button-link" data-testid="goto-label-pending">
          去标注页确认待审核场景 →
        </Link>
      ) : null}
    </div>
  );
}

/** 拆解结果：计数 + 场景卡片 + 去标注页入口。 */
function ExtractCard({ result }: { result: ExtractResult }) {
  return (
    <div className="stack" data-testid="extract-result">
      <p className="label">
        本次拆出 <strong data-testid="extract-accepted">{result.accepted}</strong> 条待审核场景
        {result.rejected > 0 ? <>，{result.rejected} 条不合格已丢弃</> : null}
        ，该日记累计 {result.extracted_count} 条。
      </p>
      <div className="preview-list">
        {result.rows.map((row) => (
          <div key={row.id} className="preview-card">
            <div className="row between">
              <span className="badge">{workflowLabelOf(row.workflow)}</span>
              <span className="small muted">{row.state.datetime.slice(0, 16).replace('T', ' ')}</span>
            </div>
            <strong className="small">{row.state.current_goal}</strong>
            <span className="small muted">
              {row.state.tasks.length} 个候选行动 · {goldAnswerText(row)}
            </span>
          </div>
        ))}
      </div>
      {result.accepted > 0 ? (
        <Link to={LABEL_PENDING_HREF} className="button-link" data-testid="goto-label">
          去标注页确认 →
        </Link>
      ) : null}
    </div>
  );
}
