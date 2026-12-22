import { useMemo } from 'react';
import katex from 'katex';
import 'katex/dist/katex.min.css';
import { normalizeLatexInput } from './types';

export interface FormulaRendererProps {
  latex?: string | null;
  displayMode?: boolean;
  compact?: boolean;
  className?: string;
  placeholder?: string;
}

/**
 * 基于 KaTeX 的纯同步公式渲染组件：
 * - 使用 trust: false 禁用超链接与任意内联样式指令；
 * - 使用 throwOnError: false 平滑兜底流式未闭合的半截 LaTeX；
 * - 零异步重排，保障画布 60fps 阻尼布局稳定性。
 */
export function FormulaRenderer({
  latex,
  displayMode = true,
  compact = false,
  className = '',
  placeholder = '待补充公式',
}: FormulaRendererProps) {
  const cleaned = useMemo(() => normalizeLatexInput(latex ?? ''), [latex]);

  const rendered = useMemo(() => {
    if (!cleaned) return { html: '', failed: false };
    try {
      const html = katex.renderToString(cleaned, {
        displayMode,
        throwOnError: false,
        strict: 'ignore',
        trust: false,
        output: 'htmlAndMathml',
        maxSize: 12,
        maxExpand: 200,
      });
      return { html, failed: false };
    } catch {
      return { html: '', failed: true };
    }
  }, [cleaned, displayMode]);

  if (!cleaned) {
    return (
      <div className={`tg-formula-empty${className ? ` ${className}` : ''}`}>
        {placeholder}
      </div>
    );
  }

  if (rendered.failed) {
    return (
      <code
        className={`tg-formula-fallback${compact ? ' is-compact' : ''}${className ? ` ${className}` : ''}`}
      >
        {cleaned}
      </code>
    );
  }

  return (
    <div
      className={`tg-formula-view${compact ? ' is-compact' : ''}${displayMode ? ' is-display' : ' is-inline'}${className ? ` ${className}` : ''}`}
      data-latex={cleaned}
      aria-label={`数学公式：${cleaned}`}
      dangerouslySetInnerHTML={{ __html: rendered.html }}
    />
  );
}
