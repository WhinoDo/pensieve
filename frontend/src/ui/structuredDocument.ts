export interface CodePointSpan {
  start: number;
  end: number;
}

export type InlineNode =
  | { type: 'text'; text: string; cpStart: number; cpEnd: number }
  | { type: 'code'; text: string; cpStart: number; cpEnd: number }
  | { type: 'math'; latex: string; raw: string; cpStart: number; cpEnd: number }
  | { type: 'strong'; children: InlineNode[]; cpStart: number; cpEnd: number }
  | { type: 'em'; children: InlineNode[]; cpStart: number; cpEnd: number }
  | { type: 'link'; href: string; children: InlineNode[]; cpStart: number; cpEnd: number };

export interface TextLineSpan {
  text: string;
  inlines: InlineNode[];
  cpStart: number;
  cpEnd: number;
  textCpStart: number;
}

export interface TableCellNode {
  inlines: InlineNode[];
  text: string;
  cpStart: number;
  cpEnd: number;
}

export type DocumentBlock =
  | {
      type: 'heading';
      level: 1 | 2 | 3 | 4 | 5 | 6;
      text: string;
      inlines: InlineNode[];
      cpStart: number;
      cpEnd: number;
      textCpStart: number;
    }
  | {
      type: 'code';
      language: string;
      code: string;
      cpStart: number;
      cpEnd: number;
      codeCpStart: number;
      codeCpEnd: number;
    }
  | {
      type: 'math';
      latex: string;
      raw: string;
      cpStart: number;
      cpEnd: number;
    }
  | {
      type: 'blockquote';
      lines: TextLineSpan[];
      cpStart: number;
      cpEnd: number;
    }
  | {
      type: 'list';
      ordered: boolean;
      start: number;
      items: TextLineSpan[];
      cpStart: number;
      cpEnd: number;
    }
  | {
      type: 'table';
      headers: TableCellNode[];
      alignments: Array<'left' | 'center' | 'right' | null>;
      rows: TableCellNode[][];
      cpStart: number;
      cpEnd: number;
    }
  | { type: 'hr'; cpStart: number; cpEnd: number }
  | {
      type: 'paragraph';
      text: string;
      inlines: InlineNode[];
      cpStart: number;
      cpEnd: number;
    };

export interface HighlightSlice {
  text: string;
  highlighted: boolean;
}

export interface ReferenceChunkMeta {
  chunk_id: string;
  chunk_index: number;
  heading: string;
  char_start: number;
  char_end: number;
  chunk_text: string;
}

export interface ReferenceChunkAnchor {
  chunkId: string;
  chunkIndex: number;
  heading: string;
  start: number;
  end: number;
  hasLatex: boolean;
}

interface LineEntry {
  text: string;
  rawWithEol: string;
  cpStart: number;
  cpEnd: number;
  nextCp: number;
  utf16Start: number;
  utf16End: number;
}

