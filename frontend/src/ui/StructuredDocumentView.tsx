import { Fragment, useMemo, useState, type ReactNode, type RefObject } from 'react';
import { FormulaRenderer } from '../features/thinking/FormulaRenderer';
import { copyTextSafe } from './clipboard';
import {
  computeInlineHighlightSlices,
  parseStructuredDocument,
  resolveChunkAnchors,
  type CodePointSpan,
  type DocumentBlock,
  type InlineNode,
  type ReferenceChunkAnchor,
  type ReferenceChunkMeta,
} from './structuredDocument';

export interface StructuredDocumentViewProps {
  content: string;
  baseCpOffset?: number;
  highlight?: CodePointSpan | null;
  markRef?: RefObject<HTMLElement | null>;
  chunks?: ReadonlyArray<ReferenceChunkMeta>;
  activeChunkId?: string | null;
  selectedSpan?: CodePointSpan | null;
  onSelectBlockForDistill?: (params: {
    start: number;
    end: number;
    chunkId?: string;
    kindHint?: 'formula';
  }) => void;
  className?: string;
}

function overlaps(start: number, end: number, span: CodePointSpan | null | undefined): boolean {
  if (!span || span.end <= span.start) return false;
  return end > span.start && start < span.end;
}

function CodeBlockCard({
  language,
  code,
  codeCpStart,
  codeCpEnd,
  highlight,
  takeMarkRef,
  className = '',
}: {
  language: string;
  code: string;
  codeCpStart: number;
  codeCpEnd: number;
  highlight: CodePointSpan | null;
  takeMarkRef: () => RefObject<HTMLElement | null> | undefined;
  className?: string;
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const ok = await copyTextSafe(code);
    setCopied(ok);
    if (ok) {
      window.setTimeout(() => setCopied(false), 1600);
    }
  };

  const slices = computeInlineHighlightSlices(code, codeCpStart, highlight);
  return (
    <div
      className={`ps-doc-code-block${className}`}
      data-cp-start={codeCpStart}
      data-cp-end={codeCpEnd}
    >
      <div className="ps-doc-code-header">
        <span className="ps-doc-code-lang">{language || 'code'}</span>
        <button
          type="button"
          className="ps-doc-code-copy-btn"
          aria-label={`复制${language || '代码'}块`}
          onClick={() => void handleCopy()}
        >
          {copied ? '已复制' : '复制'}
        </button>
      </div>
      <pre className="ps-doc-code-pre">
        <code>
          {slices.map((slice, idx) =>
            slice.highlighted ? (
              <mark key={idx} ref={takeMarkRef()} className="tg-ref-reader-mark">
                {slice.text}
              </mark>
            ) : (
              <Fragment key={idx}>{slice.text}</Fragment>
            ),
          )}
        </code>
      </pre>
    </div>
  );
}

/**
 * 共享结构化 Markdown / 代码块 / KaTeX 公式渲染视图：
 * - 零 HTML 拼接注入（仅公式节点经 FormulaRenderer 使用 KaTeX trust: false 同步渲染）；
 * - 围栏代码块保持原始缩进与横向滚动，避免长行软换行破坏可读性；
 * - 支持 Unicode 码点区间高亮（mark.tg-ref-reader-mark）与引用块/公式块级提炼入口。
 */
