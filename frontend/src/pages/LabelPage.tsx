import { errorMessage } from '../ui/errors';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  createRecord,
  deleteRecord,
  seedLife,
  skipRecord,
  unskipRecord,
  updateRecord,
} from '../api/client';
import {
  FILTERS,
  type LabelStore,
  isDone,
  needsAnswer,
  recordTitle,
  useLabelStore,
} from '../hooks/useLabelStore';
import {
  type EditorDraft,
  type EditorTask,
  buildGold,
  clone,
  fromEditor,
  newEditorDraft,
  validateRow,
} from '../types/data';
import { type LabelRow, type RecordItem, WORKFLOW_LABELS, WORKFLOWS, workflowLabelOf } from '../types/label';
import { useToast } from '../ui/toast';
import { type ConfirmRequest, DialogHost, useConfirm } from '../ui/confirm';
import { AnswerPanel } from './AnswerPanel';
import { SceneEditor } from './SceneEditor';

type Mode = 'answer' | 'editor';

/** 每日目标数兜底值：与 types/label.ts parseStats 的 DEFAULT_GOAL 同一口径。 */
const DEFAULT_GOAL = 30;

/** 编辑已有行时从行数据恢复草稿（与旧页 openEditor 字段映射一致）。 */
function draftFromRow(row: LabelRow): EditorDraft {
  const tasks: EditorTask[] = row.state.tasks.map((task, index) => ({
    uid: `task-${index}`,
    key: task.id,
    action: task.action,
    duration: task.duration_minutes == null ? '' : String(task.duration_minutes),
    deadline: task.deadline || '',
    delay: task.delay_cost || '',
  }));
  return {
    id: row.id,
    group_id: row.group_id,
    datetime: row.state.datetime.slice(0, 16),
    workflow: row.workflow,
    source: row.source,
    label_version: row.label_version,
    available: String(row.state.available_minutes),
    energy: row.state.energy,
    goal: row.state.current_goal,
    constraints: (row.state.constraints ?? []).join('\n'),
    context: '',
    tasks,
  };
}

