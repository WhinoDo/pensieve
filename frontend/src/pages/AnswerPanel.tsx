import { useEffect, useMemo, useRef, useState } from 'react';
import {
  type LabelRow,
  type RecordItem,
  criteriaEntries,
  currentQuestion,
} from '../types/label';
import { recordTitle } from '../hooks/useLabelStore';

/** 已有 gold 的记录（如日记拆解预填）初始选中该答案：核对无误即可直接确认。 */
function initialChoice(row: LabelRow): string | null {
  const current = currentQuestion(row);
  if (!current) return null;
  const gold = row.gold[current.qid];
  if (!gold) return null;
  const key = String(gold.answer);
  const known = criteriaEntries(current.question).some(([optionKey]) => optionKey === key);
  return known ? key : null;
}

interface AnswerPanelProps {
  record: RecordItem;
  onEdit: (row: LabelRow) => void;
  onDelete: (row: LabelRow) => void;
  onSkip: (row: LabelRow) => void;
  onConfirm: (row: LabelRow, qid: string, choice: string, reason: string) => Promise<void>;
}

/** 场景上下文：时间/可用分钟/精力/目标/约束 + 候选行动表（与旧页 contextHTML 等价）。 */
function SceneContext({ row }: { row: LabelRow }) {
  const state = row.state;
  const constraints = state.constraints ?? [];
  return (
    <div>
      <div className="context-pairs">
        <div>
          <div className="label muted">时间</div>
          <div>{state.datetime}</div>
        </div>
        <div>
          <div className="label muted">可用分钟</div>
          <div>{String(state.available_minutes)}</div>
        </div>
        <div>
          <div className="label muted">精力</div>
          <div>{state.energy}</div>
        </div>
        <div className="wide">
          <div className="label muted">当前目标</div>
          <div>{state.current_goal}</div>
        </div>
        <div className="wide">
          <div className="label muted">固定约束</div>
          <ul className="compact">
            {constraints.length > 0
              ? constraints.map((item) => <li key={item}>{item}</li>)
              : <li>无</li>}
          </ul>
        </div>
      </div>
      <div className="table-scroll">
        <table className="task-table">
          <thead>
            <tr>
              <th>选项</th><th>行动</th><th>耗时</th><th>截止</th><th>推迟后果</th>
            </tr>
          </thead>
          <tbody>
            {state.tasks.map((task) => (
              <tr key={task.id}>
                <td>{task.id}</td>
                <td>{task.action}</td>
                <td>{task.duration_minutes == null ? '—' : `${task.duration_minutes} 分`}</td>
                <td>{task.deadline || '—'}</td>
                <td>{task.delay_cost || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** 答题面板：场景 + 选项单选 + 可选理由 + 跳过/确认（用户流与旧页等价）。 */
export function AnswerPanel({ record, onEdit, onDelete, onSkip, onConfirm }: AnswerPanelProps) {
  const row = record.row;
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const current = currentQuestion(row);
  const options = current ? criteriaEntries(current.question) : [];

  // gold 预填选择只算一次，并在用户改选后隐藏「已预选」提示。
  const preselected = useMemo(() => initialChoice(row), [row]);
  const [selected, setSelected] = useState<string | null>(preselected);

  // 问题内容签名：行 id 不变但问题/选项被替换（如 store 刷新拿到新内容）时重置作答状态。
  const questionKey = current
    ? `${current.qid}:${options.map(([key, label]) => `${key}=${label}`).join('|')}`
    : '';
  const lastQuestionKey = useRef(questionKey);
  useEffect(() => {
    if (lastQuestionKey.current === questionKey) return;
    lastQuestionKey.current = questionKey;
    setSelected(preselected);
    setReason('');
    setError('');
  }, [questionKey, preselected]);

  async function handleConfirm() {
    if (!current) return;
    // 提交前校验选择仍在当前选项里，防止残留的失效键被直接提交。
    const choice =
      selected !== null && options.some(([key]) => key === selected) ? selected : null;
    if (!choice) {
      setError('请选择一个行动');
      return;
    }
    setError('');
    setSubmitting(true);
    try {
      await onConfirm(row, current.qid, choice, reason.trim());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <article className="panel">
        <div className="panel-head row between">
          <h2>场景</h2>
          <div className="row">
            <button type="button" onClick={() => onEdit(row)}>编辑场景</button>
            <button type="button" className="danger" onClick={() => onDelete(row)}>删除</button>
          </div>
        </div>
        <div className="panel-body">
          <SceneContext row={row} />
        </div>
      </article>

      <article className="panel answer-panel">
        <div className="panel-head"><h2>你的选择</h2></div>
        <div className="panel-body stack">
          <p className="label">{current?.question.instructions}</p>
          {preselected && selected === preselected ? (
            <p className="small muted">已按日记实际做法预选（AI 拆解），核对或改选后确认。</p>
          ) : null}
          <div className="options">
            {options.map(([key, label]) => (
              <label key={key} className="option-card">
                <input
                  type="radio"
                  name="answer"
                  value={key}
                  checked={selected === key}
                  onChange={() => {
                    setSelected(key);
                    setError('');
                  }}
                />
                <span><strong>{key}</strong> · {label}</span>
              </label>
            ))}
          </div>
          <details className="reason-fold">
            <summary>选择理由（可选，不进入模型输入）</summary>
            <textarea
              rows={3}
              placeholder="写下你做这个选择的取舍原则"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
            />
          </details>
          {error ? (
            <p className="error label" role="alert">{error}</p>
          ) : null}
          <div className="answer-footer row between">
            <button type="button" disabled={submitting} onClick={() => onSkip(row)}>这题不回答，跳过</button>
            <button
              type="button"
              className="primary"
              disabled={submitting}
              onClick={() => void handleConfirm()}
            >
              确认答案并下一条
            </button>
          </div>
        </div>
      </article>
      <p className="visually-hidden" data-testid="current-record-title">{recordTitle(row)}</p>
    </>
  );
}
