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
 * - 使用 throwOnError: true 配合中性 fallback 代码块，杜绝 KaTeX #cc0000 亮红未知宏与解析报错残留；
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
        throwOnError: true,
        strict: 'ignore',
        trust: false,
        output: 'htmlAndMathml',
        maxSize: 12,
        maxExpand: 200,
      });
      if (html.includes('#cc0000') || html.includes('katex-error')) {
        return { html: '', failed: true };
      }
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