const HEADING_RE = /^(#{1,6})[ \t]+(.+?)(?:[ \t]+#*)?$/;
const FENCE_OPEN_RE = /^[ \t]*(`{3,}|~{3,})([^\n]*)$/;
const HR_RE = /^[ \t]*(?:-[ \t]*){3,}$|^[ \t]*(?:\*[ \t]*){3,}$|^[ \t]*(?:_[ \t]*){3,}$/;
const BLOCKQUOTE_RE = /^[ \t]*>[ \t]?/;
const UL_ITEM_RE = /^[ \t]*[-*+][ \t]+(.*)$/;
const OL_ITEM_RE = /^[ \t]*(\d+)\.[ \t]+(.*)$/;
const TABLE_SEP_RE = /^[ \t]*\|?(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*:?-+:?[ \t]*\|?[ \t]*$/;
const LATEX_SIGNAL_RE = /\$\$|\\\[|\\\(|\\[a-zA-Z]+\{|[=<>^_]\s*[A-Za-z0-9\\({]/;

const LATEX_SYMBOL_MAP: ReadonlyArray<readonly [RegExp, string]> = [
  [/\\text\{([^{}]*)\}/g, '$1'],
  [/\\mathrm\{([^{}]*)\}/g, '$1'],
  [/\\mathcal\{([^{}]*)\}/g, '$1'],
  [/\\mathbf\{([^{}]*)\}/g, '$1'],
  [/\\operatorname\{([^{}]*)\}/g, '$1'],
  [/\\frac\{([^{}]*)\}\{([^{}]*)\}/g, '($1)/($2)'],
  [/\\sqrt\{([^{}]*)\}/g, '√($1)'],
  [/\\sum(?![a-zA-Z])/g, '∑'],
  [/\\prod(?![a-zA-Z])/g, '∏'],
  [/\\int(?![a-zA-Z])/g, '∫'],
  [/\\ge(?![a-zA-Z])|\\geq(?![a-zA-Z])/g, '≥'],
  [/\\le(?![a-zA-Z])|\\leq(?![a-zA-Z])/g, '≤'],
  [/\\neq(?![a-zA-Z])|\\ne(?![a-zA-Z])/g, '≠'],
  [/\\approx(?![a-zA-Z])/g, '≈'],
  [/\\times(?![a-zA-Z])/g, '×'],
  [/\\cdot(?![a-zA-Z])/g, '·'],
  [/\\subset(?![a-zA-Z])/g, '⊂'],
  [/\\subseteq(?![a-zA-Z])/g, '⊆'],
  [/\\in(?![a-zA-Z])/g, '∈'],
  [/\\infty(?![a-zA-Z])/g, '∞'],
  [/\\alpha(?![a-zA-Z])/g, 'α'],
  [/\\beta(?![a-zA-Z])/g, 'β'],
  [/\\gamma(?![a-zA-Z])/g, 'γ'],
  [/\\delta(?![a-zA-Z])/g, 'δ'],
  [/\\lambda(?![a-zA-Z])/g, 'λ'],
  [/\\mu(?![a-zA-Z])/g, 'μ'],
  [/\\sigma(?![a-zA-Z])/g, 'σ'],
  [/\\theta(?![a-zA-Z])/g, 'θ'],
  [/\\pi(?![a-zA-Z])/g, 'π'],
  [/\\rightarrow(?![a-zA-Z])|\\to(?![a-zA-Z])/g, '→'],
  [/\\left(?![a-zA-Z])|\\right(?![a-zA-Z])/g, ''],
];

/** 统计字符串中的 Unicode 码点数量（与 Python `len(s)` 及 JS `Array.from(s).length` 一致）。 */
export function countCodePoints(text: string): number {
  let count = 0;
  for (let i = 0; i < text.length; ) {
    const cp = text.codePointAt(i);
    count += 1;
    i += cp !== undefined && cp > 0xffff ? 2 : 1;
  }
  return count;
}

/** 仅允许安全协议与站内锚点，阻止 `javascript:` / `data:` 链接注入。 */
export function sanitizeLinkHref(rawHref: string): string | null {
  const trimmed = rawHref.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith('#')) return trimmed;
  if (/^(https?:|mailto:)/i.test(trimmed)) return trimmed;
  return null;
}

function splitLinesWithOffsets(content: string): LineEntry[] {
  const entries: LineEntry[] = [];
  let utf16 = 0;
  let cpCursor = 0;

  while (utf16 < content.length) {
    let lineEnd = utf16;
    while (
      lineEnd < content.length &&
      content[lineEnd] !== '\n' &&
      content[lineEnd] !== '\r'
    ) {
      lineEnd += 1;
    }
    let eolEnd = lineEnd;
    if (content[eolEnd] === '\r' && content[eolEnd + 1] === '\n') {
      eolEnd += 2;
    } else if (content[eolEnd] === '\n' || content[eolEnd] === '\r') {
      eolEnd += 1;
    }
    const text = content.slice(utf16, lineEnd);
    const rawWithEol = content.slice(utf16, eolEnd);
    const textCpLen = countCodePoints(text);
    const totalCpLen = countCodePoints(rawWithEol);
    entries.push({
      text,
      rawWithEol,
      cpStart: cpCursor,
      cpEnd: cpCursor + textCpLen,
      nextCp: cpCursor + totalCpLen,
      utf16Start: utf16,
      utf16End: lineEnd,
    });
    utf16 = eolEnd;
    cpCursor += totalCpLen;
  }
  return entries;
}

function isClosingFence(line: string, markerChar: string, markerLen: number): boolean {
  const trimmed = line.trim();
  if (trimmed.length < markerLen) return false;
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] !== markerChar) return false;
  }
  return true;
}

function findBlockMath(
  lines: readonly LineEntry[],
  startIdx: number,
): { block: DocumentBlock; nextIdx: number } | null {
  const first = lines[startIdx]!;
  const trimmed = first.text.trimStart();
  const isDollar = trimmed.startsWith('$$');
  const isBracket = trimmed.startsWith('\\[');
  if (!isDollar && !isBracket) return null;

  const closeDelim = isDollar ? '$$' : '\\]';
  const openLen = 2;
  const afterOpen = trimmed.slice(openLen);
  const sameLineClose = afterOpen.indexOf(closeDelim);

  if (sameLineClose >= 0) {
    const afterClose = afterOpen.slice(sameLineClose + closeDelim.length).trim();
    if (afterClose.length > 0) return null;
    const latex = afterOpen.slice(0, sameLineClose).trim();
    if (!latex) return null;
    return {
      block: {
        type: 'math',
        latex,
        raw: first.text,
        cpStart: first.cpStart,
        cpEnd: first.cpEnd,
      },
      nextIdx: startIdx + 1,
    };
  }

  for (let j = startIdx + 1; j < lines.length; j += 1) {
    const candidate = lines[j]!.text;
    const closeIdx = candidate.indexOf(closeDelim);
    if (closeIdx < 0) continue;
    if (candidate.slice(closeIdx + closeDelim.length).trim().length > 0) return null;
    const innerParts: string[] = [];
    if (afterOpen.trim()) innerParts.push(afterOpen.trim());
    for (let k = startIdx + 1; k < j; k += 1) {
      innerParts.push(lines[k]!.text);
    }
    const lastPart = candidate.slice(0, closeIdx).trim();
    if (lastPart) innerParts.push(lastPart);
    const latex = innerParts.join('\n').trim();
    if (!latex) return null;
    return {
      block: {
        type: 'math',
        latex,
        raw: lines.slice(startIdx, j + 1).map((l) => l.rawWithEol).join('').replace(/\r?\n$/, ''),
        cpStart: first.cpStart,
        cpEnd: lines[j]!.cpEnd,
      },
      nextIdx: j + 1,
    };
  }
  return null;
}

function splitTableCells(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  return trimmed.split('|').map((cell) => cell.trim());
}

function parseTableAlignments(sepLine: string): Array<'left' | 'center' | 'right' | null> {
  return splitTableCells(sepLine).map((cell) => {
    const left = cell.startsWith(':');
    const right = cell.endsWith(':');
    if (left && right) return 'center';
    if (right) return 'right';
    if (left) return 'left';
    return null;
  });
}

function buildTableRowCells(line: LineEntry): TableCellNode[] {
  const raw = line.text;
  const cells: TableCellNode[] = [];
  let start = 0;
  while (start < raw.length && /\s/.test(raw[start]!)) start += 1;
  if (raw[start] === '|') start += 1;
  let end = raw.length;
  while (end > start && /\s/.test(raw[end - 1]!)) end -= 1;
  if (end > start && raw[end - 1] === '|') end -= 1;

  let pos = start;
  while (pos <= end) {
    const bar = raw.indexOf('|', pos);
    const segEnd = bar < 0 || bar > end ? end : bar;
    let cellStart = pos;
    let cellEnd = segEnd;
    while (cellStart < cellEnd && /\s/.test(raw[cellStart]!)) cellStart += 1;
    while (cellEnd > cellStart && /\s/.test(raw[cellEnd - 1]!)) cellEnd -= 1;
    const cellText = raw.slice(cellStart, cellEnd);
    const cellCpStart = line.cpStart + countCodePoints(raw.slice(0, cellStart));
    const cellCpEnd = cellCpStart + countCodePoints(cellText);
    cells.push({
      inlines: parseInlineTokens(cellText, cellCpStart),
      text: cellText,
      cpStart: cellCpStart,
      cpEnd: cellCpEnd,
    });
    if (bar < 0 || bar > end) break;
    pos = bar + 1;
  }
  return cells;
}

function isTableStart(lines: readonly LineEntry[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  return lines[idx]!.text.includes('|') && TABLE_SEP_RE.test(lines[idx + 1]!.text);
}

function isBlockStarter(lines: readonly LineEntry[], idx: number): boolean {
  const text = lines[idx]!.text;
  if (!text.trim()) return true;
  if (HEADING_RE.test(text) || FENCE_OPEN_RE.test(text) || HR_RE.test(text)) return true;
  if (BLOCKQUOTE_RE.test(text) || UL_ITEM_RE.test(text) || OL_ITEM_RE.test(text)) return true;
  if (isTableStart(lines, idx)) return true;
  if (findBlockMath(lines, idx) !== null) return true;
  return false;
}

function findInlineDollarEnd(text: string, openIdx: number): number {
  const firstAfter = text[openIdx + 1];
  if (!firstAfter || /\s/.test(firstAfter) || firstAfter === '$') return -1;
  for (let i = openIdx + 1; i < text.length; i += 1) {
    if (text[i] === '\\') {
      i += 1;
      continue;
    }
    if (text[i] !== '$') continue;
    // 遇到前导空白的 `$`（如 `$100 ... $200` 或 `$100 ... $x$`）时终止，避免跨越普通货币金额误配
    if (i === openIdx + 1 || /\s/.test(text[i - 1]!)) return -1;
    if (text[i + 1] === '$' || /\d/.test(text[i + 1] ?? '')) return -1;
    const inner = text.slice(openIdx + 1, i);
    if (/^\d+(?:[.,]\d+)?$/.test(inner.trim())) return -1;
    if (/[。！？]/.test(inner)) return -1;
    return i;
  }
  return -1;
}

function pushTextNode(out: InlineNode[], text: string, cpStart: number): number {
  if (!text) return cpStart;
  const cpLen = countCodePoints(text);
  const prev = out[out.length - 1];
  if (prev && prev.type === 'text') {
    prev.text += text;
    prev.cpEnd += cpLen;
  } else {
    out.push({ type: 'text', text, cpStart, cpEnd: cpStart + cpLen });
  }
  return cpStart + cpLen;
}

function matchClosingMarker(text: string, start: number, marker: string): number {
  const idx = text.indexOf(marker, start);
  if (idx < 0 || idx === start) return -1;
  if (marker.length === 1 && /\s/.test(text[idx - 1]!)) return -1;
  return idx;
}

/** 解析行内代码、数学公式、加粗、斜体与安全链接，同时保持精确 Unicode 码点区间。 */
export function parseInlineTokens(text: string, baseCp: number): InlineNode[] {
  const tokens: InlineNode[] = [];
  let i = 0;
  let cp = baseCp;

  while (i < text.length) {
    const ch = text[i]!;

    if (ch === '`') {
      const end = text.indexOf('`', i + 1);
      if (end > i) {
        const inner = text.slice(i + 1, end);
        const rawLen = countCodePoints(text.slice(i, end + 1));
        tokens.push({ type: 'code', text: inner, cpStart: cp, cpEnd: cp + rawLen });
        i = end + 1;
        cp += rawLen;
        continue;
      }
    }

    if (ch === '$' && text[i + 1] === '$') {
      const end = text.indexOf('$$', i + 2);
      if (end > i + 2) {
        const raw = text.slice(i, end + 2);
        const latex = text.slice(i + 2, end).trim();
        const rawLen = countCodePoints(raw);
        if (latex) {
          tokens.push({ type: 'math', latex, raw, cpStart: cp, cpEnd: cp + rawLen });
          i = end + 2;
          cp += rawLen;
          continue;
        }
      }
    }

    if (ch === '\\' && (text[i + 1] === '(' || text[i + 1] === '[')) {
      const closeDelim = text[i + 1] === '(' ? '\\)' : '\\]';
      const end = text.indexOf(closeDelim, i + 2);
      if (end > i + 2) {
        const raw = text.slice(i, end + 2);
        const latex = text.slice(i + 2, end).trim();
        const rawLen = countCodePoints(raw);
        if (latex) {
          tokens.push({ type: 'math', latex, raw, cpStart: cp, cpEnd: cp + rawLen });
          i = end + 2;
          cp += rawLen;
          continue;
        }
      }
    }

    if (ch === '$') {
      const end = findInlineDollarEnd(text, i);
      if (end > i + 1) {
        const raw = text.slice(i, end + 1);
        const latex = text.slice(i + 1, end).trim();
        const rawLen = countCodePoints(raw);
        if (latex) {
          tokens.push({ type: 'math', latex, raw, cpStart: cp, cpEnd: cp + rawLen });
          i = end + 1;
          cp += rawLen;
          continue;
        }
      }
    }

    if (ch === '[') {
      const closeBracket = text.indexOf(']', i + 1);
      if (closeBracket > i + 1 && text[closeBracket + 1] === '(') {
        const closeParen = text.indexOf(')', closeBracket + 2);
        if (closeParen > closeBracket + 2) {
          const href = sanitizeLinkHref(text.slice(closeBracket + 2, closeParen));
          if (href) {
            const label = text.slice(i + 1, closeBracket);
            const rawLen = countCodePoints(text.slice(i, closeParen + 1));
            tokens.push({
              type: 'link',
              href,
              children: parseInlineTokens(label, cp + 1),
              cpStart: cp,
              cpEnd: cp + rawLen,
            });
            i = closeParen + 1;
            cp += rawLen;
            continue;
          }
        }
      }
    }

    if ((ch === '*' && text[i + 1] === '*') || (ch === '_' && text[i + 1] === '_')) {
      const marker = ch + ch;
      const end = matchClosingMarker(text, i + 2, marker);
      if (end > i + 2 && !/\s/.test(text[i + 2]!)) {
        const inner = text.slice(i + 2, end);
        const rawLen = countCodePoints(text.slice(i, end + 2));
        tokens.push({
          type: 'strong',
          children: parseInlineTokens(inner, cp + 2),
          cpStart: cp,
          cpEnd: cp + rawLen,
        });
        i = end + 2;
        cp += rawLen;
        continue;
      }
    }

    if (ch === '*' && text[i + 1] && !/\s/.test(text[i + 1]!)) {
      const end = matchClosingMarker(text, i + 1, '*');
      if (end > i + 1 && text[end + 1] !== '*') {
        const inner = text.slice(i + 1, end);
        const rawLen = countCodePoints(text.slice(i, end + 1));
        tokens.push({
          type: 'em',
          children: parseInlineTokens(inner, cp + 1),
          cpStart: cp,
          cpEnd: cp + rawLen,
        });
        i = end + 1;
        cp += rawLen;
        continue;
      }
    }

    const codePoint = text.codePointAt(i);
    const charStep = codePoint !== undefined && codePoint > 0xffff ? 2 : 1;
    cp = pushTextNode(tokens, text.slice(i, i + charStep), cp);
    i += charStep;
  }

  return tokens;
}

