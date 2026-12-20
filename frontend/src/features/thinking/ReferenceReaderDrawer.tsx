import { useEffect, useRef, useState } from 'react';
import { fetchReferenceDetail } from './api';
import {
  codePointToUtf16Offset,
  utf16OffsetToCodePoint,
  type ReferenceDetailRecord,
} from './types';

export interface ReferenceHighlightSpan {
  start: number;
  end: number;
  quote: string;
}

export interface ReferenceReaderDrawerProps {
  docId: string | null;
  highlight: ReferenceHighlightSpan | null;
  parentNodeId: string | null;
  onClose: () => void;
  onSpawnFromSelection: (params: {
    docId: string;
    title: string;
    quote: string;
    start: number;
    end: number;
    parentNodeId: string | null;
  }) => Promise<void>;
}

export function ReferenceReaderDrawer({
  docId,
  highlight,
  parentNodeId,
  onClose,
  onSpawnFromSelection,
}: ReferenceReaderDrawerProps) {
  const [detail, setDetail] = useState<ReferenceDetailRecord | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectionQuote, setSelectionQuote] = useState<{
    quote: string;
    start: number;
    end: number;
  } | null>(null);
  const [spawning, setSpawning] = useState(false);
  const [activeOutlineIdx, setActiveOutlineIdx] = useState<number | null>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const markRef = useRef<HTMLElement>(null);

  useEffect(() => {
    if (!docId) {
      setDetail(null);
      setSelectionQuote(null);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setSelectionQuote(null);
    void fetchReferenceDetail(docId, controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setDetail(res);
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : '读取参考文献失败');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [docId]);

  useEffect(() => {
    if (!docId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if (document.querySelector('dialog[open], [role="dialog"]')) return;
      if (event.key === 'Escape' && !event.metaKey && !event.ctrlKey && !event.altKey) {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [docId, onClose]);

  useEffect(() => {
    setActiveOutlineIdx(null);
    if (markRef.current) {
      markRef.current.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, [detail, highlight]);

  if (!docId) return null;

  const scrollToCharOffset = (charOffset: number, outlineIdx: number) => {
    setActiveOutlineIdx(outlineIdx);
    const container = contentRef.current;
    if (!container) return;
    const preEl = container.querySelector('.tg-ref-reader-pre');
    if (!preEl) return;

    const walker = document.createTreeWalker(preEl, NodeFilter.SHOW_TEXT);
    let remaining = codePointToUtf16Offset(detail?.content ?? '', Math.max(0, charOffset));
    let current = walker.nextNode();
    while (current) {
      const len = current.textContent?.length ?? 0;
      if (remaining <= len) {
        const range = document.createRange();
        const startOff = Math.min(remaining, len);
        const code = current.textContent?.codePointAt(startOff);
        const step = code !== undefined && code > 0xffff ? 2 : 1;
        range.setStart(current, startOff);
        range.setEnd(current, Math.min(startOff + step, len));
        const targetRect = range.getBoundingClientRect();
        const containerRect = container.getBoundingClientRect();
        if (targetRect.height > 0 || targetRect.top !== 0) {
          const nextTop = container.scrollTop + (targetRect.top - containerRect.top) - 18;
          container.scrollTo({ top: Math.max(0, nextTop), behavior: 'smooth' });
        }
        return;
      }
      remaining -= len;
      current = walker.nextNode();
    }
  };

  const handleTextMouseUp = () => {
    if (!detail) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) {
      setSelectionQuote(null);
      return;
    }
    const selectedText = sel.toString().trim();
    const selectedPoints = Array.from(selectedText);
    if (selectedPoints.length < 6) {
      setSelectionQuote(null);
      return;
    }
    if (
      contentRef.current &&
      sel.anchorNode &&
      !contentRef.current.contains(sel.anchorNode)
    ) {
      return;
    }
    const clippedPoints = selectedPoints.slice(0, 400);
    const clippedQuote = clippedPoints.join('');
    const exactUtf16Idx = detail.content.indexOf(clippedQuote);
    if (exactUtf16Idx < 0) {
      setSelectionQuote(null);
      return;
    }
    const cpStart = utf16OffsetToCodePoint(detail.content, exactUtf16Idx);
    setSelectionQuote({
      quote: clippedQuote,
      start: cpStart,
      end: cpStart + clippedPoints.length,
    });
  };

  const handleSpawnClick = async () => {
    if (!detail || !selectionQuote || spawning) return;
    setSpawning(true);
    try {
      await onSpawnFromSelection({
        docId: detail.doc_id,
        title: detail.title,
        quote: selectionQuote.quote,
        start: selectionQuote.start,
        end: selectionQuote.end,
        parentNodeId,
      });
      setSelectionQuote(null);
      window.getSelection()?.removeAllRanges();
    } finally {
      setSpawning(false);
    }
  };

  const renderDocumentBody = () => {
    if (!detail) return null;
    const text = detail.content;
    if (highlight && highlight.start >= 0 && highlight.end > highlight.start) {
      const utf16Start = codePointToUtf16Offset(text, highlight.start);
      const utf16End = codePointToUtf16Offset(text, highlight.end);
      if (utf16End > utf16Start && utf16End <= text.length) {
        return (
          <>
            {text.slice(0, utf16Start)}
            <mark ref={markRef} className="tg-ref-reader-mark">
              {text.slice(utf16Start, utf16End)}
            </mark>
            {text.slice(utf16End)}
          </>
        );
      }
    }
    return text;
  };

  return (
    <aside
      className="tg-ref-reader-drawer"
      aria-label="参考文献原文阅读器"
    >
      <div className="tg-ref-reader-header">
        <div className="tg-ref-reader-title-wrap">
          <div className="tg-ref-reader-badge-row">
            <span className="tg-ref-reader-badge">📚 参考文献原文</span>
            {highlight && highlight.end > highlight.start ? (
              <button
                type="button"
                className="tg-ref-slice-pill"
                title="平滑滚动回到当前高亮引用切片"
                onClick={() => {
                  markRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }}
              >
                定位引用段落（第 {highlight.start + 1}–{highlight.end} 字）
              </button>
            ) : null}
          </div>
          <h3>{detail?.title ?? '正在加载…'}</h3>
          {detail ? (
            <p className="tg-ref-reader-meta">
              {detail.chars.toLocaleString()} 字 · {detail.chunks.length} 个检索块 · 划选任意段落可新建子源节点深挖
            </p>
          ) : null}
        </div>
        <button
          type="button"
          className="tg-icon-btn"
          aria-label="关闭文献阅读器"
          onClick={onClose}
        >
          ×
        </button>
      </div>

      {selectionQuote ? (
        <div className="tg-ref-selection-bar" role="status">
          <span className="tg-ref-selection-preview">
            已划选：“{selectionQuote.quote.slice(0, 34)}
            {selectionQuote.quote.length > 34 ? '…' : ''}”
          </span>
          <button
            type="button"
            className="tg-focus-btn-primary"
            disabled={spawning}
            onClick={() => void handleSpawnClick()}
          >
            {spawning ? '正在生成源节点…' : '🌱 作为子源节点深挖'}
          </button>
        </div>
      ) : null}

      {detail && detail.outline.length > 0 ? (
        <div className="tg-ref-outline-strip" aria-label="文献目录">
          {detail.outline.slice(0, 8).map((item, idx) => (
            <button
              key={`${item.char_start}-${idx}`}
              type="button"
              className={`tg-ref-outline-chip${activeOutlineIdx === idx ? ' is-active' : ''}`}
              title={`跳转到「${item.heading}」`}
              onClick={() => scrollToCharOffset(item.char_start, idx)}
            >
              {item.heading}
            </button>
          ))}
        </div>
      ) : null}

      <div
        ref={contentRef}
        className="tg-ref-reader-body"
        onMouseUp={handleTextMouseUp}
      >
        {loading ? (
          <p className="tg-ref-hint">正在读取文献原文与偏移索引…</p>
        ) : error ? (
          <p className="tg-error-strip" role="alert">
            {error}
          </p>
        ) : (
          <pre className="tg-ref-reader-pre">{renderDocumentBody()}</pre>
        )}
      </div>
    </aside>
  );
}
