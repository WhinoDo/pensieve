import { useEffect, useState } from 'react';
import { isImeKeyEvent } from '../../ui/ime';

const FIELD_LABELS: Record<string, string> = {
  statement: '事实',
  title: '事件',
  description: '描述',
  topic: '偏好主题',
  preferred: '偏好内容',
  scope: '适用情境',
  dimension: '状态维度',
  value: '状态值',
  situation: '当时情境',
  chosen: '实际选择',
  reported_reason: '当时的原因',
};

export function PayloadEditor({
  payload,
  onSave,
  onCancel,
}: {
  payload: Record<string, unknown>;
  onSave: (value: Record<string, unknown>) => Promise<void>;
  onCancel: () => void;
}) {
  const [value, setValue] = useState(payload);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  // payload 变化时重置表单，避免父组件切换记录后仍提交旧对象的数据。
  useEffect(() => {
    setValue(payload);
  }, [payload]);

  const editableEntries = Object.entries(value).filter(
    ([key, v]) =>
      Object.hasOwn(FIELD_LABELS, key) &&
      (v === null || typeof v === 'string' || typeof v === 'number'),
  );

  return (
    <form
      className="ps-payload-form"
      onSubmit={(e) => {
        e.preventDefault();
        setBusy(true);
        setError('');
        void onSave(value)
          .catch(() => setError('保存失败，请重试'))
          .finally(() => setBusy(false));
      }}
    >
      <div className="ps-payload-grid">
        {editableEntries.map(([key, v]) => (
          <label key={key} className="ps-payload-field">
            <span>{FIELD_LABELS[key]}</span>
            <input
              className="ps-input"
              disabled={busy}
              value={String(v ?? '')}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && isImeKeyEvent(e)) {
                  e.preventDefault();
                }
              }}
              onChange={(e) => {
                const next = e.target.value;
                setValue({
                  ...value,
                  [key]:
                    typeof v === 'number' && next.trim() !== '' && Number.isFinite(Number(next))
                      ? Number(next)
                      : next,
                });
              }}
            />
          </label>
        ))}
      </div>
      {error ? (
        <p className="ps-banner ps-banner--error" role="alert">
          {error}
        </p>
      ) : null}
      <div className="ps-payload-actions">
        <button type="button" className="ps-btn ps-btn--ghost ps-btn--sm" disabled={busy} onClick={onCancel}>
          取消
        </button>
        <button type="submit" className="ps-btn ps-btn--primary ps-btn--sm" disabled={busy}>
          {busy ? '正在保存…' : '确认更正'}
        </button>
      </div>
    </form>
  );
}