/** 将 Markdown + LaTeX 文档解析为带精确 Unicode 码点半开区间的结构化块列表。 */
export function parseStructuredDocument(content: string): DocumentBlock[] {
  if (!content) return [];
  const lines = splitLinesWithOffsets(content);
  const blocks: DocumentBlock[] = [];
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx]!;
    if (!line.text.trim()) {
      idx += 1;
      continue;
    }

    const fenceMatch = FENCE_OPEN_RE.exec(line.text);
    if (fenceMatch) {
      const marker = fenceMatch[1]!;
      const language = (fenceMatch[2] ?? '').trim().split(/\s+/)[0] ?? '';
      let endIdx = idx + 1;
      while (endIdx < lines.length && !isClosingFence(lines[endIdx]!.text, marker[0]!, marker.length)) {
        endIdx += 1;
      }
      const codeLines = lines.slice(idx + 1, endIdx);
      const hasContent = codeLines.length > 0;
      const codeCpStart = hasContent ? codeLines[0]!.cpStart : line.nextCp;
      const codeCpEnd = hasContent ? codeLines[codeLines.length - 1]!.cpEnd : codeCpStart;
      const code = hasContent
        ? content.slice(codeLines[0]!.utf16Start, codeLines[codeLines.length - 1]!.utf16End)
        : '';
      const closeCpEnd = endIdx < lines.length ? lines[endIdx]!.cpEnd : codeCpEnd;
      blocks.push({
        type: 'code',
        language,
        code,
        cpStart: line.cpStart,
        cpEnd: closeCpEnd,
        codeCpStart,
        codeCpEnd,
      });
      idx = endIdx < lines.length ? endIdx + 1 : endIdx;
      continue;
    }

    const mathResult = findBlockMath(lines, idx);
    if (mathResult) {
      blocks.push(mathResult.block);
      idx = mathResult.nextIdx;
      continue;
    }

    const headingMatch = HEADING_RE.exec(line.text);
    if (headingMatch) {
      const level = headingMatch[1]!.length as 1 | 2 | 3 | 4 | 5 | 6;
      const headingText = headingMatch[2]!.trim();
      const rawOffset = line.text.indexOf(headingText, headingMatch[1]!.length);
      const textCpStart = line.cpStart + countCodePoints(line.text.slice(0, Math.max(0, rawOffset)));
      blocks.push({
        type: 'heading',
        level,
        text: headingText,
        inlines: parseInlineTokens(headingText, textCpStart),
        cpStart: line.cpStart,
        cpEnd: line.cpEnd,
        textCpStart,
      });
      idx += 1;
      continue;
    }

    if (HR_RE.test(line.text)) {
      blocks.push({ type: 'hr', cpStart: line.cpStart, cpEnd: line.cpEnd });
      idx += 1;
      continue;
    }

    if (BLOCKQUOTE_RE.test(line.text)) {
      const qLines: TextLineSpan[] = [];
      let endIdx = idx;
      while (endIdx < lines.length && BLOCKQUOTE_RE.test(lines[endIdx]!.text)) {
        const cur = lines[endIdx]!;
        const prefixMatch = BLOCKQUOTE_RE.exec(cur.text);
        const prefixLen = prefixMatch ? prefixMatch[0].length : 0;
        const innerText = cur.text.slice(prefixLen);
        const textCpStart = cur.cpStart + countCodePoints(cur.text.slice(0, prefixLen));
        qLines.push({
          text: innerText,
          inlines: parseInlineTokens(innerText, textCpStart),
          cpStart: cur.cpStart,
          cpEnd: cur.cpEnd,
          textCpStart,
        });
        endIdx += 1;
      }
      blocks.push({
        type: 'blockquote',
        lines: qLines,
        cpStart: qLines[0]!.cpStart,
        cpEnd: qLines[qLines.length - 1]!.cpEnd,
      });
      idx = endIdx;
      continue;
    }

    if (isTableStart(lines, idx)) {
      const headers = buildTableRowCells(line);
      const alignments = parseTableAlignments(lines[idx + 1]!.text);
      const rows: TableCellNode[][] = [];
      let endIdx = idx + 2;
      while (endIdx < lines.length && lines[endIdx]!.text.trim() && lines[endIdx]!.text.includes('|')) {
        rows.push(buildTableRowCells(lines[endIdx]!));
        endIdx += 1;
      }
      blocks.push({
        type: 'table',
        headers,
        alignments,
        rows,
        cpStart: line.cpStart,
        cpEnd: lines[endIdx - 1]!.cpEnd,
      });
      idx = endIdx;
      continue;
    }

    const ulMatch = UL_ITEM_RE.exec(line.text);
    const olMatch = OL_ITEM_RE.exec(line.text);
    if (ulMatch || olMatch) {
      const ordered = Boolean(olMatch);
      const start = olMatch ? Number.parseInt(olMatch[1]!, 10) : 1;
      const items: TextLineSpan[] = [];
      let endIdx = idx;
      while (endIdx < lines.length) {
        const cur = lines[endIdx]!;
        const match = ordered ? OL_ITEM_RE.exec(cur.text) : UL_ITEM_RE.exec(cur.text);
        if (!match) break;
        const innerText = ordered ? match[2]! : match[1]!;
        const textPos = cur.text.lastIndexOf(innerText);
        const textCpStart = cur.cpStart + countCodePoints(cur.text.slice(0, Math.max(0, textPos)));
        items.push({
          text: innerText,
          inlines: parseInlineTokens(innerText, textCpStart),
          cpStart: cur.cpStart,
          cpEnd: cur.cpEnd,
          textCpStart,
        });
        endIdx += 1;
      }
      blocks.push({
        type: 'list',
        ordered,
        start: Number.isFinite(start) ? start : 1,
        items,
        cpStart: items[0]!.cpStart,
        cpEnd: items[items.length - 1]!.cpEnd,
      });
      idx = endIdx;
      continue;
    }

    let endIdx = idx + 1;
    while (endIdx < lines.length && !isBlockStarter(lines, endIdx)) {
      endIdx += 1;
    }
    const lastLine = lines[endIdx - 1]!;
    const rawPara = content.slice(line.utf16Start, lastLine.utf16End);
    blocks.push({
      type: 'paragraph',
      text: rawPara,
      inlines: parseInlineTokens(rawPara, line.cpStart),
      cpStart: line.cpStart,
      cpEnd: lastLine.cpEnd,
    });
    idx = endIdx;
  }

  return blocks;
}

