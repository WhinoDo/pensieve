/**
 * Formats a verified evidence quote for `.tg-card-quote`.
 *
 * For `formula` cards that already render `<FormulaRenderer latex={...} />`,
 * redundant raw LaTeX delimiters (`$$...$$`, `\[...\]`, `$...$`) are stripped so
 * users do not see duplicate raw TeX source directly underneath the rendered math.
 */
export function formatCardQuotePreview(
  rawQuote: string,
  options: { isFormula: boolean; hasLatex: boolean },
): string {
  const trimmed = rawQuote.trim();
  if (!trimmed) return '';
  if (!options.isFormula || !options.hasLatex) {
    return trimmed;
  }

  let cleaned = trimmed
    .replace(/\$\$[\s\S]*?\$\$/g, '')
    .replace(/\\\[[\s\S]*?\\\]/g, '')
    .replace(/\\\([\s\S]*?\\\)/g, '')
    .replace(/\$(?!\d+(?:\.\d+)?(?:\b|[^\w\\]))[^$\n]+\$/g, '')
    .replace(/\s+/g, ' ')
    .replace(/([：:，,；;])\s*([，,；;。！？!?])/g, '$1')
    .replace(/^[，,；;、\s]+/, '')
    .replace(/[，,；;、\s]+$/, '')
    .trim();

  // If stripping delimiters leaves only bare LaTeX commands (e.g. `\frac{...}`)
  // or <= 1 symbol, omit the redundant quote box entirely.
  if (!cleaned || /\\[a-zA-Z]{2,}/.test(cleaned) || Array.from(cleaned).length <= 1) {
    return '';
  }
  return cleaned;
}