/** 「标注」页新栈迁移：答题面板 / 场景编辑器 / 空状态，用户流与旧页等价。 */
export function LabelPage() {
  const store: LabelStore = useLabelStore();
  const toast = useToast();
  const [mode, setMode] = useState<Mode>('answer');
  const [originalRow, setOriginalRow] = useState<LabelRow | null>(null);
  const [draft, setDraft] = useState<EditorDraft | null>(null);
  const [editorError, setEditorError] = useState('');
  const [confirmRequest, setConfirmRequest] = useState<ConfirmRequest | null>(null);
  const confirm = useConfirm(setConfirmRequest);
  const [searchParams] = useSearchParams();

  // 支持 /label?filter=pending 这类深链（日记页「去确认」入口用），仅首挂载应用一次
  const appliedFilter = useRef(false);
  useEffect(() => {
    if (appliedFilter.current) return;
    appliedFilter.current = true;
    const filter = searchParams.get('filter');
    const matched = FILTERS.find(({ kind }) => kind === filter);
    if (matched) store.setFilter(matched.kind);
    // setFilter 是稳定的 useState setter：依赖它而非整个 store（每次渲染都是新对象）。
  }, [searchParams, store.setFilter]);

  /** 记录的 CAS 令牌：列表响应带 version；缺失时交由服务端明确拒绝。 */
  const versionOf = useCallback((id: string): string | undefined => {
    return store.records.find((item) => item.row.id === id)?.version;
  }, [store.records]);

  const openEditor = useCallback((row: LabelRow | null) => {
    setOriginalRow(row);
    setDraft(row ? draftFromRow(row) : newEditorDraft());
    setEditorError('');
    setMode('editor');
  }, []);

  /** 确认/跳过后与旧页 nextRecord 一致：定位到下一条待答，否则落到空状态。 */
  const nextRecord = useCallback((list: RecordItem[], setActive: (id: string | null) => void) => {
    const pending = list.find(needsAnswer);
    setActive(pending ? pending.row.id : null);
    setMode('answer');
  }, []);

  const handleConfirm = useCallback(
    async (row: LabelRow, qid: string, choice: string, reason: string) => {
      const question = row.questions[qid];
      if (!question) throw new Error('问题不存在');
      const next = clone(row);
      next.gold = { ...next.gold, [qid]: buildGold(question, choice) };
      next.reviewed = true;
      if (reason) next.annotation = { ...(next.annotation ?? {}), reason };
      validateRow(next);
      await updateRecord(next.id, next, versionOf(next.id));
      toast.show('已确认并保存');
      const list = await store.refresh();
      nextRecord(list, store.setActiveId);
    },
    [nextRecord, store, toast],
  );

  const handleSkip = useCallback(
    async (row: LabelRow) => {
      // onSkip 经 AnswerPanel 以 void 调用：这里自行兜底，失败用 toast 提示而非静默拒绝。
      try {
        await skipRecord(row.id, true, versionOf(row.id));
        toast.show('已跳过，可在「已跳过」找回');
        const list = await store.refresh();
        nextRecord(list, store.setActiveId);
      } catch (cause) {
        toast.show(errorMessage(cause));
      }
    },
    [nextRecord, store, toast],
  );

  const handleDelete = useCallback(
    (row: LabelRow) => {
      confirm('删除记录', `确定删除「${recordTitle(row)}」？`, () => {
        void (async () => {
          await deleteRecord(row.id, versionOf(row.id));
          store.setActiveId(null);
          toast.show('已删除');
          await store.refresh();
        })().catch((cause: unknown) => toast.show(errorMessage(cause)));
      });
    },
    [confirm, store, toast],
  );

  const handleSave = useCallback(() => {
    if (!draft) return;
    try {
      const row = fromEditor(draft, originalRow);
      void (async () => {
        if (originalRow) {
          await updateRecord(row.id, row, versionOf(row.id));
        } else {
          await createRecord(row);
        }
        store.setActiveId(row.id);
        setMode('answer');
        setDraft(null);
        setOriginalRow(null);
        toast.show('场景已保存');
        await store.refresh();
      })().catch((cause: unknown) => {
        setEditorError(errorMessage(cause));
      });
    } catch (cause) {
      setEditorError(errorMessage(cause));
    }
  }, [draft, originalRow, store, toast]);

  const handleSeedLife = useCallback(() => {
    void (async () => {
      const result = await seedLife();
      toast.show(`生活题：新增 ${result.added}，已存在 ${result.skipped}`);
      await store.refresh();
    })().catch((cause: unknown) => toast.show(errorMessage(cause)));
  }, [store, toast]);

  const selectFromList = useCallback(
    (item: RecordItem) => {
      store.setActiveId(item.row.id);
      setMode('answer');
      if (store.filter === 'skipped' && item.skipped) {
        confirm('恢复记录', '重新加入待回答？', () => {
          void (async () => {
            await unskipRecord(item.row.id, versionOf(item.row.id));
            await store.refresh();
          })().catch((cause: unknown) => toast.show(errorMessage(cause)));
        });
      }
    },
    [confirm, store, toast],
  );

  const record = store.currentRecord;
  const showEmpty = mode === 'answer' && !record;
  const emptyHasAny = store.records.length > 0;

  return (
    <div className="label-page">
      <div className="page-heading row between">
        <div>
          <h1>待回答</h1>
          <p className="muted label">选择你认可的下一步行动。</p>
        </div>
        {store.syncedAt ? (
          <span className="small muted" data-testid="synced-at">
            已同步 {String(store.syncedAt.getHours()).padStart(2, '0')}:
            {String(store.syncedAt.getMinutes()).padStart(2, '0')}
          </span>
        ) : null}
      </div>

      {store.loadError ? <p className="error label" role="alert">{store.loadError}</p> : null}

      <div className="label-layout">
        <aside className="panel label-sidebar">
          <div className="panel-body stack">
            <div className="sidebar-progress">
              <div className="label muted">正式记录</div>
              <div className="count">
                {store.formalCount} <small>/ {store.stats?.goal ?? DEFAULT_GOAL}</small>
              </div>
              <div className="goal-line" aria-hidden="true">
                <span
                  style={{
                    width: `${Math.min(
                      100,
                      Math.round((store.formalCount / (store.stats?.goal ?? DEFAULT_GOAL)) * 100),
                    )}%`,
                  }}
                />
              </div>
            </div>

            <div className="filters" role="tablist" aria-label="记录筛选">
              {FILTERS.map(({ kind, label }) => (
                <button
                  key={kind}
                  type="button"
                  data-filter={kind}
                  aria-pressed={store.filter === kind}
                  onClick={() => store.setFilter(kind)}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="case-list">
              {store.filteredRecords.map((item) => (
                <button
                  key={item.row.id}
                  type="button"
                  className="case-item"
                  aria-current={item.row.id === store.activeId}
                  onClick={() => selectFromList(item)}
                >
                  <span className="title">{recordTitle(item.row)}</span>
                  <span className="meta">
                    <span>
                      {item.row.group_id.startsWith('dia-') ? '日记 · ' : ''}
                      {workflowLabelOf(item.row.workflow)}
                    </span>
                    <span>
                      {item.skipped ? '已跳过' : isDone(item) ? '已确认' : '待回答'}
                    </span>
                  </span>
                </button>
              ))}
            </div>

            <div className="small">
              <div className="label muted">按场景</div>
              {WORKFLOWS.map((name) => (
                <div key={name}>
                  {WORKFLOW_LABELS[name]}{' '}
                  <strong>{store.stats?.by_workflow[name] ?? 0}</strong>
                </div>
              ))}
            </div>

            <button type="button" className="primary" onClick={() => openEditor(null)}>
              ＋ 新建真实场景
            </button>
            <Link to="/generate" className="button-link">智能出题</Link>
          </div>
        </aside>

        <section className="workspace">
          {mode === 'editor' && draft ? (
            <SceneEditor
              draft={draft}
              originalExists={originalRow !== null}
              error={editorError}
              onChange={setDraft}
              onBack={() => setMode('answer')}
              onSave={handleSave}
            />
          ) : record ? (
            <AnswerPanel
              key={record.row.id}
              record={record}
              onEdit={(row) => openEditor(row)}
              onDelete={handleDelete}
              onSkip={(row) => void handleSkip(row)}
              onConfirm={handleConfirm}
            />
          ) : null}
        </section>
      </div>

      {showEmpty && emptyHasAny ? (
        <section className="empty" data-testid="empty-pending">
          <h2>还没有待回答的场景</h2>
          <p className="muted label">可以记录真实决策，或先生成一批合成题。</p>
          <div className="row empty-actions">
            <button type="button" className="primary" onClick={() => openEditor(null)}>
              记录我的场景
            </button>
            <Link to="/diary" className="button-link">写日记，AI 拆解</Link>
            <Link to="/generate" className="button-link">智能出题</Link>
          </div>
        </section>
      ) : null}
      {showEmpty && !emptyHasAny ? (
        <section className="empty" data-testid="empty-none">
          <h2>还没有任何记录</h2>
          <p className="muted label">先体验演示题，或载入内置生活题库。</p>
          <div className="row empty-actions">
            <button type="button" className="primary" onClick={() => openEditor(null)}>
              记录我的场景
            </button>
            <button type="button" onClick={handleSeedLife}>添加生活题</button>
          </div>
        </section>
      ) : null}

      <DialogHost request={confirmRequest} onClose={() => setConfirmRequest(null)} />
    </div>
  );
}
