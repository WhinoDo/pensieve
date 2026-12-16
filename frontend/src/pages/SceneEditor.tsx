import type { EditorDraft } from '../types/data';
import { SOURCE_KEYS, type SourceKind } from '../types/data';
import { WORKFLOW_LABELS, WORKFLOWS } from '../types/label';
const SOURCE_LABELS: Record<SourceKind, string> = {
  real: '即时记录',
  reconstructed: '历史还原',
  synthetic: '合成场景',
};

/** 行标识：与用户可编辑的 key 分开，改 key 不会导致整行重挂载/丢焦点。 */
let uidSeq = 0;
function uid(): string {
  uidSeq += 1;
  return `task-${uidSeq}`;
}

/** 取第一个尚未被占用的 A–H 字母。 */
function firstFreeKey(tasks: EditorDraft['tasks']): string {
  const used = new Set(tasks.map((task) => task.key));
  for (let code = 65; code <= 72; code += 1) {
    const letter = String.fromCharCode(code);
    if (!used.has(letter)) return letter;
  }
  return 'H';
}

interface SceneEditorProps {
  draft: EditorDraft;
  originalExists: boolean;
  error: string;
  onChange: (next: EditorDraft) => void;
  onBack: () => void;
  onSave: () => void;
}

/** 场景编辑器：字段与旧页一一对应；草稿状态提升到页面级，切换面板输入不丢。 */
export function SceneEditor({ draft, originalExists, error, onChange, onBack, onSave }: SceneEditorProps) {
  const patch = (part: Partial<EditorDraft>) => onChange({ ...draft, ...part });

  function patchTask(index: number, part: Partial<EditorDraft['tasks'][number]>) {
    onChange({
      ...draft,
      tasks: draft.tasks.map((task, at) => (at === index ? { ...task, ...part } : task)),
    });
  }

  function addTask() {
    if (draft.tasks.length >= 8) return;
    onChange({
      ...draft,
      // 新行取第一个未被占用的字母：不再按位置重排，否则会覆盖用户手改的 key
      tasks: [
        ...draft.tasks,
        { uid: uid(), key: firstFreeKey(draft.tasks), action: '', duration: '', deadline: '', delay: '' },
      ],
    });
  }

  function removeTask(index: number) {
    // 与「候选行动（2–8）」下限一致：低于 2 个时不再删除，避免保存时才报「需要 2–8 个候选行动」。
    if (draft.tasks.length <= 2) return;
    onChange({
      ...draft,
      // 删除不重排：重排会把剩余行的 key 一起改掉，用户已填的对应关系就乱了
      tasks: draft.tasks.filter((_, at) => at !== index),
    });
  }

  return (
    <article className="panel editor-task">
      <div className="panel-head">
        <h2>{originalExists ? '编辑场景' : '新建真实场景'}</h2>
      </div>
      <div className="panel-body stack">
        <div className="form-grid">
          <label>
            决策时间
            <input
              type="datetime-local"
              value={draft.datetime}
              onChange={(event) => patch({ datetime: event.target.value })}
            />
          </label>
          <label>
            事件分组 group_id
            <input
              value={draft.group_id}
              onChange={(event) => patch({ group_id: event.target.value })}
            />
          </label>
          <label>
            来源
            <select
              value={draft.source}
              onChange={(event) => patch({ source: event.target.value })}
            >
              {SOURCE_KEYS.map((key) => (
                <option key={key} value={key}>{SOURCE_LABELS[key]}</option>
              ))}
            </select>
          </label>
          <label>
            标注原则版本
            <input
              value={draft.label_version}
              onChange={(event) => patch({ label_version: event.target.value })}
            />
          </label>
          <label>
            场景类型
            <select
              value={draft.workflow}
              onChange={(event) => patch({ workflow: event.target.value })}
            >
              {WORKFLOWS.map((key) => (
                <option key={key} value={key}>{WORKFLOW_LABELS[key]}</option>
              ))}
            </select>
          </label>
          <label>
            可用分钟
            <input
              inputMode="numeric"
              value={draft.available}
              onChange={(event) => patch({ available: event.target.value })}
            />
          </label>
          <label className="full">
            精力 / 睡眠 / 情绪
            <input
              value={draft.energy}
              onChange={(event) => patch({ energy: event.target.value })}
            />
          </label>
          <label className="full">
            当前目标
            <input
              value={draft.goal}
              onChange={(event) => patch({ goal: event.target.value })}
            />
          </label>
          <label className="full">
            固定安排与硬约束（一行一条）
            <textarea
              rows={3}
              value={draft.constraints}
              onChange={(event) => patch({ constraints: event.target.value })}
            />
          </label>
        </div>

        <div className="row between">
          <h3>候选行动（2–8）</h3>
          <button type="button" onClick={addTask}>＋ 添加候选行动</button>
        </div>
        <div className="task-fields head small muted">
          <span>选</span><span>行动</span><span>耗时</span><span>截止</span><span>后果</span><span />
        </div>
        <div>
          {draft.tasks.map((task, index) => (
            <div key={task.uid} className="task-fields">
              <input
                maxLength={1}
                aria-label="选项"
                value={task.key}
                onChange={(event) => {
                  // 键位必须是单个大写 A–H（与 validateEditor 一致）：其余输入不生效，
                  // 小写自动转大写，避免拖到保存时才报「行动标识需要是 A–H」。
                  const next = event.target.value.toUpperCase();
                  if (!/^[A-H]$/.test(next)) return;
                  // 键位必须唯一：两行同字母要到保存时才报错，用户毫无提示
                  if (draft.tasks.some((t, at) => at !== index && t.key === next)) return;
                  patchTask(index, { key: next });
                }}
              />
              <input
                placeholder="具体行动"
                aria-label="行动"
                value={task.action}
                onChange={(event) => patchTask(index, { action: event.target.value })}
              />
              <input
                placeholder="耗时(分)"
                inputMode="numeric"
                aria-label="耗时"
                value={task.duration}
                onChange={(event) => patchTask(index, { duration: event.target.value })}
              />
              <input
                placeholder="截止"
                aria-label="截止"
                value={task.deadline}
                onChange={(event) => patchTask(index, { deadline: event.target.value })}
              />
              <input
                placeholder="推迟后果"
                aria-label="推迟后果"
                value={task.delay}
                onChange={(event) => patchTask(index, { delay: event.target.value })}
              />
              <button type="button" onClick={() => removeTask(index)}>移除</button>
            </div>
          ))}
        </div>

        {error ? <p className="error label" role="alert">{error}</p> : null}
        <div className="editor-footer row between">
          <button type="button" onClick={onBack}>返回答题</button>
          <button type="button" className="primary" onClick={onSave}>保存场景，开始回答</button>
        </div>
      </div>
    </article>
  );
}
