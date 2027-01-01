import { useRef, useState } from 'react';
import { ConfirmDialog } from '../../ui/motion';
import { applyJsonl, previewJsonl, type JsonlPreview, type JsonlStatus } from './api';
import { characterCount, MAX_JSONL_CHARS, readJsonl } from './files';
import { messageOf, usePendingGuard } from './shared';
import './inbox.css';

const STATUS_LABELS: Record<JsonlStatus, string> = {
  new: '新增',
  new_version: '新版本',
  duplicate: '重复',
  conflict: '冲突',
  invalid: '无效',
};

export function JsonlImport({ onImported }: { onImported?: () => void } = {}) {
  const [content, setContent] = useState('');
  const [fileName, setFileName] = useState('');
  const [preview, setPreview] = useState<JsonlPreview | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [clearing, setClearing] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  usePendingGuard(Boolean(content || busy));

  function changeContent(value: string, name = '') {
    setContent(value);
    setFileName(name);
    setPreview(null);
    setSelected(new Set());
    setError('');
    setMessage('');
  }

  async function readFile(file: File) {
    setBusy('正在读取 JSONL…');
    setError('');
    try {
      changeContent(await readJsonl(file), file.name);
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  async function makePreview() {
    setError('');
    setMessage('');
    setPreview(null);
    setSelected(new Set());
    if (characterCount(content) > MAX_JSONL_CHARS) {
      setError('JSONL 最多 2000 万字，请分批导入。');
      return;
    }
    setBusy('正在校验 JSONL…');
    try {
      const next = await previewJsonl(content);
      const conflicting = new Set(next.items.filter((item) => item.status === 'conflict').map((item) => item.id));
      setPreview(next);
      setSelected(
        new Set(
          next.items
            .filter((item) => (item.status === 'new' || item.status === 'new_version') && !conflicting.has(item.id))
            .map((item) => item.id),
        ),
      );
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  async function confirmImport() {
    if (!preview || !selected.size || busy) return;
    const conflicting = new Set(preview.items.filter((item) => item.status === 'conflict').map((item) => item.id));
    const ids = [
      ...new Set(
        preview.items
          .filter(
            (item) =>
              selected.has(item.id) &&
              !conflicting.has(item.id) &&
              (item.status === 'new' || item.status === 'new_version'),
          )
          .map((item) => item.id),
      ),
    ];
    if (!ids.length) return;
    setBusy('正在导入 JSONL…');
    setError('');
    try {
      const result = await applyJsonl(content, preview.content_hash, ids);
      const unfinished = preview.items.some(
        (item) =>
          item.status === 'invalid' ||
          item.status === 'conflict' ||
          ((item.status === 'new' || item.status === 'new_version') && !ids.includes(item.id)),
      );
      if (unfinished) {
        setPreview(null);
        setSelected(new Set());
      } else {
        changeContent('');
      }
      setMessage(
        `已导入 ${result.added} 条，跳过 ${result.skipped} 条。可前往「核对 → 已沉淀」查看。${
          unfinished ? '原内容仍保留，可修改后重新预览或明确清空。' : ''
        }`,
      );
      onImported?.();
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  const [textareaFocused, setTextareaFocused] = useState(false);
  const conflicting = new Set(preview?.items.filter((item) => item.status === 'conflict').map((item) => item.id));

  return (
    <section className="ps-card jsonl-panel" aria-labelledby="jsonl-import-heading">
      <div className="ps-section-head" style={{ marginBottom: 2 }}>
        <h2 id="jsonl-import-heading">个人数据集 JSONL 导入</h2>
        <div className="ps-focus-secondary-actions">
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            disabled={Boolean(busy)}
            onClick={() => input.current?.click()}
          >
            选择 JSONL 文件
          </button>
          <input
            ref={input}
            hidden
            type="file"
            accept=".jsonl,.txt,text/plain,application/json"
            aria-label="JSONL 文件"
            onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              if (file) {
                void readFile(file);
                event.currentTarget.value = '';
              }
            }}
          />
          {fileName ? <span className="ps-badge">{fileName}</span> : null}
        </div>
      </div>

      <p className="ps-section-desc" style={{ marginBottom: 4 }}>
        导入到「核对 → 已沉淀」，不会自动批准或用于训练。JSONL 导入不支持资料库批次撤销。
      </p>

      <label className="ps-payload-field">
        <span>JSONL 内容</span>
        <textarea
          className="ps-textarea"
          value={content}
          disabled={Boolean(busy)}
          rows={content || textareaFocused ? 5 : 2}
          spellCheck={false}
          placeholder="每行一条 personal-dataset/1 数据，也可以在此粘贴。"
          onFocus={() => setTextareaFocused(true)}
          onBlur={() => setTextareaFocused(false)}
          onChange={(event) => changeContent(event.target.value)}
        />
      </label>

      <div className="ps-focus-primary-actions">
        <button
          type="button"
          className="ps-btn ps-btn--soft ps-btn--sm"
          disabled={Boolean(busy) || !content.trim()}
          onClick={() => void makePreview()}
        >
          预览 JSONL
        </button>
        <button
          type="button"
          className="ps-btn ps-btn--ghost ps-btn--sm"
          disabled={Boolean(busy) || !content}
          onClick={() => setClearing(true)}
        >
          清空 JSONL
        </button>
      </div>

      {error ? (
        <p role="alert" className="ps-banner ps-banner--error">
          {error}
        </p>
      ) : null}
      {busy || message ? (
        <p role="status" className="ps-banner ps-banner--success">
          {busy || message}
        </p>
      ) : null}

      {preview ? (
        <section aria-label="JSONL 预览" className="inbox-stage-block">
          <p className="inbox-counts">
            共 {preview.total} 条 · 新增 {preview.counts.new} · 新版本 {preview.counts.new_version} · 重复{' '}
            {preview.counts.duplicate} · 冲突 {preview.counts.conflict} · 无效 {preview.counts.invalid}
          </p>
          {preview.total === 0 ? <p className="inbox-drop-hint">没有可导入的数据。</p> : null}
          <ul className="inbox-staged-list">
            {preview.items.map((item) => {
              const eligible =
                (item.status === 'new' || item.status === 'new_version') && !conflicting.has(item.id);
              return (
                <li key={item.index} className="inbox-preview-row">
                  <label className="inbox-check">
                    <input
                      type="checkbox"
                      checked={eligible && selected.has(item.id)}
                      disabled={!eligible || Boolean(busy)}
                      aria-label={`选择 JSONL 第 ${item.index + 1} 条：${item.id}`}
                      onChange={(event) =>
                        setSelected((previous) => {
                          const next = new Set(previous);
                          if (event.target.checked) next.add(item.id);
                          else next.delete(item.id);
                          return next;
                        })
                      }
                    />
                    <span>
                      <strong>{item.display_text || item.id}</strong>
                      <small>
                        {item.id}
                        {item.item_version ? ` · 版本 ${item.item_version}` : ''}
                      </small>
                    </span>
                  </label>
                  <span
                    className={`ps-badge${
                      item.status === 'new' || item.status === 'new_version'
                        ? ' ps-badge--issue'
                        : item.status === 'invalid' || item.status === 'conflict'
                          ? ' ps-badge--danger'
                          : ''
                    }`}
                  >
                    {STATUS_LABELS[item.status]}
                  </span>
                  {item.error ? <p className="inbox-row-error">{item.error}</p> : null}
                </li>
              );
            })}
          </ul>
          <div>
            <button
              type="button"
              className="ps-btn ps-btn--primary"
              disabled={Boolean(busy) || selected.size === 0}
              onClick={() => void confirmImport()}
            >
              确认导入 JSONL（{selected.size} 条）
            </button>
          </div>
        </section>
      ) : null}

      <ConfirmDialog open={clearing} title="清空未确认的 JSONL？" onClose={() => setClearing(false)}>
        <p>这会清空此处尚未导入的内容，已收集的数据不受影响。</p>
        <div className="ps-modal-actions">
          <button type="button" className="ps-btn ps-btn--sm" autoFocus onClick={() => setClearing(false)}>
            保留内容
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            onClick={() => {
              changeContent('');
              setClearing(false);
            }}
          >
            确认清空 JSONL
          </button>
        </div>
      </ConfirmDialog>
    </section>
  );
}