export function StructuredDocumentView({
  content,
  baseCpOffset = 0,
  highlight = null,
  markRef,
  chunks,
  activeChunkId = null,
  selectedSpan = null,
  onSelectBlockForDistill,
  className = '',
}: StructuredDocumentViewProps) {
  const blocks = useMemo(() => parseStructuredDocument(content), [content]);
  const chunkAnchors = useMemo(
    () =>
      chunks && chunks.length > 0
        ? resolveChunkAnchors(blocks, chunks, baseCpOffset)
        : null,
    [blocks, chunks, baseCpOffset],
  );

  let markClaimed = false;
  const takeMarkRef = (): RefObject<HTMLElement | null> | undefined => {
    if (!markRef || markClaimed) return undefined;
    markClaimed = true;
    return markRef;
  };

  const renderHighlightedText = (text: string, segCpStart: number): ReactNode => {
    const slices = computeInlineHighlightSlices(text, segCpStart, highlight);
    return slices.map((slice, idx) =>
      slice.highlighted ? (
        <mark key={idx} ref={takeMarkRef()} className="tg-ref-reader-mark">
          {slice.text}
        </mark>
      ) : (
        <Fragment key={idx}>{slice.text}</Fragment>
      ),
    );
  };

  const renderInlines = (nodes: readonly InlineNode[]): ReactNode =>
    nodes.map((node, idx) => {
      const start = node.cpStart + baseCpOffset;
      const end = node.cpEnd + baseCpOffset;
      switch (node.type) {
        case 'text':
          return <Fragment key={idx}>{renderHighlightedText(node.text, start)}</Fragment>;
        case 'code':
          return (
            <code key={idx} className="ps-doc-inline-code">
              {renderHighlightedText(node.text, start + 1)}
            </code>
          );
        case 'math': {
          const formulaNode = (
            <FormulaRenderer
              latex={node.latex}
              displayMode={false}
              compact
              className="ps-doc-inline-math"
            />
          );
          if (overlaps(start, end, highlight)) {
            return (
              <mark
                key={idx}
                ref={takeMarkRef()}
                className="tg-ref-reader-mark ps-doc-mark--math-inline"
              >
                {formulaNode}
              </mark>
            );
          }
          return <Fragment key={idx}>{formulaNode}</Fragment>;
        }
        case 'strong':
          return <strong key={idx}>{renderInlines(node.children)}</strong>;
        case 'em':
          return <em key={idx}>{renderInlines(node.children)}</em>;
        case 'link': {
          const isInternalHash = node.href.startsWith('#');
          return (
            <a
              key={idx}
              className="ps-doc-link"
              href={node.href}
              target={isInternalHash ? undefined : '_blank'}
              rel={isInternalHash ? undefined : 'noopener noreferrer'}
              onClick={
                isInternalHash
                  ? undefined
                  : (event) => {
                      if (window.pensieveWorkspace?.openExternal) {
                        event.preventDefault();
                        void window.pensieveWorkspace.openExternal(node.href);
                      }
                    }
              }
            >
              {renderInlines(node.children)}
            </a>
          );
        }
      }
    });

  const renderChunkBars = (anchors: readonly ReferenceChunkAnchor[] | undefined) => {
    if (!anchors || !onSelectBlockForDistill) return null;
    return anchors.map((anchor) => {
      const isActive = activeChunkId === anchor.chunkId;
      return (
        <div
          key={anchor.chunkId}
          className={`ps-doc-chunk-bar${isActive ? ' is-active' : ''}`}
          data-chunk-id={anchor.chunkId}
        >
          <span className="ps-doc-chunk-label">
            引用块 {anchor.chunkIndex + 1}
            {anchor.heading ? ` · ${anchor.heading}` : ''}
          </span>
          <button
            type="button"
            className="ps-doc-chunk-distill-btn"
            data-testid={`ref-chunk-distill-${anchor.chunkIndex}`}
            aria-label={`提炼引用块 ${anchor.chunkIndex + 1}${anchor.heading ? `：${anchor.heading}` : ''}`}
            onClick={() =>
              onSelectBlockForDistill({
                start: anchor.start,
                end: anchor.end,
                chunkId: anchor.chunkId,
              })
            }
          >
            {isActive ? '已选此块' : '+ 提炼此块'}
          </button>
        </div>
      );
    });
  };

  const renderBlock = (block: DocumentBlock, index: number): ReactNode => {
    const start = block.cpStart + baseCpOffset;
    const end = block.cpEnd + baseCpOffset;
    const isSelectedBlock =
      Boolean(onSelectBlockForDistill) &&
      overlaps(start, end, selectedSpan) &&
      !activeChunkId;
    const hasChunkBars = Boolean(chunkAnchors && chunkAnchors.byBlockIndex.size > 0);
    const showFallbackDistill =
      Boolean(onSelectBlockForDistill) &&
      !hasChunkBars &&
      (block.type === 'paragraph' || block.type === 'blockquote' || block.type === 'code' || block.type === 'list');
    const blockStateClass = isSelectedBlock ? ' is-selected-block' : '';

    let node: ReactNode;
    switch (block.type) {
      case 'heading': {
        const HeadingTag = `h${block.level}` as 'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6';
        node = (
          <HeadingTag
            className={`ps-doc-heading ps-doc-h${block.level}`}
            data-cp-start={start}
            data-cp-end={end}
          >
            {renderInlines(block.inlines)}
          </HeadingTag>
        );
        break;
      }
      case 'code':
        node = (
          <CodeBlockCard
            language={block.language}
            code={block.code}
            codeCpStart={block.codeCpStart + baseCpOffset}
            codeCpEnd={block.codeCpEnd + baseCpOffset}
            highlight={highlight}
            takeMarkRef={takeMarkRef}
            className={blockStateClass}
          />
        );
        break;
      case 'math': {
        const isMathHighlighted = overlaps(start, end, highlight);
        const formulaView = (
          <FormulaRenderer latex={block.latex} displayMode className="ps-doc-math-render" />
        );
        node = (
          <div
            className={`ps-doc-math-block${blockStateClass}`}
            data-cp-start={start}
            data-cp-end={end}
          >
            <div className="ps-doc-math-scroll">
              {isMathHighlighted ? (
                <mark ref={takeMarkRef()} className="tg-ref-reader-mark ps-doc-mark--math">
                  {formulaView}
                </mark>
              ) : (
                formulaView
              )}
            </div>
            {onSelectBlockForDistill ? (
              <div className="ps-doc-block-footer">
                <button
                  type="button"
                  className="ps-doc-chunk-distill-btn is-formula"
                  data-testid={`ref-formula-distill-${index}`}
                  aria-label="提炼此公式块为知识卡"
                  onClick={() =>
                    onSelectBlockForDistill({ start, end, kindHint: 'formula' })
                  }
                >
                  + 提炼公式
                </button>
              </div>
            ) : null}
          </div>
        );
        break;
      }
      case 'blockquote':
        node = (
          <blockquote
            className={`ps-doc-blockquote${blockStateClass}`}
            data-cp-start={start}
            data-cp-end={end}
          >
            {block.lines.map((line, lineIdx) => (
              <p key={lineIdx} className="ps-doc-blockquote-line">
                {renderInlines(line.inlines)}
              </p>
            ))}
          </blockquote>
        );
        break;
      case 'list': {
        const ListTag = block.ordered ? 'ol' : 'ul';
        node = (
          <ListTag
            className={`ps-doc-list${block.ordered ? ' is-ordered' : ''}${blockStateClass}`}
            start={block.ordered && block.start !== 1 ? block.start : undefined}
            data-cp-start={start}
            data-cp-end={end}
          >
            {block.items.map((item, itemIdx) => (
              <li key={itemIdx}>{renderInlines(item.inlines)}</li>
            ))}
          </ListTag>
        );
        break;
      }
      case 'table':
        node = (
          <div className="ps-doc-table-wrap" data-cp-start={start} data-cp-end={end}>
            <table className="ps-doc-table">
              <thead>
                <tr>
                  {block.headers.map((cell, cIdx) => (
                    <th key={cIdx} style={{ textAlign: block.alignments[cIdx] ?? undefined }}>
                      {renderInlines(cell.inlines)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, rIdx) => (
                  <tr key={rIdx}>
                    {row.map((cell, cIdx) => (
                      <td key={cIdx} style={{ textAlign: block.alignments[cIdx] ?? undefined }}>
                        {renderInlines(cell.inlines)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
        break;
      case 'hr':
        node = <hr className="ps-doc-hr" data-cp-start={start} data-cp-end={end} />;
        break;
      case 'paragraph':
        node = (
          <p
            className={`ps-doc-p${blockStateClass}`}
            data-cp-start={start}
            data-cp-end={end}
          >
            {renderInlines(block.inlines)}
          </p>
        );
        break;
    }

    return (
      <Fragment key={`${block.type}-${block.cpStart}-${index}`}>
        {renderChunkBars(chunkAnchors?.byBlockIndex.get(index))}
        {node}
        {showFallbackDistill && onSelectBlockForDistill ? (
          <div className="ps-doc-block-footer">
            <button
              type="button"
              className="ps-doc-chunk-distill-btn"
              data-testid={`ref-block-distill-${index}`}
              aria-label="提炼此段落为知识卡"
              onClick={() => onSelectBlockForDistill({ start, end })}
            >
              + 提炼此块
            </button>
          </div>
        ) : null}
      </Fragment>
    );
  };

  return (
    <div className={`ps-doc-view${className ? ` ${className}` : ''}`}>
      {blocks.length === 0 ? (
        <p className="ps-doc-empty">暂无可显示的原文内容。</p>
      ) : (
        blocks.map(renderBlock)
      )}
    </div>
  );
}
