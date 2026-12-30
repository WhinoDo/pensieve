import { CARD_WIDTH } from './layout.ts';

const COMBINING_MARK_RE = /\p{M}/u;

export function sanitizeFileStem(title: string): string {
  const cleaned = (title || 'pensieve-board')
    .replace(/[\\/:*?"<>|\r\n\t]+/g, '_')
    .replace(/\s+/g, ' ')
    .trim();
  return (cleaned || 'pensieve-board').slice(0, 64);
}

export function escapeXml(raw: string): string {
  return raw
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&apos;');
}

export function splitGraphemes(text: string): string[] {
  const codePoints = Array.from(text);
  const clusters: string[] = [];
  const n = codePoints.length;
  let i = 0;
  while (i < n) {
    const start = i;
    const firstCp = codePoints[i]!.codePointAt(0) ?? 0;
    i += 1;
    const nextCp = i < n ? (codePoints[i]!.codePointAt(0) ?? 0) : 0;
    if (firstCp >= 0x1f1e6 && firstCp <= 0x1f1ff && nextCp >= 0x1f1e6 && nextCp <= 0x1f1ff) {
      i += 1;
    } else {
      while (i < n) {
        const ch = codePoints[i]!;
        const cp = ch.codePointAt(0) ?? 0;
        if (
          cp === 0xfe0e ||
          cp === 0xfe0f ||
          cp === 0x20e3 ||
          (cp >= 0x1f3fb && cp <= 0x1f3ff) ||
          (cp >= 0xe0020 && cp <= 0xe007f) ||
          COMBINING_MARK_RE.test(ch)
        ) {
          i += 1;
          continue;
        }
        if (cp === 0x200d && i + 1 < n) {
          i += 2;
          continue;
        }
        break;
      }
    }
    clusters.push(codePoints.slice(start, i).join(''));
  }
  return clusters;
}

function isEmojiGrapheme(cluster: string): boolean {
  if (!cluster) return false;
  if (cluster.includes('\u200d') || cluster.includes('\ufe0f') || cluster.includes('\u20e3')) {
    return true;
  }
  const cps = Array.from(cluster);
  const firstCp = cps[0]!.codePointAt(0) ?? 0;
  if (cps.length >= 2 && firstCp >= 0x1f1e6 && firstCp <= 0x1f1ff) {
    const secondCp = cps[1]!.codePointAt(0) ?? 0;
    if (secondCp >= 0x1f1e6 && secondCp <= 0x1f1ff) return true;
  }
  return (
    (firstCp >= 0x1f000 && firstCp <= 0x1faff) ||
    (firstCp >= 0x2600 && firstCp <= 0x27bf) ||
    (firstCp >= 0x2300 && firstCp <= 0x23ff) ||
    (firstCp >= 0x2b50 && firstCp <= 0x2b55)
  );
}

function isEastAsianWide(cp: number): boolean {
  return (
    (cp >= 0x1100 && cp <= 0x115f) ||
    (cp >= 0x2e80 && cp <= 0x303e) ||
    (cp >= 0x3040 && cp <= 0x33ff) ||
    (cp >= 0x3400 && cp <= 0x4dbf) ||
    (cp >= 0x4e00 && cp <= 0xa4cf) ||
    (cp >= 0xac00 && cp <= 0xd7a3) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xfe10 && cp <= 0xfe19) ||
    (cp >= 0xfe30 && cp <= 0xfe6f) ||
    (cp >= 0xff00 && cp <= 0xff60) ||
    (cp >= 0xffe0 && cp <= 0xffe6) ||
    (cp >= 0x20000 && cp <= 0x2fffd) ||
    (cp >= 0x30000 && cp <= 0x3fffd)
  );
}

function svgBadgeGraphemeUnits(cluster: string): number {
  if (isEmojiGrapheme(cluster)) return 2.45;
  const ch = Array.from(cluster)[0] ?? '';
  const cp = ch.codePointAt(0) ?? 0;
  if (cp <= 0x20) return 0.55;
  if (cp <= 0x7f) {
    if ("il1|.,:;!'\"()[]{}".includes(ch)) return 0.65;
    if ('MWmw'.includes(ch)) return 1.55;
    if (ch >= 'A' && ch <= 'Z') return 1.25;
    return 1.0;
  }
  return isEastAsianWide(cp) ? 1.85 : 1.25;
}

export function svgTextGraphemeUnits(cluster: string): number {
  if (isEmojiGrapheme(cluster)) return 1.85;
  const cp = cluster.codePointAt(0) ?? 0;
  return cp > 127 ? 1.85 : 1.0;
}

export function measureTextUnits(text: string, unitFn = svgTextGraphemeUnits): number {
  let total = 0;
  for (const g of splitGraphemes(text)) total += unitFn(g);
  return total;
}

export function truncateGraphemesWithEllipsis(
  text: string,
  maxUnits: number,
  unitFn: (cluster: string) => number,
  ellipsisUnits = 1.5,
): string {
  const clusters = splitGraphemes(text);
  if (clusters.length === 0) return '';
  let total = 0;
  for (const g of clusters) total += unitFn(g);
  if (total <= maxUnits) return text;
  const budget = maxUnits - ellipsisUnits;
  let out = '';
  let used = 0;
  for (const g of clusters) {
    const step = unitFn(g);
    if (used + step > budget) {
      return (out ? out.trimEnd() : g) + '…';
    }
    out += g;
    used += step;
  }
  return out.trimEnd() + '…';
}

export function formatSvgBadge(badge: string, devLabel = ''): { text: string; width: number } {
  const pxPerUnit = 6;
  const hPadPx = 20;
  const innerW = CARD_WIDTH - 14 - 12;
  let devEstPx = 0;
  if (devLabel) {
    for (const g of splitGraphemes(devLabel)) {
      devEstPx += svgBadgeGraphemeUnits(g) * pxPerUnit * (10 / 10.5);
    }
  }
  const maxBadgeW = innerW - (devLabel ? Math.round((devEstPx + 10) * 10) / 10 : 0);
  const maxTextUnits = Math.max(4, (maxBadgeW - hPadPx) / pxPerUnit);

  const cleaned = badge.replace(/\s+/g, ' ').trim();
  const display = truncateGraphemesWithEllipsis(cleaned, maxTextUnits, svgBadgeGraphemeUnits, 1.85);
  let estPx = 0;
  for (const g of splitGraphemes(display)) {
    estPx += svgBadgeGraphemeUnits(g) * pxPerUnit;
  }
  const width = Math.max(56, Math.min(maxBadgeW, Math.round((estPx + hPadPx) * 10) / 10));
  return { text: display, width };
}

function isAsciiWordChar(cluster: string): boolean {
  return cluster.length === 1 && /^[A-Za-z0-9_.-]$/.test(cluster);
}

function wrapSingleParagraph(
  paragraph: string,
  maxUnits: number,
  maxLines: number,
): string[] {
  const cleaned = paragraph.replace(/[ \t]+/g, ' ').trim();
  if (!cleaned) return [];
  if (maxLines <= 1) {
    return [truncateGraphemesWithEllipsis(cleaned, maxUnits, svgTextGraphemeUnits)];
  }
  const clusters = splitGraphemes(cleaned);
  const lines: string[] = [];
  let lineStart = 0;
  let units = 0;
  let lastBreakIdx = -1;
  let lastBreakUnits = 0;
  for (let idx = 0; idx < clusters.length; idx += 1) {
    const cluster = clusters[idx]!;
    const step = svgTextGraphemeUnits(cluster);
    if (cluster === ' ') {
      lastBreakIdx = idx;
      lastBreakUnits = units;
    }
    if (units + step > maxUnits && idx > lineStart) {
      let splitIdx = idx;
      if (
        isAsciiWordChar(cluster) &&
        isAsciiWordChar(clusters[idx - 1] ?? '') &&
        lastBreakIdx > lineStart &&
        lastBreakUnits >= maxUnits * 0.55
      ) {
        splitIdx = lastBreakIdx;
      }
      const lineText = clusters.slice(lineStart, splitIdx).join('').trimEnd();
      if (lineText) lines.push(lineText);
      let nextStart = splitIdx;
      while (nextStart < clusters.length && clusters[nextStart] === ' ') nextStart += 1;
      if (lines.length === maxLines - 1) {
        const rest = clusters.slice(nextStart).join('').trim();
        if (rest) {
          lines.push(truncateGraphemesWithEllipsis(rest, maxUnits, svgTextGraphemeUnits));
        }
        return lines;
      }
      lineStart = nextStart;
      idx = nextStart - 1;
      units = 0;
      lastBreakIdx = -1;
      lastBreakUnits = 0;
    } else {
      units += step;
    }
  }
  const tail = clusters.slice(lineStart).join('').trim();
  if (tail) lines.push(tail);
  return lines;
}

export function wrapMultilineText(
  text: string,
  maxUnits: number,
  maxTotalLines: number,
): string[] {
  const paragraphs = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  const out: string[] = [];
  for (let pIdx = 0; pIdx < paragraphs.length; pIdx += 1) {
    const remaining = maxTotalLines - out.length;
    if (remaining <= 0) break;
    const raw = paragraphs[pIdx]!.trim();
    if (!raw) continue;
    const hasMoreNonEmpty = paragraphs.slice(pIdx + 1).some((p) => p.trim().length > 0);
    if (remaining === 1 && hasMoreNonEmpty) {
      const clipped = truncateGraphemesWithEllipsis(raw, maxUnits - 1.5, svgTextGraphemeUnits);
      out.push(clipped.endsWith('…') ? clipped : `${clipped}…`);
      break;
    }
    const wrapped = wrapSingleParagraph(raw, maxUnits, remaining);
    out.push(...wrapped);
  }
  return out;
}

export function normalizeForQuoteDedup(raw: string): string {
  return raw
    .replace(/\s+/g, '')
    .replace(/[，。！？、；：,.!?;:「」『』“”"'（）()]/g, '')
    .toLowerCase();
}
