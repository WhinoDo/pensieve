const INVISIBLE_ONLY_SEGMENT_RE = /^[\s\u200B-\u200D\uFE0E\uFE0F]+$/u;
const FALLBACK_STRIP_RE = /[\s\u200B-\u200D\uFE0E\uFE0F]+/gu;

const GRAPHEME_SEGMENTER =
  typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function'
    ? new Intl.Segmenter('zh-CN', { granularity: 'grapheme' })
    : null;

/**
 * 按用户感知字素簇（grapheme cluster）统计正文非空白字数，
 * 避免 ZWJ（U+200D）、VS16（U+FE0F）等不可见组合码点虚高计数。
 */
export function countDisplayWords(text: string): number {
  if (!text) return 0;
  if (!GRAPHEME_SEGMENTER) {
    return Array.from(text.replace(FALLBACK_STRIP_RE, '')).length;
  }
  let count = 0;
  for (const part of GRAPHEME_SEGMENTER.segment(text)) {
    if (!INVISIBLE_ONLY_SEGMENT_RE.test(part.segment)) {
      count += 1;
    }
  }
  return count;
}
