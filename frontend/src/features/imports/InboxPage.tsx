import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type DragEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { isLocalDesktop } from '../../api/base';
import { useTouchInput } from '../../hooks/useTouchInput';
import { ConfirmDialog, EASE_OUT_EXPO, SegmentedPill, SideDrawer } from '../../ui/motion';
import { StructuredDocumentView } from '../../ui/StructuredDocumentView';
import { formatPlainExcerptSummary } from '../../ui/structuredDocument';
import {
  applyInbox,
  loadDocument,
  loadInbox,
  previewInbox,
  undoBatch,
  type InboxBatch,
  type InboxInput,
  type InboxItem,
  type InboxPreview,
} from './api';
import {
  batchUpdateKnowledgeMode,
  fetchKnowledgeDocuments,
  updateKnowledgeMode,
} from '../thinking/api';
import { KB_MODE_LABELS, KB_MODE_OPTIONS, type KbMode } from '../thinking/types';
import {
  characterCount,
  MAX_BATCH_CHARS,
  MAX_DOCUMENT_CHARS,
  MAX_FILES,
  readDocuments,
  SUPPORTED_FILE_ACCEPT,
  type FileWarnings,
} from './files';
import { formatTime, messageOf, usePendingGuard } from './shared';
import { buildAttachDocThinkingRoute } from '../writing/storageKeys';
import './inbox.css';

const STATUS_LABELS = { new: '新增', duplicate: '重复', invalid: '无效' } as const;
const FORMAT_CHIPS = ['MD', 'TXT', 'CSV', 'TSV', 'XLSX', 'DOCX', 'PDF'] as const;

const KB_RAIL_COLORS: Record<KbMode, string> = {
  context: 'var(--ps-issue)',
  sidecar: 'var(--ps-option)',
  off: 'var(--ps-border-strong)',
};

const KB_MODE_CYCLE_META: Record<KbMode, { tone: string; next: KbMode; tip: string }> = {
  context: {
    tone: 'ps-badge--issue',
    next: 'sidecar',
    tip: `当前：${KB_MODE_LABELS.context}（点击切换为「${KB_MODE_LABELS.sidecar}」）`,
  },
  sidecar: {
    tone: 'ps-badge--option',
    next: 'off',
    tip: `当前：${KB_MODE_LABELS.sidecar}（点击切换为「${KB_MODE_LABELS.off}」）`,
  },
  off: {
    tone: '',
    next: 'context',
    tip: `当前：${KB_MODE_LABELS.off}（点击切换为「${KB_MODE_LABELS.context}」）`,
  },
};

type KbFilter = 'all' | KbMode;
type Original = { id?: string; title: string; content: string; source: string; modified: string | null };

