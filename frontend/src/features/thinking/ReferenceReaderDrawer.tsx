import { useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { captureActiveTriggerElement, restoreFocusTarget } from '../../ui/focusTrap';
import { isImeKeyEvent } from '../../ui/ime';
import { SegmentedPill } from '../../ui/motion';
import { StructuredDocumentView } from '../../ui/StructuredDocumentView';
import { buildSafeChunkSlice, type CodePointSpan } from '../../ui/structuredDocument';
import { fetchReferenceDetail } from './api';
import {
  buildDesktopExcerptPayload,
  extractLatexFromSelection,
  findActiveOutlineHeading,
  resolveExactSelectionCodePointSpan,
  type DesktopStudySpawnKind,
} from './desktopStudyExcerpt';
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

export interface ReferenceReaderDocOption {
  docId: string;
  title: string;
}

export interface ReferenceReaderDrawerProps {
  docId: string | null;
  highlight: ReferenceHighlightSpan | null;
  parentNodeId: string | null;
  availableReferences?: ReadonlyArray<ReferenceReaderDocOption>;
  active?: boolean;
  escapeActive?: boolean;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onSelectDoc?: (docId: string) => void;
  onClose: () => void;
  onSpawnFromSelection: (params: {
    docId: string;
    title: string;
    quote: string;
    start: number;
    end: number;
    parentNodeId: string | null;
    targetKind?: DesktopStudySpawnKind;
    spawnLabel?: string;
    spawnTag?: string;
    spawnLatex?: string;
  }) => Promise<void>;
}

const DISTILL_BUTTONS: ReadonlyArray<{
  kind: DesktopStudySpawnKind;
  label: string;
  title: string;
}> = [
  { kind: 'fact', label: '+ 事实要点', title: '提炼为带精确原文切片的事实卡片（严守外部文献隔离）' },
  { kind: 'formula', label: '+ ∑ 核心公式', title: '自动抽取段落内 LaTeX 数学公式并生成公式卡片' },
  { kind: 'conclusion', label: '+ 精读结论', title: '提炼为已验证的文献结论卡片' },
  { kind: 'con', label: '+ 边界风险', title: '提炼为前提约束或潜在踩坑卡片' },
  { kind: 'source', label: '+ 子源节点', title: '生成传统文献源节点以便继续向深层定向发散' },
];

export function ReferenceReaderDrawer({
  docId,
  highlight,
  parentNodeId,
  availableReferences,
  active = true,
  escapeActive,
  returnFocusRef,
  onSelectDoc,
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
  const [selectedChunk, setSelectedChunk] = useState<{
    quote: string;
    start: number;
    end: number;
    chunkId?: string;
  } | null>(null);
  const [viewMode, setViewMode] = useState<'rendered' | 'raw'>('rendered');
  const [spawningKind, setSpawningKind] = useState<DesktopStudySpawnKind | null>(null);
  const [spawnNotice, setSpawnNotice] = useState<string | null>(null);
  const [activeOutlineIdx, setActiveOutlineIdx] = useState<number | null>(null);
  const [drawerQuery, setDrawerQuery] = useState('');
  const [drawerMatchIdx, setDrawerMatchIdx] = useState(0);
  const [showFullLongDoc, setShowFullLongDoc] = useState(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const drawerRef = useRef<HTMLElement>(null);
  const closeBtnRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const activeRef = useRef(active);
  activeRef.current = active;
  const preRef = useRef<HTMLPreElement>(null);
  const markRef = useRef<HTMLElement>(null);
  const currentWinStartRef = useRef(0);

  useEffect(() => {
    if (!docId) {
      setDetail(null);
      setSelectionQuote(null);
      setSelectedChunk(null);
      setSpawnNotice(null);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setSelectionQuote(null);
    setSelectedChunk(null);
    setSpawnNotice(null);
    setDrawerQuery('');
    setDrawerMatchIdx(0);
    setShowFullLongDoc(false);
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

  const isOpen = Boolean(docId);
  useEscapeLayer(escapeActive ?? (isOpen && active), onClose);

  useEffect(() => {
    if (!isOpen) return;
    previousFocusRef.current = returnFocusRef?.current ?? captureActiveTriggerElement();
    const raf = requestAnimationFrame(() => {
      if (!activeRef.current) return;
      const drawer = drawerRef.current;
      if (drawer && !drawer.contains(document.activeElement)) {
        (closeBtnRef.current ?? drawer).focus({ preventScroll: true });
      }
    });
    return () => {
      cancelAnimationFrame(raf);
      restoreFocusTarget(returnFocusRef?.current, previousFocusRef.current);
    };
  }, [isOpen, returnFocusRef]);

  const effectiveHighlight = useMemo<ReferenceHighlightSpan | null>(() => {
    if (!highlight) return null;
    if (highlight.start >= 0 && highlight.end > highlight.start) {
      return highlight;
    }
    if (detail && highlight.quote.trim().length >= 4) {
      const cleaned = highlight.quote
        .replace(/^…|…$/g, '')
        .replace(/\s*\n\s*/g, ' ')
        .trim();
      const direct = resolveExactSelectionCodePointSpan(detail.content, cleaned, 0, 400);
      if (direct) return direct;
      // 若摘录经过空白折叠，截取前 28 字核心短语定位段落
      const shortProbe = Array.from(cleaned).slice(0, 28).join('').trim();
      if (shortProbe.length >= 4) {
        return resolveExactSelectionCodePointSpan(detail.content, shortProbe, 0, 240);
      }
    }
    return null;
  }, [highlight, detail]);

  useEffect(() => {
    setActiveOutlineIdx(null);
    if (markRef.current) {
      markRef.current.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, [detail, effectiveHighlight]);

  const scrollToCharOffset = (charOffset: number, outlineIdx: number) => {
    setActiveOutlineIdx(outlineIdx);
    const container = contentRef.current;
    if (!container) return;

    if (viewMode === 'rendered') {
      const blocks = Array.from(container.querySelectorAll<HTMLElement>('[data-cp-start]'));
      const matched =
        blocks.find((el) => {
          const cpEnd = Number.parseInt(el.dataset.cpEnd ?? '0', 10);
          return Number.isFinite(cpEnd) && cpEnd > charOffset;
        }) ?? blocks[blocks.length - 1];
      if (matched) {
        const targetRect = matched.getBoundingClientRect();
        const containerRect = container.getBoundingClientRect();
        const nextTop = container.scrollTop + (targetRect.top - containerRect.top) - 34;
        container.scrollTo({ top: Math.max(0, nextTop), behavior: 'smooth' });
      }
      return;
    }

    const preEl = preRef.current;
    if (!preEl) return;

    const walker = document.createTreeWalker(preEl, NodeFilter.SHOW_TEXT);
    let remaining = Math.max(
      0,
      codePointToUtf16Offset(detail?.content ?? '', Math.max(0, charOffset)) -
        currentWinStartRef.current,
    );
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

  const computeDomRangeUtf16Offset = (range: Range): number => {
    if (viewMode === 'rendered' && detail) {
      const anchorEl =
        range.startContainer instanceof HTMLElement
          ? range.startContainer
          : range.startContainer.parentElement;
      const blockEl = anchorEl?.closest<HTMLElement>('[data-cp-start]');
      const cpStart = blockEl ? Number.parseInt(blockEl.dataset.cpStart ?? '', 10) : Number.NaN;
      if (Number.isFinite(cpStart) && cpStart >= 0) {
        return codePointToUtf16Offset(detail.content, cpStart);
      }
      return currentWinStartRef.current;
    }
    const preEl = preRef.current;
    if (!preEl || !preEl.contains(range.startContainer)) {
      return currentWinStartRef.current;
    }
    const prefixRange = document.createRange();
    prefixRange.selectNodeContents(preEl);
    prefixRange.setEnd(range.startContainer, range.startOffset);
    return currentWinStartRef.current + prefixRange.toString().length;
  };

  const handleTextMouseUp = () => {
    if (!detail) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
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
    const approxUtf16 = computeDomRangeUtf16Offset(sel.getRangeAt(0));
    const exactSpan = resolveExactSelectionCodePointSpan(
      detail.content,
      sel.toString(),
      approxUtf16,
      400,
    );
    setSelectionQuote(exactSpan);
    if (exactSpan) {
      setSelectedChunk(null);
      setSpawnNotice(null);
    }
  };

  const handleSelectBlockForDistill = (params: {
    start: number;
    end: number;
    chunkId?: string;
    kindHint?: 'formula';
  }) => {
    if (!detail) return;
    const slice = buildSafeChunkSlice(detail.content, params.start, params.end, 400);
    if (!slice) return;
    setSelectionQuote(null);
    window.getSelection()?.removeAllRanges();
    setSelectedChunk({
      quote: slice.quote,
      start: slice.start,
      end: slice.end,
      chunkId: params.chunkId,
    });
    setSpawnNotice(null);
  };

  // 支持对用户新划选段落、点击的引用块/公式块或当前定位高亮段落一键提炼五类结构化卡片
  const activeDistillSpan = useMemo<{
    quote: string;
    start: number;
    end: number;
    fromHighlight: boolean;
  } | null>(() => {
    if (selectionQuote) {
      return { ...selectionQuote, fromHighlight: false };
    }
    if (selectedChunk) {
      return {
        quote: selectedChunk.quote,
        start: selectedChunk.start,
        end: selectedChunk.end,
        fromHighlight: false,
      };
    }
    if (detail && effectiveHighlight && effectiveHighlight.end > effectiveHighlight.start && effectiveHighlight.start >= 0) {
      const cps = Array.from(detail.content);
      if (effectiveHighlight.end <= cps.length) {
        const sliced = cps.slice(effectiveHighlight.start, Math.min(effectiveHighlight.end, effectiveHighlight.start + 400)).join('');
        if (sliced.trim().length >= 4) {
          return {
            quote: sliced,
            start: effectiveHighlight.start,
            end: effectiveHighlight.start + Array.from(sliced).length,
            fromHighlight: true,
          };
        }
      }
    }
    return null;
  }, [selectionQuote, selectedChunk, detail, effectiveHighlight]);

  const detectedLatex = useMemo(
    () => (activeDistillSpan ? extractLatexFromSelection(activeDistillSpan.quote) : ''),
    [activeDistillSpan],
  );

  const handleSpawnClick = async (targetKind: DesktopStudySpawnKind) => {
    if (!detail || !activeDistillSpan || spawningKind !== null) return;
    setSpawningKind(targetKind);
    setSpawnNotice(null);
    try {
      const heading = findActiveOutlineHeading(detail.outline, activeDistillSpan.start);
      const spec = buildDesktopExcerptPayload({
        quote: activeDistillSpan.quote,
        docTitle: detail.title,
        heading,
        targetKind,
      });
      await onSpawnFromSelection({
        docId: detail.doc_id,
        title: detail.title,
        quote: activeDistillSpan.quote,
        start: activeDistillSpan.start,
        end: activeDistillSpan.end,
        parentNodeId,
        targetKind: spec.spawnCardKind,
        spawnLabel: spec.spawnLabel,
        spawnTag: spec.spawnTag,
        spawnLatex: spec.spawnLatex,
      });
      setSelectionQuote(null);
      setSelectedChunk(null);
      window.getSelection()?.removeAllRanges();
      setSpawnNotice(`✓ 已提炼「${spec.spawnLabel.slice(0, 24)}」入图（第 ${activeDistillSpan.start + 1}–${activeDistillSpan.end} 字）`);
    } finally {
      setSpawningKind(null);
    }
  };

  const drawerMatches = useMemo<number[]>(() => {
    const q = drawerQuery.trim().toLocaleLowerCase();
    if (!detail || !q) return [];
    const lower = detail.content.toLocaleLowerCase();
    const offsets: number[] = [];
    let pos = 0;
    while (pos < lower.length && offsets.length < 200) {
      const hit = lower.indexOf(q, pos);
      if (hit < 0) break;
      offsets.push(hit);
      pos = hit + Math.max(1, q.length);
    }
    return offsets;
  }, [detail, drawerQuery]);

  const activeDrawerUtf16Match =
    drawerMatches.length > 0
      ? drawerMatches[Math.min(drawerMatchIdx, drawerMatches.length - 1)] ?? null
      : null;

  useEffect(() => {
    if (activeDrawerUtf16Match === null || !detail) return;
    if (!showFullLongDoc && detail.content.length > 100_000) {
      setShowFullLongDoc(true);
    }
    const raf = requestAnimationFrame(() => {
      markRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });
    return () => cancelAnimationFrame(raf);
  }, [activeDrawerUtf16Match, detail, showFullLongDoc]);

  const activeMarkSpan = useMemo<CodePointSpan | null>(() => {
    if (!detail) return null;
    if (activeDrawerUtf16Match !== null && drawerQuery.trim()) {
      const q = drawerQuery.trim();
      return {
        start: utf16OffsetToCodePoint(detail.content, activeDrawerUtf16Match),
        end: utf16OffsetToCodePoint(detail.content, activeDrawerUtf16Match + q.length),
      };
    }
    if (
      effectiveHighlight &&
      effectiveHighlight.end > effectiveHighlight.start &&
      effectiveHighlight.start >= 0
    ) {
      return { start: effectiveHighlight.start, end: effectiveHighlight.end };
    }
    return null;
  }, [detail, activeDrawerUtf16Match, drawerQuery, effectiveHighlight]);

  if (!docId) return null;

  const getDocumentWindow = () => {
    if (!detail) return { text: '', winStart: 0, baseCpOffset: 0 };
    const fullText = detail.content;
    const isUltraLong = !showFullLongDoc && fullText.length > 100_000 && activeDrawerUtf16Match === null;
    const winStart = isUltraLong && effectiveHighlight
      ? Math.max(0, codePointToUtf16Offset(fullText, Math.max(0, effectiveHighlight.start - 25_000)))
      : 0;
    currentWinStartRef.current = winStart;
    const winEnd = isUltraLong ? Math.min(fullText.length, winStart + 70_000) : fullText.length;
    return {
      text: isUltraLong ? fullText.slice(winStart, winEnd) : fullText,
      winStart,
      baseCpOffset: winStart > 0 ? utf16OffsetToCodePoint(fullText, winStart) : 0,
    };
  };

  const docWindow = getDocumentWindow();

  const renderDocumentBody = () => {
    if (!detail) return null;
    const { text, winStart } = docWindow;
    const fullText = detail.content;

    if (activeDrawerUtf16Match !== null && drawerQuery.trim()) {
      const mStart = activeDrawerUtf16Match - winStart;
      const mEnd = mStart + drawerQuery.trim().length;
      if (mStart >= 0 && mEnd <= text.length) {
        return (
          <>
            {text.slice(0, mStart)}
            <mark ref={markRef} className="tg-ref-reader-mark">
              {text.slice(mStart, mEnd)}
            </mark>
            {text.slice(mEnd)}
          </>
        );
      }
    }

    if (effectiveHighlight && effectiveHighlight.start >= 0 && effectiveHighlight.end > effectiveHighlight.start) {
      const utf16Start = codePointToUtf16Offset(fullText, effectiveHighlight.start) - winStart;
      const utf16End = codePointToUtf16Offset(fullText, effectiveHighlight.end) - winStart;
      if (utf16Start >= 0 && utf16End > utf16Start && utf16End <= text.length) {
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
      ref={drawerRef}
      tabIndex={-1}
      hidden={!active}
      className="tg-ref-reader-drawer"
      aria-label="参考文献原文阅读器"
    >
      <div className="tg-ref-reader-header">
        <div className="tg-ref-reader-title-wrap">
          <div className="tg-ref-reader-badge-row">
            <span className="tg-ref-reader-badge">参考文献原文</span>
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
              {detail.chars.toLocaleString()} 字 · {detail.chunks.length} 个检索块 · 划选段落或直接基于引用块提炼结构化知识卡
            </p>
          ) : null}
        </div>
        <button
          ref={closeBtnRef}
          type="button"
          className="tg-icon-btn"
          aria-label="关闭文献阅读器"
          onClick={onClose}
        >
          ×
        </button>
      </div>

      {availableReferences && availableReferences.length > 1 && onSelectDoc ? (
        <div className="tg-ref-outline-strip tg-ref-outline-strip--tabs" role="tablist" aria-label="切换已挂载参考文献">
          {availableReferences.map((ref) => {
            const active = ref.docId === docId;
            return (
              <button
                key={ref.docId}
                type="button"
                role="tab"
                aria-selected={active}
                className={`tg-ref-outline-chip${active ? ' is-active' : ''}`}
                title={`切换精读《${ref.title}》`}
                onClick={() => {
                  if (!active) onSelectDoc(ref.docId);
                }}
              >
                {ref.title.length > 20 ? `${ref.title.slice(0, 19)}…` : ref.title}
              </button>
            );
          })}
        </div>
      ) : null}

      {activeDistillSpan ? (
        <div className="tg-ref-selection-bar tg-ref-selection-bar--rich" role="region" aria-label="从文献段落提炼知识卡">
          <div className="tg-ref-selection-top">
            <span className="tg-ref-selection-preview">
              {activeDistillSpan.fromHighlight
                ? '引用段落'
                : selectedChunk
                  ? '已选引用块'
                  : '已划选'}
              （第 {activeDistillSpan.start + 1}–{activeDistillSpan.end} 字）：“
              {activeDistillSpan.quote.replace(/\s+/g, ' ').slice(0, 36)}
              {activeDistillSpan.quote.length > 36 ? '…' : ''}”
            </span>
            <div className="ps-doc-selection-badges">
              {detectedLatex ? (
                <span className="tg-ref-latex-pill" title={`已识别公式：${detectedLatex}`}>
                  ∑ 含 LaTeX 公式
                </span>
              ) : null}
              {!activeDistillSpan.fromHighlight ? (
                <button
                  type="button"
                  className="ps-doc-selection-clear-btn"
                  onClick={() => {
                    setSelectionQuote(null);
                    setSelectedChunk(null);
                    window.getSelection()?.removeAllRanges();
                  }}
                >
                  取消
                </button>
              ) : null}
            </div>
          </div>
          <div className="tg-ref-distill-actions" role="group" aria-label="选择提炼卡片类型">
            {DISTILL_BUTTONS.map((btn) => (
              <button
                key={btn.kind}
                type="button"
                className={`tg-ref-distill-btn${btn.kind === 'formula' && detectedLatex ? ' is-highlight' : ''}`}
                title={btn.title}
                disabled={spawningKind !== null}
                onClick={() => void handleSpawnClick(btn.kind)}
              >
                {spawningKind === btn.kind ? '提炼中…' : btn.label}
              </button>
            ))}
          </div>
        </div>
      ) : null}

      {spawnNotice ? (
        <div className="tg-ref-spawn-notice" role="status">
          {spawnNotice}
        </div>
      ) : null}

      {detail ? (
        <div className="tg-ref-outline-strip ps-doc-reader-toolbar" aria-label="文献内关键词定位与阅读模式">
          <input
            type="search"
            className="tg-cognitive-search-input ps-doc-reader-search"
            placeholder="在文献内查找关键词…"
            aria-label="在文献内查找关键词"
            value={drawerQuery}
            onChange={(e) => {
              setDrawerQuery(e.target.value);
              setDrawerMatchIdx(0);
            }}
            onKeyDown={(e) => {
              if (isImeKeyEvent(e)) return;
              if (e.key === 'Enter' && drawerMatches.length > 0) {
                e.preventDefault();
                setDrawerMatchIdx((prev) =>
                  (prev + (e.shiftKey ? -1 : 1) + drawerMatches.length) % drawerMatches.length,
                );
              }
            }}
          />
          {drawerQuery.trim() ? (
            <span className="tg-cognitive-match-counter">
              {drawerMatches.length > 0
                ? `${Math.min(drawerMatchIdx, drawerMatches.length - 1) + 1} / ${drawerMatches.length}`
                : '0 处'}
            </span>
          ) : null}
          <SegmentedPill
            size="sm"
            layoutId="tg-ref-reader-mode"
            ariaLabel="文献阅读视图模式"
            value={viewMode}
            options={[
              { value: 'rendered', label: '渲染阅读' },
              { value: 'raw', label: '原文划选' },
            ]}
            onChange={setViewMode}
          />
          {!showFullLongDoc && detail.content.length > 100_000 ? (
            <button
              type="button"
              className="tg-ref-outline-chip"
              onClick={() => setShowFullLongDoc(true)}
            >
              展开全文 ({detail.chars.toLocaleString()} 字)
            </button>
          ) : null}
        </div>
      ) : null}

      {detail && detail.outline.length > 0 ? (
        <div className="tg-ref-outline-strip tg-ref-outline-strip--nav" aria-label="文献目录">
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
        ) : viewMode === 'rendered' && detail ? (
          <StructuredDocumentView
            content={docWindow.text}
            baseCpOffset={docWindow.baseCpOffset}
            highlight={activeMarkSpan}
            markRef={markRef}
            chunks={detail.chunks}
            activeChunkId={selectedChunk?.chunkId ?? null}
            selectedSpan={selectedChunk ? { start: selectedChunk.start, end: selectedChunk.end } : null}
            onSelectBlockForDistill={handleSelectBlockForDistill}
          />
        ) : (
          <pre ref={preRef} className="tg-ref-reader-pre">
            {renderDocumentBody()}
          </pre>
        )}
      </div>
    </aside>
  );
}
