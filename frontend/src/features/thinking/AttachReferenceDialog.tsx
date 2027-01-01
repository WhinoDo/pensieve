import { useEffect, useRef, useState, type DragEvent } from 'react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import {
  extractReferenceBinaryFile,
  fetchKnowledgeDocuments,
  type AttachReferenceParams,
} from './api';
import type { KnowledgeDocumentItem, ThinkingNode } from './types';

export interface AttachReferenceDialogProps {
  open: boolean;
  targetNode: ThinkingNode | null;
  onClose: () => void;
  onSubmit: (
    params: Omit<AttachReferenceParams, 'diary_id' | 'parent_ckpt_id' | 'diary_body_snapshot' | 'current_graph'>,
  ) => Promise<void>;
}

type AttachTab = 'file' | 'paste' | 'inbox';

export function AttachReferenceDialog({
  open,
  targetNode,
  onClose,
  onSubmit,
}: AttachReferenceDialogProps) {
  const [tab, setTab] = useState<AttachTab>('file');
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [sourcePath, setSourcePath] = useState<string | null>(null);
  const [sourceKind, setSourceKind] = useState<'file' | 'paste'>('paste');
  const [createSourceNode, setCreateSourceNode] = useState(true);
  const [selectedDocId, setSelectedDocId] = useState<string>('');
  const [inboxQuery, setInboxQuery] = useState('');
  const [inboxDocs, setInboxDocs] = useState<KnowledgeDocumentItem[]>([]);
  const [loadingInbox, setLoadingInbox] = useState(false);
  const [extracting, setExtracting] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setCreateSourceNode(true);
    setInboxQuery('');
  }, [open]);

  useEscapeLayer(open, onClose);

  useEffect(() => {
    if (!open || tab !== 'inbox') return;
    const controller = new AbortController();
    setLoadingInbox(true);
    void fetchKnowledgeDocuments(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) {
          setInboxDocs(res.documents);
          // 仅在尚未选择时默认选中第一篇；不把选择项放进依赖，避免每点一项就重新请求、列表闪烁
          const first = res.documents[0];
          if (first) setSelectedDocId((prev) => prev || first.id);
        }
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : '读取收件箱资料失败');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingInbox(false);
      });
    return () => controller.abort();
  }, [open, tab]);

  if (!open) return null;

  const handleFilePicked = async (file: File | undefined) => {
    if (!file) return;
    setExtracting(true);
    setError(null);
    try {
      const extracted = await extractReferenceBinaryFile(file);
      if (!extracted.content.trim()) {
        throw new Error('文件中没有可提取的文字内容');
      }
      setTitle(file.name.replace(/\.[^.]+$/, '') || file.name);
      setContent(extracted.content);
      setSourceKind('file');
      setSourcePath(file.name);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : '解析文件失败');
    } finally {
      setExtracting(false);
    }
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragOver(false);
    const file = event.dataTransfer.files?.[0];
    void handleFilePicked(file);
  };

  const handleConfirm = async () => {
    if (submitting || extracting) return;
    setError(null);
    try {
      setSubmitting(true);
      const effectiveCreateSource = !targetNode ? true : createSourceNode;
      if (tab === 'inbox') {
        if (!selectedDocId) {
          setError('请先选择一份已有资料');
          return;
        }
        await onSubmit({
          parent_node_id: targetNode?.id ?? null,
          node_id: effectiveCreateSource ? null : (targetNode?.id ?? null),
          doc_id: selectedDocId,
          role: effectiveCreateSource ? 'source_node' : 'attached_ref',
          create_source_node: effectiveCreateSource,
        });
      } else {
        if (!title.trim() || !content.trim()) {
          setError('请先提供文献标题与正文内容（或拖入本地文件）');
          return;
        }
        await onSubmit({
          parent_node_id: targetNode?.id ?? null,
          node_id: effectiveCreateSource ? null : (targetNode?.id ?? null),
          title: title.trim(),
          content: content.trim(),
          source_kind: tab === 'file' ? sourceKind : 'paste',
          source_path: tab === 'file' && sourceKind === 'file' ? sourcePath : null,
          role: effectiveCreateSource ? 'source_node' : 'attached_ref',
          create_source_node: effectiveCreateSource,
        });
      }
      setTitle('');
      setContent('');
      setSourcePath(null);
      onClose();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : '挂载参考文献失败');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="tg-modal-backdrop"
      role="presentation"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="tg-ref-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="tg-ref-dialog-title"
      >
        <div className="tg-ref-dialog-header">
          <div>
            <h3 id="tg-ref-dialog-title">挂载参考文献</h3>
            <p className="tg-ref-dialog-sub">
              {targetNode
                ? `挂载至节点：「${targetNode.label.slice(0, 32)}」`
                : '将文献直接作为画布的首枚文献源节点起步'}
            </p>
          </div>
          <button
            type="button"
            className="tg-icon-btn"
            aria-label="关闭弹窗"
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <div className="tg-ref-tabs" role="tablist" aria-label="文献来源方式">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'file'}
            className={tab === 'file' ? 'is-active' : ''}
            onClick={() => setTab('file')}
          >
            上传本地文件
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'paste'}
            className={tab === 'paste' ? 'is-active' : ''}
            onClick={() => setTab('paste')}
          >
            粘贴文献摘录
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'inbox'}
            className={tab === 'inbox' ? 'is-active' : ''}
            onClick={() => setTab('inbox')}
          >
            选择已有收件箱资料
          </button>
        </div>

        <div className="tg-ref-dialog-body">
          {tab === 'file' ? (
            <div className="tg-ref-pane">
              <div
                className={`tg-ref-dropzone${dragOver ? ' is-drag-over' : ''}`}
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragOver(true);
                }}
                onDragLeave={(e) => {
                  if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                    setDragOver(false);
                  }
                }}
                onDrop={handleDrop}
                onClick={() => fileInputRef.current?.click()}
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".pdf,.docx,.xlsx,.csv,.tsv,.md,.markdown,.txt"
                  hidden
                  onChange={(e) => {
                    const picked = e.target.files?.[0];
                    e.target.value = '';
                    void handleFilePicked(picked);
                  }}
                />
                <strong>
                  {extracting
                    ? '正在沙箱子进程提取文件正文…'
                    : sourcePath
                      ? `已加载：${sourcePath}（${content.length.toLocaleString()} 字）`
                      : '拖拽 PDF / DOCX / Markdown / TXT 到此处，或点击选择文件'}
                </strong>
                <span>离线本地解析并按章节切分偏移索引，零云端上传</span>
              </div>

              {content ? (
                <div className="tg-ref-preview-fields">
                  <label className="tg-ref-field">
                    <span>文献标题</span>
                    <input
                      type="text"
                      value={title}
                      onChange={(e) => setTitle(e.target.value)}
                      maxLength={240}
                    />
                  </label>
                  <div className="tg-ref-excerpt-preview">
                    {content.slice(0, 260)}
                    {content.length > 260 ? '…' : ''}
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}

          {tab === 'paste' ? (
            <div className="tg-ref-pane">
              <label className="tg-ref-field">
                <span>文献标题 / 来源名称</span>
                <input
                  type="text"
                  placeholder="例如：SGLang RadixAttention 论文笔记"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  maxLength={240}
                />
              </label>
              <label className="tg-ref-field">
                <span>文献正文或关键章节（支持 Markdown 标题自动分块）</span>
                <textarea
                  rows={7}
                  placeholder="粘贴论文段落、技术文档或读书摘录…"
                  value={content}
                  onChange={(e) => {
                    setContent(e.target.value);
                    setSourceKind('paste');
                  }}
                />
              </label>
            </div>
          ) : null}

          {tab === 'inbox' ? (
            <div className="tg-ref-pane">
              {loadingInbox ? (
                <p className="tg-ref-hint">正在读取资料收件箱…</p>
              ) : inboxDocs.length === 0 ? (
                <p className="tg-ref-hint">资料收件箱暂无已导入文档，可切换到「上传本地文件」或「粘贴摘录」。</p>
              ) : (
                <>
                  {inboxDocs.length > 3 ? (
                    <label className="tg-ref-field" style={{ marginBottom: 8 }}>
                      <span className="sr-only">搜索收件箱资料</span>
                      <input
                        type="search"
                        aria-label="搜索收件箱资料"
                        placeholder="按标题或摘要快速筛选已导入资料…"
                        value={inboxQuery}
                        onChange={(e) => setInboxQuery(e.target.value)}
                      />
                    </label>
                  ) : null}
                  <div className="tg-ref-inbox-list" role="radiogroup" aria-label="选择收件箱文献">
                    {inboxDocs
                      .filter((doc) => {
                        const q = inboxQuery.trim().toLocaleLowerCase();
                        if (!q) return true;
                        return `${doc.title}\n${doc.preview}`.toLocaleLowerCase().includes(q);
                      })
                      .map((doc) => {
                        const checked = selectedDocId === doc.id;
                        return (
                          <label
                            key={doc.id}
                            className={`tg-ref-inbox-item${checked ? ' is-selected' : ''}`}
                          >
                            <input
                              type="radio"
                              name="inbox-ref-doc"
                              checked={checked}
                              onChange={() => setSelectedDocId(doc.id)}
                            />
                            <div className="tg-ref-inbox-meta">
                              <strong>{doc.title}</strong>
                              <span>
                                {doc.chars.toLocaleString()} 字 · {doc.chunk_count} 段
                              </span>
                              <p>{doc.preview}</p>
                            </div>
                          </label>
                        );
                      })}
                  </div>
                </>
              )}
            </div>
          ) : null}

          {targetNode ? (
            <label className="tg-ref-checkbox">
              <input
                type="checkbox"
                checked={createSourceNode}
                onChange={(e) => setCreateSourceNode(e.target.checked)}
              />
              <span>
                在画布生成独立的 <strong>文献源节点</strong>（推荐：便于直接从该文献向深层细化发散）
              </span>
            </label>
          ) : null}

          {error ? (
            <p className="tg-error-strip" role="alert">
              {error}
            </p>
          ) : null}
        </div>

        <div className="tg-ref-dialog-footer">
          <button type="button" className="tg-icon-btn" onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className="tg-focus-btn-primary"
            disabled={submitting || extracting}
            onClick={() => void handleConfirm()}
          >
            {submitting ? '正在索引并挂载…' : '确认挂载'}
          </button>
        </div>
      </div>
    </div>
  );
}
