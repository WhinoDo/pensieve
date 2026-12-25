import { errorMessage } from '../../ui/errors';
import { useEffect, useState } from 'react';
import {
  answerJudgment,
  reviewJudgment,
  previewJudgment,
  judgment,
  type Judgment,
  type CasePreview,
} from '../writing/api';

/** 状态说明文案：避免嵌套三元，逐状态返回。 */
function statusMessage(item: Judgment): string {
  if (item.status === 'approved') {
    return item.usage.training ? '已允许训练，可进入导出资格检查。' : '仅保存确认，未允许训练。';
  }
  if (item.status === 'deferred') return '已暂缓，不生成训练标签。';
  if (item.status === 'revoked') return '确认已撤回，旧导出已失效。';
  return '实际做了什么，与现在认可什么，分别记录。';
}

export function JudgmentReview({
  item,
  onChange,
}: {
  item: Judgment;
  onChange: (item: Judgment) => void;
}) {
  const [option, setOption] = useState('');
  const [checked, setChecked] = useState(false);
  const [training, setTraining] = useState(item.usage.training);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [preview, setPreview] = useState<CasePreview | null>(null);
  /** 危险动作的就地二次确认：撤回本人确认，或驳回为无效判断。 */
  const [confirming, setConfirming] = useState<'revoke' | 'reject' | null>(null);

  // item 变化（切换案例或服务端返回新版本）时重新同步本地状态，避免沿用上一个案例的旧值。
  // 已保存过的选择回填到单选框，用户能直接看到当前选的是哪一项。
  useEffect(() => {
    setOption(item.label?.option_id ?? '');
    setChecked(false);
    setTraining(item.usage.training);
    setPreview(null);
    setConfirming(null);
  }, [item]);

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

  const chosen = item.options.find((o) => o.option_id === item.label?.option_id)?.text;

  return (
    <section className="judgment-review ps-stack" aria-label="本人确认">
      <div className="ps-toolbar">
        <div className="ps-focus-tags">
          <h3
            className={`ps-badge${item.status === 'approved' ? ' ps-badge--pro' : ' ps-badge--issue'}`}
            style={{ margin: 0, fontWeight: 600 }}
          >
            {item.status === 'approved' ? '已由本人确认' : '本人确认'}
          </h3>
          {chosen ? (
            <span className="ps-badge ps-badge--option">你的认可选择：{chosen}</span>
          ) : null}
        </div>
        <span className="muted" style={{ fontSize: '12px' }}>
          {statusMessage(item)}
        </span>
      </div>

      {error ? (
        <div className="ps-banner ps-banner--error" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            disabled={busy}
            onClick={() => void run(async () => onChange(await judgment(item.case_id)))}
          >
            刷新案例
          </button>
        </div>
      ) : null}

      <fieldset disabled={busy} className="ps-card-muted ps-stack" style={{ margin: 0 }}>
        <legend style={{ padding: '0 6px', fontSize: '12px', fontWeight: 600, color: 'var(--ink)' }}>
          {item.question.prompt}
        </legend>
        <div className="ps-choice-list">
          {item.options.map((o, idx) => {
            const selected = option === o.option_id;
            return (
              <label
                key={o.option_id}
                className={`ps-choice-row judgment-choice${selected ? ' is-selected' : ''}`}
              >
                <input
                  type="radio"
                  name={`choice-${item.case_id}`}
                  checked={selected}
                  onChange={() => setOption(o.option_id)}
                />
                {idx < 9 ? (
                  <span
                    className="ps-kbd"
                    aria-hidden="true"
                    data-shortcut={String(idx + 1)}
                    style={{ marginRight: 6 }}
                  />
                ) : null}
                <span>{o.text}</span>
              </label>
            );
          })}
        </div>
        <div className="ps-focus-primary-actions">
          <button
            type="button"
            className="ps-btn ps-btn--primary ps-btn--sm"
            disabled={!option || option === item.label?.option_id}
            onClick={() => void run(async () => onChange(await answerJudgment(item, 'select', option)))}
          >
            保存选择
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            onClick={() => void run(async () => onChange(await answerJudgment(item, 'uncertain')))}
          >
            不确定
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            onClick={() =>
              void run(async () => onChange(await answerJudgment(item, 'need_more_information')))
            }
          >
            信息不足
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            onClick={() => void run(async () => onChange(await answerJudgment(item, 'skip')))}
          >
            稍后再答
          </button>
        </div>
      </fieldset>

      {item.label && (item.status === 'needs_review' || item.status === 'approved') ? (
        <fieldset disabled={busy} className="ps-card-muted ps-stack" style={{ margin: 0 }}>
          <legend style={{ padding: '0 6px', fontSize: '12px', fontWeight: 600, color: 'var(--ink)' }}>
            核对与用途
          </legend>
          <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
            尚未记录的时间、精力和目标保留为未知，不从结果反推。
          </p>
          <label className="ps-check-row">
            <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
            <span>我已核对原文，选项及认可选择无误</span>
          </label>
          <label className="ps-check-row">
            <input type="checkbox" checked={training} onChange={(e) => setTraining(e.target.checked)} />
            <span>允许这条判断用于训练</span>
          </label>
          <div>
            <button
              type="button"
              className="ps-btn ps-btn--primary ps-btn--sm"
              disabled={!checked}
              onClick={() => void run(async () => onChange(await reviewJudgment(item, 'approve', training)))}
            >
              确认并保存用途
            </button>
          </div>
        </fieldset>
      ) : null}

      <div className="ps-focus-secondary-actions">
        <button
          type="button"
          className="ps-btn ps-btn--ghost ps-btn--sm"
          disabled={busy}
          onClick={() => void run(async () => setPreview(await previewJudgment(item)))}
        >
          查看训练输入
        </button>
        {item.status === 'approved' ? (
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            disabled={busy || confirming !== null}
            onClick={() => setConfirming('revoke')}
          >
            撤回确认
          </button>
        ) : null}
        {!['approved', 'rejected'].includes(item.status) ? (
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            disabled={busy || confirming !== null}
            onClick={() => setConfirming('reject')}
          >
            这不是有效判断
          </button>
        ) : null}
      </div>

      {confirming ? (
        <div className="ps-banner ps-banner--warn" role="group" aria-label="二次确认">
          <span>
            {confirming === 'revoke'
              ? '撤回后，这条判断不再算本人确认，已生成的导出会失效。'
              : '标记为无效后，这条案例不再进入核对和训练。'}
          </span>
          <span className="ps-focus-secondary-actions">
            <button
              type="button"
              className="ps-btn ps-btn--sm"
              autoFocus
              disabled={busy}
              onClick={() => setConfirming(null)}
            >
              取消
            </button>
            <button
              type="button"
              className="ps-btn ps-btn--danger ps-btn--sm"
              disabled={busy}
              onClick={() => {
                const action = confirming;
                void run(async () => {
                  onChange(await reviewJudgment(item, action));
                  setConfirming(null);
                });
              }}
            >
              {confirming === 'revoke' ? '确认撤回' : '确认标记无效'}
            </button>
          </span>
        </div>
      ) : null}

      {preview ? (
        <div className="ps-card-muted ps-stack">
          <p style={{ margin: 0, fontSize: '12.5px', fontWeight: 550 }}>
            训练问题：{preview.model_input?.questions[0]?.text}
          </p>
          <p className="muted" style={{ margin: 0, fontSize: '12px' }}>
            输入只包含已知情境和候选选项；原文证据、实际行为和事后结果不作为输入。
          </p>
          <details>
            <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
              实际输入与目标 · 版本 {item.case_version}
            </summary>
            <pre className="ps-code-pre" style={{ marginTop: 8 }}>
              {JSON.stringify(preview.model_input, null, 2)}
            </pre>
          </details>
          {preview.blocking_reasons.length > 0 ? (
            <p className="ps-banner ps-banner--warn" style={{ margin: 0 }}>
              {preview.blocking_reasons.includes('training_input_too_long')
                ? '输入过长，请缩短记录后重新整理。'
                : '当前还不能导出：需要本人确认、允许训练且来源有效。'}
            </p>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