/** 按 Unicode 码点区间切分文本片段的高亮重叠部分。 */
export function computeInlineHighlightSlices(
  text: string,
  segmentCpStart: number,
  highlight: CodePointSpan | null | undefined,
): HighlightSlice[] {
  if (!text) return [];
  if (!highlight || highlight.end <= highlight.start) {
    return [{ text, highlighted: false }];
  }
  const cpLen = countCodePoints(text);
  const segEnd = segmentCpStart + cpLen;
  const ovStart = Math.max(segmentCpStart, highlight.start);
  const ovEnd = Math.min(segEnd, highlight.end);
  if (ovEnd <= ovStart) {
    return [{ text, highlighted: false }];
  }
  const cps = Array.from(text);
  const relStart = ovStart - segmentCpStart;
  const relEnd = ovEnd - segmentCpStart;
  const slices: HighlightSlice[] = [];
  if (relStart > 0) slices.push({ text: cps.slice(0, relStart).join(''), highlighted: false });
  slices.push({ text: cps.slice(relStart, relEnd).join(''), highlighted: true });
  if (relEnd < cps.length) slices.push({ text: cps.slice(relEnd).join(''), highlighted: false });
  return slices;
}

function humanizeLatexText(raw: string): string {
  let out = raw;
  for (let pass = 0; pass < 3; pass += 1) {
    for (const [re, replacement] of LATEX_SYMBOL_MAP) {
      out = out.replace(re, replacement);
    }
  }
  return out
    .replace(/\\([a-zA-Z]+)/g, '$1')
    .replace(/[{}]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/** 将资料库列表摘要与命中片段清洗为可读纯文本，剥离 Markdown 标记与原始/截断 LaTeX 定界符。 */
export function formatPlainExcerptSummary(raw: string): string {
  if (!raw) return '';
  let text = raw.replace(/\r\n?/g, '\n');
  text = text.replace(/```[a-zA-Z0-9_+-]*\s*/g, ' ');
  text = text.replace(/~~~[a-zA-Z0-9_+-]*\s*/g, ' ');
  text = text.replace(/\$\$([\s\S]*?)\$\$/g, (_, inner: string) => ` ${humanizeLatexText(inner)} `);
  text = text.replace(/\\\[([\s\S]*?)\\\]/g, (_, inner: string) => ` ${humanizeLatexText(inner)} `);
  text = text.replace(/\\\(([\s\S]*?)\\\)/g, (_, inner: string) => ` ${humanizeLatexText(inner)} `);
  // 处理后端 160 字预览截断导致的未闭合尾部 `$$...`
  text = text.replace(/\$\$([\s\S]*)$/, (_, tail: string) => ` ${humanizeLatexText(tail)} `);
  text = text.replace(/(?<!\$)\$(?!\s)((?:\\\$|[^$\n。！？])+?)(?<!\s)\$(?!\d)/g, (full, inner: string) =>
    /^\d+(?:[.,]\d+)?$/.test(inner.trim()) || /\s\$/.test(inner) ? full : humanizeLatexText(inner),
  );
  text = text.replace(/\[([^\]]+)\]\((?:https?:|mailto:|#)[^)]+\)/gi, '$1');
  text = text.replace(/`([^`]+)`/g, '$1');
  text = text.replace(/\*\*([^*]+)\*\*/g, '$1');
  text = text.replace(/__([^_]+)__/g, '$1');
  text = text.replace(/(^|\s)#{1,6}\s+/g, '$1');
  text = text.replace(/(^|\n)[ \t]*>[ \t]?/g, '$1');
  text = text.replace(/(^|\n)[ \t]*[-*+][ \t]+/g, '$1');
  return text.replace(/\s+/g, ' ').trim();
}

/** 将检索分块按文档顺序映射到首个重叠的渲染块索引，避免拆分代码块或公式块。 */
export function resolveChunkAnchors(
  blocks: readonly DocumentBlock[],
  chunks: readonly ReferenceChunkMeta[],
  baseCpOffset = 0,
): {
  byBlockIndex: Map<number, ReferenceChunkAnchor[]>;
  unmatched: ReferenceChunkAnchor[];
} {
  const byBlockIndex = new Map<number, ReferenceChunkAnchor[]>();
  const unmatched: ReferenceChunkAnchor[] = [];

  for (const chunk of chunks) {
    if (chunk.char_end <= chunk.char_start) continue;
    const anchor: ReferenceChunkAnchor = {
      chunkId: chunk.chunk_id,
      chunkIndex: chunk.chunk_index,
      heading: chunk.heading,
      start: chunk.char_start,
      end: chunk.char_end,
      hasLatex: LATEX_SIGNAL_RE.test(chunk.chunk_text),
    };
    const matchIdx = blocks.findIndex((b) => {
      const bStart = b.cpStart + baseCpOffset;
      const bEnd = b.cpEnd + baseCpOffset;
      return bEnd > anchor.start && bStart < anchor.end;
    });
    if (matchIdx >= 0) {
      const list = byBlockIndex.get(matchIdx) ?? [];
      list.push(anchor);
      byBlockIndex.set(matchIdx, list);
    } else {
      unmatched.push(anchor);
    }
  }

  return { byBlockIndex, unmatched };
}

/** 按 Unicode 码点半开区间安全截取引用块或公式块原文，确保 `Array.from(content).slice(start, end).join('') === quote`。 */
export function buildSafeChunkSlice(
  fullContent: string,
  rawStart: number,
  rawEnd: number,
  maxCodePoints = 400,
): { quote: string; start: number; end: number } | null {
  if (!fullContent || rawEnd <= rawStart) return null;
  const cps = Array.from(fullContent);
  const start = Math.max(0, Math.min(rawStart, cps.length));
  const end = Math.max(start, Math.min(rawEnd, cps.length, start + maxCodePoints));
  if (end <= start) return null;
  const quote = cps.slice(start, end).join('');
  if (!quote.trim()) return null;
  return { quote, start, end };
}