function hasRichMarkdownOrLatex(text: string): boolean {
  if (!text) return false;
  return (
    /^#{1,6}\s+\S/m.test(text) ||
    /```/.test(text) ||
    /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\$[^$\n0-9\s][^$\n]*?\$/.test(text) ||
    /^\|.+\|\s*$/m.test(text) ||
    /^(?:>\s+|[-*]\s+\S|\d+\.\s+\S)/m.test(text)
  );
}

export function InboxPage() {
  const navigate = useNavigate();
  const reduced = useReducedMotion();
  const [documents, setDocuments] = useState<InboxInput[]>([]);
  const [pasteTitle, setPasteTitle] = useState('');
  const [pasteContent, setPasteContent] = useState('');
  const [showPaste, setShowPaste] = useState(false);
  const [showSpecs, setShowSpecs] = useState(false);
  const [preview, setPreview] = useState<InboxPreview | null>(null);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [readReport, setReadReport] = useState('');
  const [rejected, setRejected] = useState<{ path: string; reason: string }[]>([]);
  const [fileWarnings, setFileWarnings] = useState<FileWarnings[]>([]);
  const [inventory, setInventory] = useState<InboxItem[]>([]);
  const [kbModes, setKbModes] = useState<Record<string, { mode: KbMode; chunks: number }>>({});
  const [updatingKbId, setUpdatingKbId] = useState<string | null>(null);
  const [batches, setBatches] = useState<InboxBatch[]>([]);
  const [batchesOpen, setBatchesOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [query, setQuery] = useState('');
  const [serverHits, setServerHits] = useState<Record<string, string> | null>(null);
  const [searchingFullText, setSearchingFullText] = useState(false);
  const [kbFilter, setKbFilter] = useState<KbFilter>('all');
  const [importKbMode, setImportKbMode] = useState<KbMode>('context');
  const [batchManageMode, setBatchManageMode] = useState(false);
  const [selectedDocIds, setSelectedDocIds] = useState<Set<string>>(() => new Set());
  const [batchUpdatingKb, setBatchUpdatingKb] = useState(false);
  const [original, setOriginal] = useState<Original | null>(null);
  const [originalViewMode, setOriginalViewMode] = useState<'rendered' | 'raw'>('rendered');
  const [detailBusy, setDetailBusy] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [clearing, setClearing] = useState(false);
  const [undoing, setUndoing] = useState<InboxBatch | null>(null);
  const [undoError, setUndoError] = useState('');
  const [dragging, setDragging] = useState(false);

  const touch = useTouchInput();
  const filesInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  const pasteInput = useRef<HTMLTextAreaElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const originalTriggerRef = useRef<HTMLElement | null>(null);
  const batchesTriggerRef = useRef<HTMLElement | null>(null);
  const listGeneration = useRef(0);
  const detailGeneration = useRef(0);

  usePendingGuard(Boolean(documents.length || pasteContent || pasteTitle || busy));

  const refresh = useCallback(async () => {
    const generation = ++listGeneration.current;
    setLoading(true);
    setListError('');
    try {
      const [data, kbData] = await Promise.all([
        loadInbox(),
        fetchKnowledgeDocuments().catch(() => null),
      ]);
      if (generation !== listGeneration.current) return;
      setInventory(data.documents);
      setBatches(data.batches);
      if (kbData) {
        const nextModes: Record<string, { mode: KbMode; chunks: number }> = {};
        for (const doc of kbData.documents) {
          nextModes[doc.id] = { mode: doc.kb_mode, chunks: doc.chunk_count };
        }
        setKbModes(nextModes);
      }
    } catch (cause) {
      if (generation === listGeneration.current) setListError(messageOf(cause));
    } finally {
      if (generation === listGeneration.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    return () => {
      listGeneration.current++;
      detailGeneration.current++;
    };
  }, [refresh]);

  useEffect(() => {
    folderInput.current?.setAttribute('webkitdirectory', '');
  }, []);

  useEffect(() => {
    const cleanQ = query.trim();
    if (cleanQ.length < 2) {
      setServerHits(null);
      setSearchingFullText(false);
      return;
    }
    let cancelled = false;
    setSearchingFullText(true);
    const timer = window.setTimeout(() => {
      void loadInbox(cleanQ)
        .then((res) => {
          if (cancelled) return;
          const hitMap: Record<string, string> = {};
          for (const doc of res.documents) {
            hitMap[doc.id] = doc.match_snippet || doc.preview || '';
          }
          setServerHits(hitMap);
        })
        .catch(() => {
          if (!cancelled) setServerHits(null);
        })
        .finally(() => {
          if (!cancelled) setSearchingFullText(false);
        });
    }, 160);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [query]);

  useEffect(() => {
    if (showPaste) pasteInput.current?.focus();
  }, [showPaste]);

  async function batchChangeSelectedKbMode(targetMode: KbMode) {
    if (selectedDocIds.size === 0 || batchUpdatingKb) return;
    setBatchUpdatingKb(true);
    setError('');
    try {
      const targetIds = Array.from(selectedDocIds);
      const res = await batchUpdateKnowledgeMode(targetIds, targetMode);
      setKbModes((prev) => {
        const next = { ...prev };
        for (const doc of res.documents) {
          next[doc.id] = { mode: doc.kb_mode, chunks: doc.chunk_count };
        }
        for (const id of targetIds) {
          if (!next[id]) next[id] = { mode: targetMode, chunks: 1 };
        }
        return next;
      });
      setSelectedDocIds(new Set());
      const modeLabel = KB_MODE_LABELS[targetMode];
      setMessage(`已将 ${res.updated} 份资料批量切换为「${modeLabel}」`);
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBatchUpdatingKb(false);
    }
  }

  function invalidate() {
    setPreview(null);
    setSelected(new Set());
    setError('');
    setMessage('');
  }

  function clearDraft() {
    setDocuments([]);
    setPasteTitle('');
    setPasteContent('');
    setReadReport('');
    setRejected([]);
    setFileWarnings([]);
    invalidate();
  }

  function resetFilters() {
    setQuery('');
    setKbFilter('all');
    setServerHits(null);
    setSearchingFullText(false);
    searchInputRef.current?.focus({ preventScroll: true });
  }

  async function addFiles(files: File[]) {
    if (!files.length || busy) return;
    setBusy('正在读取文件…');
    setError('');
    try {
      const result = await readDocuments(files, documents, (progress) => {
        setBusy(
          `${progress.extracting ? '正在提取文本' : '正在读取文本'}（${progress.current}/${progress.total}）：${progress.path}`,
        );
      });
      if (result.documents.length) {
        setDocuments((previous) => [...previous, ...result.documents]);
        invalidate();
      }
      setReadReport(
        `已读取 ${result.documents.length} 个文件；忽略 ${result.ignored} 个隐藏或不支持的文件；未读取 ${result.rejected.length} 个文件。`,
      );
      setRejected(result.rejected);
      setFileWarnings((previous) => [...previous, ...result.warnings]);
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  function addPaste() {
    if (!pasteContent.trim()) {
      setError('请先粘贴正文。');
      pasteInput.current?.focus();
      return;
    }
    if (characterCount(pasteTitle.trim()) > 300) {
      setError('标题最多 300 字，请缩短标题。正文已保留。');
      return;
    }
    const chars = characterCount(pasteContent);
    if (chars > MAX_DOCUMENT_CHARS) {
      setError('单条正文最多 100 万字，请拆分后导入。');
      return;
    }
    if (
      documents.length >= MAX_FILES ||
      documents.reduce((sum, doc) => sum + characterCount(doc.content), chars) > MAX_BATCH_CHARS
    ) {
      setError('本批最多 500 条、1000 万字，请先完成当前批次。');
      return;
    }
    const title =
      pasteTitle.trim() ||
      pasteContent
        .split(/\r?\n/)
        .find((line) => line.trim())
        ?.trim()
        .slice(0, 80) ||
      '粘贴的文本';
    setDocuments((previous) => [
      ...previous,
      { title, content: pasteContent, source_kind: 'paste', source_path: null, source_modified_at: null },
    ]);
    setPasteTitle('');
    setPasteContent('');
    invalidate();
  }

  async function makePreview() {
    if (!documents.length || busy) return;
    setBusy('正在生成预览…');
    invalidate();
    try {
      const next = await previewInbox(documents);
      setPreview(next);
      setSelected(new Set(next.items.filter((item) => item.status === 'new').map((item) => item.index)));
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  async function confirmImport() {
    if (!preview || !selected.size || busy) return;
    const indices = preview.items
      .filter((item) => item.status === 'new' && selected.has(item.index))
      .map((item) => item.index);
    if (!indices.length) return;
    setBusy('正在保存原文…');
    setError('');
    try {
      const result = await applyInbox(documents, preview.content_hash, indices, importKbMode);
      const unfinished = new Set(
        preview.items
          .filter(
            (item) =>
              item.status === 'invalid' || (item.status === 'new' && !indices.includes(item.index)),
          )
          .map((item) => item.index),
      );
      setDocuments((previous) => previous.filter((_, index) => unfinished.has(index)));
      setPreview(null);
      setSelected(new Set());
      setReadReport('');
      setRejected([]);
      const unfinishedPaths = new Set(
        documents.filter((_, index) => unfinished.has(index)).map((item) => item.source_path),
      );
      setFileWarnings((previous) => previous.filter((item) => unfinishedPaths.has(item.path)));
      setMessage(
        `已收集 ${result.added} 条原文，跳过 ${result.skipped} 条。可在批次记录中撤销。${
          unfinished.size ? `另有 ${unfinished.size} 条未确认资料仍保留。` : ''
        }`,
      );
      await refresh();
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  async function showOriginal(item: InboxItem, trigger?: HTMLElement | null) {
    if (trigger) originalTriggerRef.current = trigger;
    const generation = ++detailGeneration.current;
    setOriginal({
      id: item.id,
      title: item.title,
      content: '',
      source: item.source_path || '粘贴文本',
      modified: item.source_modified_at,
    });
    setDetailBusy(true);
    setDetailError('');
    try {
      const detail = await loadDocument(item.id);
      if (generation === detailGeneration.current) {
        setOriginalViewMode(hasRichMarkdownOrLatex(detail.content) ? 'rendered' : 'raw');
        setOriginal({
          id: item.id,
          title: detail.title,
          content: detail.content,
          source: detail.source_path || '粘贴文本',
          modified: detail.source_modified_at,
        });
      }
    } catch (cause) {
      if (generation === detailGeneration.current) setDetailError(messageOf(cause));
    } finally {
      if (generation === detailGeneration.current) setDetailBusy(false);
    }
  }

  function closeOriginal() {
    detailGeneration.current++;
    setOriginal(null);
    setDetailBusy(false);
    setDetailError('');
  }

  async function changeDocKbMode(docId: string, mode: KbMode) {
    setUpdatingKbId(docId);
    setError('');
    try {
      const updated = await updateKnowledgeMode(docId, mode);
      setKbModes((prev) => ({
        ...prev,
        [docId]: { mode: updated.kb_mode, chunks: updated.chunk_count },
      }));
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setUpdatingKbId(null);
    }
  }

  async function confirmUndo() {
    if (!undoing || busy) return;
    setBusy('正在撤销批次…');
    setUndoError('');
    try {
      await undoBatch(undoing.id);
      setUndoing(null);
      setMessage('已撤销该批次的收件箱原文。');
      setPreview(null);
      setSelected(new Set());
      await refresh();
    } catch (cause) {
      setUndoError(messageOf(cause));
    } finally {
      setBusy('');
    }
  }

  function dropFiles(event: DragEvent) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    const hasDirectory = [...event.dataTransfer.items].some(
      (item) => item.webkitGetAsEntry?.()?.isDirectory,
    );
    if (hasDirectory) {
      setError('文件夹请使用「选择文件夹」导入；拖入的资料尚未读取。');
      return;
    }
    void addFiles([...event.dataTransfer.files]);
  }

  const modeCounts = useMemo(() => {
    let context = 0;
    let sidecar = 0;
    let off = 0;
    for (const item of inventory) {
      const mode = kbModes[item.id]?.mode ?? 'context';
      if (mode === 'context') context++;
      else if (mode === 'sidecar') sidecar++;
      else off++;
    }
    return { context, sidecar, off };
  }, [inventory, kbModes]);

  const normalizedQuery = query.trim().toLocaleLowerCase();
  const visibleInventory = useMemo(() => {
    return inventory.filter((item) => {
      const mode = kbModes[item.id]?.mode ?? 'context';
      if (kbFilter !== 'all' && mode !== kbFilter) return false;
      if (!normalizedQuery) return true;
      if (serverHits !== null) {
        return Object.prototype.hasOwnProperty.call(serverHits, item.id);
      }
      return `${item.title}\n${item.source_path || ''}\n${item.preview}`
        .toLocaleLowerCase()
        .includes(normalizedQuery);
    });
  }, [inventory, kbModes, kbFilter, normalizedQuery, serverHits]);

  const activeStep = preview ? 2 : documents.length > 0 ? 1 : 0;

  return (
    <div className="ps-page ps-page--wide inbox-page">
      <header className="ps-page-header">
        <div className="ps-page-title-group">
          <h1>资料库</h1>
          <p>收集笔记与领域文档，保留原文并按需作为思考图谱的背景知识库。</p>
        </div>
        <div className="ps-page-header-right">
          <span className="ps-badge ps-badge--issue">{KB_MODE_LABELS.context} {modeCounts.context}</span>
          <span className="ps-badge ps-badge--option">{KB_MODE_LABELS.sidecar} {modeCounts.sidecar}</span>
          <span className="ps-badge">{inventory.length} 条原文</span>
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            onClick={(e) => {
              batchesTriggerRef.current = e.currentTarget;
              setBatchesOpen(true);
            }}
          >
            批次记录 · {batches.length}
          </button>
        </div>
      </header>

      <div className="inbox-workspace">
        {/* 左侧主栏：已收集知识库 */}
        <section className="inbox-main-col" aria-labelledby="inbox-library-heading">
          <div className="ps-toolbar" style={{ marginBottom: 12, flexWrap: 'wrap', gap: 8 }}>
            <div className="ps-toolbar-left" style={{ flexWrap: 'wrap' }}>
              <h2 id="inbox-library-heading" className="sr-only">
                已收集原文
              </h2>
              <input
                ref={searchInputRef}
                type="search"
                className="ps-input ps-search-input"
                aria-label="筛选资料"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="全文检索标题、来源或正文内容…"
              />
              <SegmentedPill
                size="sm"
                layoutId="inbox-kb-filter"
                ariaLabel="按知识库模式筛选"
                value={kbFilter}
                onChange={setKbFilter}
                options={[
                  { value: 'all', label: '全部', count: inventory.length },
                  { value: 'context', label: KB_MODE_LABELS.context, count: modeCounts.context },
                  { value: 'sidecar', label: KB_MODE_LABELS.sidecar, count: modeCounts.sidecar },
                  { value: 'off', label: KB_MODE_LABELS.off, count: modeCounts.off },
                ]}
              />
            </div>
            <div className="ps-focus-secondary-actions" style={{ flexWrap: 'wrap' }}>
              {searchingFullText ? (
                <span className="muted" style={{ fontSize: '11.5px' }}>
                  全文检索中…
                </span>
              ) : null}
              {inventory.length > 0 ? (
                <button
                  type="button"
                  className={`ps-btn ps-btn--sm${batchManageMode ? ' ps-btn--soft' : ' ps-btn--ghost'}`}
                  data-testid="inbox-batch-toggle-btn"
                  disabled={loading || Boolean(busy)}
                  onClick={() => {
                    setBatchManageMode((prev) => {
                      if (prev) setSelectedDocIds(new Set());
                      return !prev;
                    });
                  }}
                >
                  {batchManageMode ? '完成批量' : '批量模式'}
                </button>
              ) : null}
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={loading || Boolean(busy)}
                onClick={() => void refresh()}
              >
                {loading ? '读取中…' : '刷新列表'}
              </button>
            </div>
          </div>

          {batchManageMode && visibleInventory.length > 0 ? (
            <div
              className="ps-card-muted ps-toolbar"
              data-testid="inbox-batch-bar"
              style={{ marginBottom: 12, padding: '8px 12px', flexWrap: 'wrap', gap: 8 }}
            >
              <div className="ps-focus-secondary-actions" style={{ flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  data-testid="inbox-batch-select-all"
                  disabled={batchUpdatingKb}
                  onClick={() =>
                    setSelectedDocIds((prev) =>
                      prev.size === visibleInventory.length
                        ? new Set()
                        : new Set(visibleInventory.map((d) => d.id)),
                    )
                  }
                >
                  {selectedDocIds.size === visibleInventory.length ? '取消全选' : `全选当前（${visibleInventory.length}）`}
                </button>
                <span className="muted" style={{ fontSize: '12px' }}>
                  已选 {selectedDocIds.size} 份
                </span>
              </div>
              <div className="ps-focus-secondary-actions" style={{ flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="ps-btn ps-btn--sm"
                  data-testid="inbox-batch-set-context"
                  disabled={selectedDocIds.size === 0 || batchUpdatingKb}
                  onClick={() => void batchChangeSelectedKbMode('context')}
                >
                  设为{KB_MODE_LABELS.context}
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--soft ps-btn--sm"
                  data-testid="inbox-batch-set-sidecar"
                  disabled={selectedDocIds.size === 0 || batchUpdatingKb}
                  onClick={() => void batchChangeSelectedKbMode('sidecar')}
                >
                  设为{KB_MODE_LABELS.sidecar}
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  data-testid="inbox-batch-set-off"
                  disabled={selectedDocIds.size === 0 || batchUpdatingKb}
                  onClick={() => void batchChangeSelectedKbMode('off')}
                >
                  设为{KB_MODE_LABELS.off}
                </button>
              </div>
            </div>
          ) : null}

          {listError ? (
            <div className="ps-banner ps-banner--error" role="alert" style={{ marginBottom: 12 }}>
              <span>{listError}</span>
              <button type="button" className="ps-btn ps-btn--sm" onClick={() => void refresh()}>
                重试读取
              </button>
            </div>
          ) : null}

          {loading && inventory.length === 0 ? (
            <div className="ps-empty">
              <p role="status">正在读取资料库…</p>
            </div>
          ) : !loading && !listError && inventory.length === 0 ? (
            <div className="ps-empty">
              <h3>还没有收集原文</h3>
              <p>从右侧拖入一份笔记或文档开始。导入只保存原文，不会改写日记或自动批准个人数据。</p>
            </div>
          ) : !loading && !listError && visibleInventory.length === 0 ? (
            <div className="ps-empty" data-testid="inbox-empty-filtered">
              <h3>没有匹配的资料</h3>
              <p>尝试清空关键词或切换上方的知识库模式筛选。</p>
              <button
                type="button"
                className="ps-btn ps-btn--sm"
                data-testid="inbox-reset-filters-btn"
                onClick={resetFilters}
              >
                清空筛选
              </button>
            </div>
          ) : (
            <ul className="inbox-doc-grid">
              {visibleInventory.map((item) => {
                const kbInfo = kbModes[item.id] ?? { mode: 'context' as KbMode, chunks: 1 };
                const hitSnippet = serverHits?.[item.id];
                const isDocSelected = selectedDocIds.has(item.id);
                return (
                  <li key={item.id}>
                    <article
                      className="ps-card ps-card--interactive ps-card--rail inbox-doc-card"
                      style={{ '--ps-rail-color': KB_RAIL_COLORS[kbInfo.mode] } as CSSProperties}
                    >
                      <button
                        type="button"
                        className="inbox-doc-trigger"
                        onClick={(e) => void showOriginal(item, e.currentTarget)}
                        aria-label={`打开原文 ${item.title}`}
                      >
                        <div className="inbox-doc-title-row">
                          <span className="inbox-doc-title-main">
                            <span className="ps-card-rail" aria-hidden="true" />
                            <strong>{item.title}</strong>
                          </span>
                          <span className="inbox-doc-chars">
                            {item.chars.toLocaleString()} 字 · {kbInfo.chunks} 段
                          </span>
                        </div>
                        <p className="inbox-doc-excerpt">
                          {hitSnippet && normalizedQuery
                            ? `全文命中：${formatPlainExcerptSummary(hitSnippet)}`
                            : formatPlainExcerptSummary(item.preview) || '空白原文'}
                        </p>
                        <div className="inbox-doc-meta">
                          <span>{item.source_path || '粘贴文本'}</span>
                          <span>·</span>
                          <span>收集于 {formatTime(item.created_at)}</span>
                        </div>
                      </button>
                      <div className="inbox-doc-footer">
                        <span className="inbox-doc-modified" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                          {batchManageMode ? (
                            <label
                              style={{ display: 'inline-flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}
                              onClick={(e) => e.stopPropagation()}
                            >
                              <input
                                type="checkbox"
                                data-testid={`inbox-select-doc-${item.id}`}
                                aria-label={`勾选资料 ${item.title}`}
                                checked={isDocSelected}
                                onChange={(e) => {
                                  const checked = e.target.checked;
                                  setSelectedDocIds((prev) => {
                                    const next = new Set(prev);
                                    if (checked) next.add(item.id);
                                    else next.delete(item.id);
                                    return next;
                                  });
                                }}
                              />
                              <span>选择</span>
                            </label>
                          ) : null}
                          <span>修改：{formatTime(item.source_modified_at)}</span>
                        </span>
                        <div className="ps-focus-secondary-actions">
                          <button
                            type="button"
                            className="ps-btn ps-btn--ghost ps-btn--sm inbox-doc-think-btn"
                            title={`将「${item.title}」挂载至最近活跃的思考画板或今日图谱开启拆解`}
                            onClick={() => navigate(buildAttachDocThinkingRoute(item.id).route)}
                          >
                            ↗ 开启思考
                          </button>
                          <button
                            type="button"
                            className={`ps-badge inbox-kb-cycle-pill ${KB_MODE_CYCLE_META[kbInfo.mode].tone}`}
                            disabled={updatingKbId === item.id}
                            aria-label={`${item.title} 的知识库参与方式：${KB_MODE_LABELS[kbInfo.mode]}（点击切换）`}
                            title={KB_MODE_CYCLE_META[kbInfo.mode].tip}
                            onClick={() => void changeDocKbMode(item.id, KB_MODE_CYCLE_META[kbInfo.mode].next)}
                          >
                            {KB_MODE_LABELS[kbInfo.mode]}
                          </button>
                        </div>
                      </div>
                    </article>
                  </li>
                );
              })}
            </ul>
          )}
        </section>

        {/* 右侧副栏：渐进式收集舱 */}
        <aside className="inbox-compose-col" aria-labelledby="inbox-add-heading">
          <div className="ps-card inbox-compose-card">
            <div className="ps-section-head">
              <h2 id="inbox-add-heading">添加资料</h2>
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                aria-expanded={showSpecs}
                onClick={() => setShowSpecs((prev) => !prev)}
              >
                {showSpecs ? '收起规格' : 'ⓘ 规格'}
              </button>
            </div>

            <ol className="inbox-steps" aria-label="导入步骤">
              <li className={activeStep === 0 ? 'is-active' : 'is-done'}>1. 选择或粘贴</li>
              <li className={activeStep === 1 ? 'is-active' : activeStep > 1 ? 'is-done' : ''}>
                2. 待导入（{documents.length}）
              </li>
              <li className={activeStep === 2 ? 'is-active' : ''}>3. 预览确认</li>
            </ol>

            <AnimatePresence initial={false}>
              {showSpecs ? (
                <motion.div
                  className="inbox-specs-box"
                  initial={reduced ? false : { opacity: 0, height: 0 }}
                  animate={{ opacity: 1, height: 'auto' }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                  transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
                >
                  <p>
                    每个文件保存为一条原文（Excel 含全部工作表，PDF 标注页码）；不保存原文件与排版，不支持 OCR 及旧版 .xls / .doc。
                  </p>
                  <p>
                    每批上限 500 条 / 1000 万字 / 40 MB，单条上限 100 万字；提取格式单文件上限 20 MiB，Markdown / TXT 上限 4 MB（UTF-8 或带 BOM UTF-16）。
                  </p>
                </motion.div>
              ) : null}
            </AnimatePresence>

            <div
              className="inbox-dropzone"
              data-dragging={dragging}
              onDragOver={(event) => {
                if ([...event.dataTransfer.types].includes('Files')) {
                  event.preventDefault();
                  setDragging(true);
                }
              }}
              onDragLeave={(event) => {
                if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
                  setDragging(false);
                }
              }}
              onDrop={dropFiles}
            >
              <div className="inbox-drop-actions">
                <button
                  type="button"
                  className="ps-btn ps-btn--sm"
                  disabled={Boolean(busy)}
                  onClick={() => filesInput.current?.click()}
                >
                  选择文件
                </button>
                {!touch ? (
                  <button
                    type="button"
                    className="ps-btn ps-btn--sm"
                    disabled={Boolean(busy)}
                    onClick={() => folderInput.current?.click()}
                  >
                    选择文件夹
                  </button>
                ) : null}
                <button
                  type="button"
                  className={`ps-btn ps-btn--sm${showPaste ? ' ps-btn--soft' : ''}`}
                  disabled={Boolean(busy)}
                  aria-expanded={showPaste}
                  aria-controls="inbox-paste"
                  onClick={() => setShowPaste((value) => !value)}
                >
                  粘贴文本
                </button>
              </div>
              <p className="inbox-drop-hint">
                {touch ? '点击上方按钮导入文档或粘贴文本。' : '拖入文件到此处，或使用上方按钮导入。'}
              </p>
              <p className="inbox-drop-privacy">
                {isLocalDesktop
                  ? 'CSV、TSV、XLSX、DOCX、PDF 在本机提取文本，无需上传服务器。Markdown 和 TXT 直接读取。'
                  : 'CSV、TSV、XLSX、DOCX、PDF 会上传到已连接的服务器提取文本。Markdown 和 TXT 直接读取。'}
              </p>
              <div className="inbox-format-chips" aria-hidden="true">
                {FORMAT_CHIPS.map((fmt) => (
                  <span key={fmt}>{fmt}</span>
                ))}
              </div>
              <input
                ref={filesInput}
                hidden
                type="file"
                multiple
                accept={SUPPORTED_FILE_ACCEPT}
                aria-label="选择资料文件"
                onChange={(event) => {
                  const files = [...(event.currentTarget.files || [])];
                  if (files.length) {
                    void addFiles(files);
                    event.currentTarget.value = '';
                  }
                }}
              />
              <input
                ref={folderInput}
                hidden
                type="file"
                multiple
                aria-label="选择资料文件夹"
                onChange={(event) => {
                  const files = [...(event.currentTarget.files || [])];
                  if (files.length) {
                    void addFiles(files);
                    event.currentTarget.value = '';
                  }
                }}
              />
            </div>

            <AnimatePresence initial={false}>
              {showPaste ? (
                <motion.div
                  id="inbox-paste"
                  className="inbox-paste-box"
                  initial={reduced ? false : { opacity: 0, height: 0 }}
                  animate={{ opacity: 1, height: 'auto' }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                  transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
                >
                  <label className="ps-payload-field">
                    <span>标题（可选，最多 300 字）</span>
                    <input
                      className="ps-input"
                      value={pasteTitle}
                      disabled={Boolean(busy)}
                      onChange={(event) => {
                        setPasteTitle(event.target.value);
                        invalidate();
                      }}
                      placeholder="留空时使用正文第一行"
                    />
                  </label>
                  <label className="ps-payload-field">
                    <span>粘贴正文</span>
                    <textarea
                      ref={pasteInput}
                      className="ps-textarea"
                      rows={5}
                      value={pasteContent}
                      disabled={Boolean(busy)}
                      onChange={(event) => {
                        setPasteContent(event.target.value);
                        invalidate();
                      }}
                      placeholder="原文会作为独立资料保存。"
                    />
                  </label>
                  <div className="ps-payload-actions">
                    <button
                      type="button"
                      className="ps-btn ps-btn--soft ps-btn--sm"
                      disabled={Boolean(busy) || !pasteContent.trim()}
                      onClick={addPaste}
                    >
                      加入待导入
                    </button>
                  </div>
                </motion.div>
              ) : null}
            </AnimatePresence>

            {readReport ? (
              <p className="ps-banner" role="status">
                {readReport}
              </p>
            ) : null}
            {rejected.length > 0 ? (
              <details className="inbox-rejected">
                <summary>查看未读取原因（{rejected.length}）</summary>
                <ul>
                  {rejected.map((item, index) => (
                    <li key={`${item.path}-${index}`}>
                      <strong>{item.path}</strong>：{item.reason}
                    </li>
                  ))}
                </ul>
              </details>
            ) : null}
            {fileWarnings.length > 0 ? (
              <section className="ps-banner ps-banner--warn inbox-warnings" aria-label="文本提取提醒">
                <div>
                  <strong>文本提取提醒</strong>
                  <ul>
                    {fileWarnings.map((item, index) => (
                      <li key={`${item.path}-${index}`}>
                        <strong>{item.path}</strong>
                        <ul>
                          {item.warnings.map((warning, warningIndex) => (
                            <li key={warningIndex}>{warning}</li>
                          ))}
                        </ul>
                      </li>
                    ))}
                  </ul>
                </div>
              </section>
            ) : null}

            {error ? (
              <p className="ps-banner ps-banner--error" role="alert">
                {error}
              </p>
            ) : null}
            {busy || message ? (
              <p className="ps-banner ps-banner--success" role="status">
                {busy || message}
              </p>
            ) : null}

            <AnimatePresence mode="wait">
              {preview ? (
                <motion.section
                  key="stage-preview"
                  className="inbox-stage-block"
                  aria-label="资料导入预览"
                  initial={reduced ? false : { opacity: 0, x: 8 }}
                  animate={{ opacity: 1, x: 0 }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, x: -8 }}
                  transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
                >
                  <div className="ps-section-head">
                    <h3>确认要收集的原文</h3>
                    <button
                      type="button"
                      className="ps-btn ps-btn--ghost ps-btn--sm"
                      disabled={Boolean(busy)}
                      onClick={() =>
                        setSelected(
                          new Set(
                            preview.items
                              .filter((item) => item.status === 'new')
                              .map((item) => item.index),
                          ),
                        )
                      }
                    >
                      选择全部新增
                    </button>
                  </div>
                  <p className="inbox-counts">
                    共 {preview.total} 条 · 新增 {preview.counts.new} · 重复 {preview.counts.duplicate} · 无效{' '}
                    {preview.counts.invalid}
                  </p>
                  <ul className="inbox-staged-list">
                    {preview.items.map((item) => (
                      <li key={item.index} className="inbox-preview-row">
                        <label className="inbox-check">
                          <input
                            type="checkbox"
                            aria-label={`选择资料 ${item.title}`}
                            checked={item.status === 'new' && selected.has(item.index)}
                            disabled={item.status !== 'new' || Boolean(busy)}
                            onChange={(event) =>
                              setSelected((previous) => {
                                const next = new Set(previous);
                                if (event.target.checked) next.add(item.index);
                                else next.delete(item.index);
                                return next;
                              })
                            }
                          />
                          <span>
                            <strong>{item.title}</strong>
                            <small>
                              {item.source_path || '粘贴文本'} · {item.chars.toLocaleString()} 字
                            </small>
                          </span>
                        </label>
                        <div className="inbox-row-actions">
                          <span
                            className={`ps-badge${
                              item.status === 'new'
                                ? ' ps-badge--issue'
                                : item.status === 'invalid'
                                  ? ' ps-badge--danger'
                                  : ''
                            }`}
                          >
                            {STATUS_LABELS[item.status]}
                          </span>
                          <button
                            type="button"
                            className="ps-btn ps-btn--ghost ps-btn--sm"
                            aria-label={`查看原文 ${item.title}`}
                            onClick={(e) => {
                              const doc = documents[item.index];
                              if (doc) {
                                originalTriggerRef.current = e.currentTarget;
                                setDetailError('');
                                setOriginalViewMode('raw');
                                setOriginal({
                                  title: doc.title,
                                  content: doc.content,
                                  source: doc.source_path || '粘贴文本',
                                  modified: doc.source_modified_at,
                                });
                              }
                            }}
                          >
                            原文
                          </button>
                        </div>
                        {item.error ? <p className="inbox-row-error">{item.error}</p> : null}
                      </li>
                    ))}
                  </ul>
                  {preview.counts.new === 0 ? (
                    <p className="inbox-drop-hint">没有可新增的原文，重复资料不会再次保存。</p>
                  ) : (
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        flexWrap: 'wrap',
                        gap: 6,
                        marginBottom: 8,
                      }}
                      data-testid="inbox-import-kb-mode"
                    >
                      <span className="muted" style={{ fontSize: '12px' }}>
                        导入后参与模式：
                      </span>
                      <SegmentedPill
                        size="sm"
                        layoutId="inbox-import-kb-pill"
                        ariaLabel="导入后知识库参与方式"
                        value={importKbMode}
                        disabled={Boolean(busy)}
                        options={KB_MODE_OPTIONS}
                        onChange={setImportKbMode}
                      />
                    </div>
                  )}
                  <div className="inbox-compose-footer">
                    <button
                      type="button"
                      className="ps-btn ps-btn--primary"
                      disabled={Boolean(busy) || !selected.size}
                      onClick={() => void confirmImport()}
                    >
                      确认收集（{selected.size} 条）
                    </button>
                    <button
                      type="button"
                      className="ps-btn ps-btn--ghost ps-btn--sm"
                      disabled={Boolean(busy)}
                      onClick={() => setClearing(true)}
                    >
                      清空待导入
                    </button>
                  </div>
                </motion.section>
              ) : documents.length > 0 ? (
                <motion.section
                  key="stage-staged"
                  className="inbox-stage-block"
                  aria-label="待导入资料"
                  initial={reduced ? false : { opacity: 0, x: 8 }}
                  animate={{ opacity: 1, x: 0 }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, x: -8 }}
                  transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
                >
                  <div className="ps-section-head">
                    <h3>待导入 · {documents.length} 条</h3>
                    <span className="ps-progress-label">尚未保存</span>
                  </div>
                  <ul className="inbox-staged-list">
                    {documents.map((item, index) => (
                      <li key={index} className="inbox-staged-row">
                        <span>
                          <strong>{item.title}</strong>
                          <small>
                            {item.source_path || '粘贴文本'} · {characterCount(item.content).toLocaleString()} 字
                          </small>
                        </span>
                        <button
                          type="button"
                          className="ps-btn ps-btn--ghost ps-btn--sm"
                          aria-label={`移除待导入资料 ${item.title}`}
                          disabled={Boolean(busy)}
                          onClick={() => {
                            const remaining = documents.filter((_, position) => position !== index);
                            setDocuments(remaining);
                            if (!remaining.some((doc) => doc.source_path === item.source_path)) {
                              setFileWarnings((previous) =>
                                previous.filter((warning) => warning.path !== item.source_path),
                              );
                            }
                            invalidate();
                          }}
                        >
                          移除
                        </button>
                      </li>
                    ))}
                  </ul>
                  <div className="inbox-compose-footer">
                    <button
                      type="button"
                      className="ps-btn ps-btn--primary"
                      disabled={Boolean(busy) || !documents.length}
                      onClick={() => void makePreview()}
                    >
                      预览资料
                    </button>
                    <button
                      type="button"
                      className="ps-btn ps-btn--ghost ps-btn--sm"
                      disabled={Boolean(busy)}
                      onClick={() => setClearing(true)}
                    >
                      清空待导入
                    </button>
                  </div>
                </motion.section>
              ) : pasteContent || pasteTitle ? (
                <div className="inbox-compose-footer">
                  <button
                    type="button"
                    className="ps-btn ps-btn--ghost ps-btn--sm"
                    disabled={Boolean(busy)}
                    onClick={() => setClearing(true)}
                  >
                    清空待导入
                  </button>
                </div>
              ) : null}
            </AnimatePresence>
          </div>
        </aside>
      </div>

      {/* 同构右侧原文阅读抽屉 */}
      <SideDrawer
        open={original !== null}
        title={original ? `原文 · ${original.title}` : ''}
        subtitle={
          original ? `${original.source} · 修改时间：${formatTime(original.modified)}` : undefined
        }
        width={560}
        returnFocusRef={originalTriggerRef}
        onClose={closeOriginal}
      >
        {original ? (
          <div className="ps-toolbar inbox-original-toolbar" style={{ marginBottom: 12, flexWrap: 'wrap', gap: 8 }}>
            <SegmentedPill
              size="sm"
              layoutId="inbox-original-view-mode"
              ariaLabel="原文阅读视图模式"
              value={originalViewMode}
              options={[
                { value: 'rendered', label: '渲染阅读' },
                { value: 'raw', label: '原文' },
              ]}
              onChange={setOriginalViewMode}
            />
            {original.id ? (
              <div className="ps-focus-secondary-actions" style={{ flexWrap: 'wrap', gap: 8 }}>
                <SegmentedPill
                  size="sm"
                  layoutId="inbox-drawer-kb-mode"
                  ariaLabel="当前资料的知识库参与方式"
                  value={kbModes[original.id]?.mode ?? 'context'}
                  disabled={updatingKbId === original.id}
                  options={KB_MODE_OPTIONS}
                  onChange={(nextMode) => void changeDocKbMode(original.id!, nextMode)}
                />
                <button
                  type="button"
                  className="ps-btn ps-btn--soft ps-btn--sm"
                  onClick={() => {
                    const targetId = original.id!;
                    closeOriginal();
                    navigate(buildAttachDocThinkingRoute(targetId).route);
                  }}
                >
                  ↗ 以此资料开启思考
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
        {detailBusy ? (
          <p className="muted" role="status">
            正在读取原文…
          </p>
        ) : detailError ? (
          <p className="ps-banner ps-banner--error" role="alert">
            {detailError}
          </p>
        ) : originalViewMode === 'rendered' ? (
          <StructuredDocumentView content={original?.content ?? ''} />
        ) : (
          <pre className="inbox-original">{original?.content ?? ''}</pre>
        )}
      </SideDrawer>

      {/* 右侧批次历史抽屉 */}
      <SideDrawer
        open={batchesOpen}
        title={`批次记录 · ${batches.length}`}
        subtitle="每次确认收集都会记录在此，支持按批次安全撤销收件箱原文。"
        width={420}
        returnFocusRef={batchesTriggerRef}
        onClose={() => setBatchesOpen(false)}
      >
        {batches.length === 0 ? (
          <div className="ps-empty">
            <p>确认收集后会在这里留下批次记录。</p>
          </div>
        ) : (
          <ul className="inbox-batch-list">
            {batches.map((batch) => (
              <li key={batch.id} className="ps-card-muted inbox-batch-row">
                <div>
                  <strong>{formatTime(batch.created_at)}</strong>
                  <small>
                    {batch.document_count} 条 · {batch.id}
                  </small>
                </div>
                {batch.undone_at ? (
                  <span className="ps-badge">已撤销</span>
                ) : (
                  <button
                    type="button"
                    className="ps-btn ps-btn--danger ps-btn--sm"
                    disabled={Boolean(busy)}
                    aria-label={`撤销批次 ${batch.id}`}
                    onClick={() => {
                      setUndoError('');
                      setUndoing(batch);
                    }}
                  >
                    撤销此批次
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </SideDrawer>

      <ConfirmDialog open={clearing} title="清空待导入内容？" onClose={() => setClearing(false)}>
        <p>这会移除本页尚未确认的资料和粘贴文本，已收集原文不受影响。</p>
        <div className="ps-modal-actions">
          <button type="button" className="ps-btn ps-btn--sm" autoFocus onClick={() => setClearing(false)}>
            保留内容
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            onClick={() => {
              clearDraft();
              setClearing(false);
            }}
          >
            确认清空待导入
          </button>
        </div>
      </ConfirmDialog>

      <ConfirmDialog
        open={undoing !== null}
        title="撤销这批原文？"
        onClose={() => {
          if (!busy) setUndoing(null);
        }}
      >
        <p>
          将移除该批次的 {undoing?.document_count ?? 0}{' '}
          条收件箱原文。只撤销收件箱原文，不会删除原始文件、日记或已收集的数据。
        </p>
        {undoing ? (
          <p className="muted" style={{ fontSize: '11.5px' }}>
            {formatTime(undoing.created_at)} · {undoing.id}
          </p>
        ) : null}
        {undoError ? (
          <p className="ps-banner ps-banner--error" role="alert">
            {undoError}
          </p>
        ) : null}
        <div className="ps-modal-actions">
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            autoFocus
            disabled={Boolean(busy)}
            onClick={() => setUndoing(null)}
          >
            保留此批次
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            disabled={Boolean(busy)}
            onClick={() => void confirmUndo()}
          >
            {busy || '确认撤销收件箱原文'}
          </button>
        </div>
      </ConfirmDialog>
    </div>
  );
}
