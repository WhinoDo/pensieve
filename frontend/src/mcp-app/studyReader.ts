import {
  cleanCardTag,
  DEV_STATUS_ORDER,
  normalizeLatexInput,
  type CardKind,
  type DevStatus,
  type ThinkingNode,
} from '../features/thinking/types.ts';
import { parseInlineTokens, type InlineNode } from '../ui/structuredDocument.ts';

export type ReferenceChunkSegment =
  | { type: 'text'; text: string }
  | { type: 'math'; latex: string; displayMode: boolean };

function collectMathTokens(
  nodes: readonly InlineNode[],
  out: Array<Extract<InlineNode, { type: 'math' }>>,
): void {
  for (const node of nodes) {
    if (node.type === 'math') {
      out.push(node);
    } else if (node.type === 'strong' || node.type === 'em' || node.type === 'link') {
      collectMathTokens(node.children, out);
    }
  }
}

/** 复用 structuredDocument.parseInlineTokens 切分精读原文中的行内/块级 LaTeX 公式片段，保留原文字面文本与精确码点区间。 */
export function parseReferenceChunkSegments(text: string): ReferenceChunkSegment[] {
  if (!text) return [];
  const mathTokens: Array<Extract<InlineNode, { type: 'math' }>> = [];
  collectMathTokens(parseInlineTokens(text, 0), mathTokens);
  if (mathTokens.length === 0) {
    return [{ type: 'text', text }];
  }
  const cps = Array.from(text);
  const segments: ReferenceChunkSegment[] = [];
  let cursor = 0;
  for (const token of mathTokens) {
    if (token.cpStart > cursor) {
      segments.push({ type: 'text', text: cps.slice(cursor, token.cpStart).join('') });
    }
    const displayMode = token.raw.startsWith('$$') || token.raw.startsWith('\\[');
    segments.push({ type: 'math', latex: token.latex, displayMode });
    cursor = token.cpEnd;
  }
  if (cursor < cps.length) {
    segments.push({ type: 'text', text: cps.slice(cursor).join('') });
  }
  return segments;
}

export type PluginSearchHitKind = 'card' | 'board' | 'inbox' | 'diary' | 'personal_item';

export interface PluginWorkspaceSearchHit {
  kind: PluginSearchHitKind;
  id: string;
  title: string;
  snippet: string;
  badge: string;
  route?: string;
  board_id?: string | null;
  node_id?: string | null;
  doc_id?: string | null;
  card_kind?: CardKind;
  dev_status?: DevStatus | null;
  latex?: string | null;
  note?: string | null;
  ref_doc_ids?: string[];
}

export interface PluginReferenceOutlineItem {
  level: number;
  heading: string;
  char_start: number;
}

export interface PluginReferenceChunk {
  chunk_id: string;
  chunk_index: number;
  heading: string;
  char_start: number;
  char_end: number;
  chunk_text: string;
}

export interface PluginReferenceDetail {
  doc_id: string;
  title: string;
  content: string;
  source_path: string | null;
  chars: number;
  summary_text: string;
  outline: PluginReferenceOutlineItem[];
  chunks: PluginReferenceChunk[];
}

export type ExcerptStudyKind = 'fact' | 'formula' | 'conclusion' | 'con';

const VALID_KINDS = new Set<CardKind>([
  'issue',
  'conclusion',
  'formula',
  'fact',
  'action',
  'option',
  'pro',
  'con',
  'ghost_question',
  'source',
]);

const VALID_DEV_STATUSES = new Set<string>(DEV_STATUS_ORDER);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function parseWorkspaceSearchHits(payload: Record<string, unknown>): PluginWorkspaceSearchHit[] {
  const rawHits = payload.hits;
  if (!Array.isArray(rawHits)) return [];
  const results: PluginWorkspaceSearchHit[] = [];
  for (const item of rawHits) {
    if (!isRecord(item)) continue;
    const rawKind = typeof item.kind === 'string' ? item.kind : '';
    if (
      rawKind !== 'card' &&
      rawKind !== 'board' &&
      rawKind !== 'inbox' &&
      rawKind !== 'diary' &&
      rawKind !== 'personal_item'
    ) {
      continue;
    }
    const id = typeof item.id === 'string' ? item.id.trim() : '';
    const title = typeof item.title === 'string' ? item.title.trim() : '';
    if (!id || !title) continue;
    const rawCardKind = typeof item.card_kind === 'string' ? item.card_kind : '';
    const cardKind = VALID_KINDS.has(rawCardKind as CardKind) ? (rawCardKind as CardKind) : undefined;
    const rawDev = typeof item.dev_status === 'string' ? item.dev_status : '';
    const devStatus = VALID_DEV_STATUSES.has(rawDev) ? (rawDev as DevStatus) : null;
    const rawRefs = Array.isArray(item.ref_doc_ids)
      ? item.ref_doc_ids.filter((r): r is string => typeof r === 'string' && r.trim().length > 0)
      : [];
    results.push({
      kind: rawKind,
      id,
      title,
      snippet: typeof item.snippet === 'string' ? item.snippet : '',
      badge: typeof item.badge === 'string' && item.badge.trim() ? item.badge : '结果',
      route: typeof item.route === 'string' ? item.route : undefined,
      board_id: typeof item.board_id === 'string' ? item.board_id : null,
      node_id: typeof item.node_id === 'string' ? item.node_id : null,
      doc_id: typeof item.doc_id === 'string' ? item.doc_id : null,
      card_kind: cardKind,
      dev_status: devStatus,
      latex: typeof item.latex === 'string' && item.latex.trim() ? item.latex.trim() : null,
      note: typeof item.note === 'string' && item.note.trim() ? item.note.trim() : null,
      ref_doc_ids: rawRefs,
    });
  }
  return results;
}

export function parsePluginReferenceDetail(payload: Record<string, unknown>): PluginReferenceDetail | null {
  const docId = typeof payload.doc_id === 'string' ? payload.doc_id.trim() : '';
  if (!docId) return null;
  const title = typeof payload.title === 'string' && payload.title.trim() ? payload.title.trim() : '参考文献';
  const content = typeof payload.content === 'string' ? payload.content : '';
  const outline: PluginReferenceOutlineItem[] = [];
  if (Array.isArray(payload.outline)) {
    for (const o of payload.outline) {
      if (!isRecord(o) || typeof o.heading !== 'string' || !o.heading.trim()) continue;
      outline.push({
        level: typeof o.level === 'number' ? o.level : 1,
        heading: o.heading.trim(),
        char_start: typeof o.char_start === 'number' ? o.char_start : 0,
      });
    }
  }
  const chunks: PluginReferenceChunk[] = [];
  if (Array.isArray(payload.chunks)) {
    for (const c of payload.chunks) {
      if (!isRecord(c) || typeof c.chunk_text !== 'string' || !c.chunk_text.trim()) continue;
      chunks.push({
        chunk_id: typeof c.chunk_id === 'string' && c.chunk_id ? c.chunk_id : `chk-${chunks.length}`,
        chunk_index: typeof c.chunk_index === 'number' ? c.chunk_index : chunks.length,
        heading: typeof c.heading === 'string' ? c.heading : '',
        char_start: typeof c.char_start === 'number' ? c.char_start : 0,
        char_end: typeof c.char_end === 'number' ? c.char_end : Array.from(c.chunk_text).length,
        chunk_text: c.chunk_text,
      });
    }
  }
  return {
    doc_id: docId,
    title,
    content,
    source_path: typeof payload.source_path === 'string' ? payload.source_path : null,
    chars: typeof payload.chars === 'number' ? payload.chars : Array.from(content).length,
    summary_text: typeof payload.summary_text === 'string' ? payload.summary_text : '',
    outline,
    chunks,
  };
}

export function filterReferenceChunks(
  detail: PluginReferenceDetail,
  query: string,
  headingFilter: string | null,
): PluginReferenceChunk[] {
  const cleanQ = query.trim().toLowerCase();
  return detail.chunks.filter((chunk) => {
    if (headingFilter && chunk.heading !== headingFilter) return false;
    if (!cleanQ) return true;
    return `${chunk.heading}\n${chunk.chunk_text}`.toLowerCase().includes(cleanQ);
  });
}

function allocateUniqueId(prefix: string, existingIds: ReadonlySet<string>): string {
  const base = `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
  if (!existingIds.has(base)) return base;
  let seq = 2;
  while (existingIds.has(`${base}_${seq}`)) seq += 1;
  return `${base}_${seq}`;
}

/**
 * 将跨画板/跨资料库检索命中的历史卡片或文献转换为虚线待确认候选卡（stage='candidate'）：
 * - 严格隔离外部资料来源（origin='reference', personal_eligible=false），零个人数据集污染；
 * - 保留原卡片的排障进展（dev_status）、公式（latex）、源码锚点（note）与文献挂载（ref_doc_ids）。
 */
export function buildCandidateCardFromSearchHit(
  hit: PluginWorkspaceSearchHit,
  existingIds: ReadonlySet<string>,
  parentNodeId: string | null,
): ThinkingNode {
  const id = allocateUniqueId('recall', existingIds);
  if (hit.kind === 'inbox') {
    const docId = hit.doc_id || hit.id;
    return {
      id,
      kind: 'source',
      tag: '知识召回',
      label: hit.title.slice(0, 220),
      parent_id: parentNodeId,
      origin: 'reference',
      stage: 'candidate',
      personal_eligible: false,
      note: hit.snippet.slice(0, 360) || undefined,
      ref_doc_ids: docId ? [docId] : undefined,
    };
  }

  const resolvedKind: CardKind = hit.card_kind ?? (hit.dev_status === 'pitfall' ? 'con' : 'fact');
  const noteText = (hit.note || hit.snippet || '').trim().slice(0, 360);
  return {
    id,
    kind: resolvedKind,
    tag: cleanCardTag(hit.badge) || '历史召回',
    label: hit.title.slice(0, 220),
    parent_id: parentNodeId,
    origin: 'node_input',
    stage: 'candidate',
    ...(hit.dev_status ? { dev_status: hit.dev_status } : {}),
    ...(hit.latex ? { latex: normalizeLatexInput(hit.latex) || undefined } : {}),
    ...(noteText ? { note: noteText } : {}),
    ...(hit.ref_doc_ids && hit.ref_doc_ids.length > 0 ? { ref_doc_ids: [...hit.ref_doc_ids] } : {}),
  };
}

function extractInlineLatexFromText(text: string): string {
  const displayMatch = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]/.exec(text);
  if (displayMatch) {
    return normalizeLatexInput(displayMatch[1] ?? displayMatch[2] ?? '');
  }
  const inlineMatch = /\$([^$\n]{3,180})\$|\\\(([^\n]{3,180})\\\)/.exec(text);
  if (inlineMatch) {
    return normalizeLatexInput(inlineMatch[1] ?? inlineMatch[2] ?? '');
  }
  if (/\\[a-zA-Z]+\{|[=<>_^{}]/.test(text)) {
    const firstLine = text.split('\n').find((l) => /[=\\]/.test(l)) ?? text;
    return normalizeLatexInput(firstLine.slice(0, 180));
  }
  return '';
}

function summarizeChunkHeadline(chunkText: string, heading: string): string {
  const stripped = chunkText
    .replace(/\$\$[\s\S]*?\$\$/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  const firstSentence = stripped.split(/(?<=[。！？.!?;；])/)[0]?.trim() || stripped;
  const cleanSent = firstSentence.slice(0, 76);
  if (heading && cleanSent && !cleanSent.startsWith(heading.slice(0, 8))) {
    return `${heading.slice(0, 20)}：${cleanSent}`.slice(0, 120);
  }
  return (cleanSent || heading || '文献精读摘录').slice(0, 120);
}

function findCodePointOffset(haystackCps: readonly string[], needleCps: readonly string[], hintStart: number): number {
  if (needleCps.length === 0 || needleCps.length > haystackCps.length) return -1;
  const clampedHint = Math.max(0, Math.min(hintStart, haystackCps.length - needleCps.length));
  if (haystackCps.slice(clampedHint, clampedHint + needleCps.length).join('') === needleCps.join('')) {
    return clampedHint;
  }
  const maxStart = haystackCps.length - needleCps.length;
  const first = needleCps[0];
  outer: for (let i = 0; i <= maxStart; i += 1) {
    if (haystackCps[i] !== first) continue;
    for (let j = 1; j < needleCps.length; j += 1) {
      if (haystackCps[i + j] !== needleCps[j]) continue outer;
    }
    return i;
  }
  return -1;
}

/**
 * 从精读文献分块一键摘录生成新知识语义子卡（支持事实/公式/结论/踩坑边界四类学习卡片）：
 * - 自动按 Unicode 码点半开区间锚定 `evidence`（`source_type: 'inbox_doc'`）；
 * - 严格标记 `origin: 'reference'` 与 `personal_eligible: false`，不静默混入个人日记样本。
 */
export function buildExcerptStudyCardFromChunk(params: {
  detail: PluginReferenceDetail;
  chunk: PluginReferenceChunk;
  targetKind: ExcerptStudyKind;
  parentNodeId: string | null;
  existingIds: ReadonlySet<string>;
}): ThinkingNode {
  const { detail, chunk, targetKind, parentNodeId, existingIds } = params;
  const id = allocateUniqueId('study', existingIds);

  const docCps = Array.from(detail.content);
  const chunkCps = Array.from(chunk.chunk_text);
  const quoteCps = chunkCps.slice(0, Math.min(260, chunkCps.length));
  const quote = quoteCps.join('');

  let cpStart = chunk.char_start;
  let cpEnd = cpStart + quoteCps.length;
  if (
    docCps.length > 0 &&
    (cpStart < 0 || cpEnd > docCps.length || docCps.slice(cpStart, cpEnd).join('') !== quote)
  ) {
    const relocated = findCodePointOffset(docCps, quoteCps, Math.max(0, chunk.char_start));
    if (relocated >= 0) {
      cpStart = relocated;
      cpEnd = relocated + quoteCps.length;
    }
  }

  const kindMeta: Record<ExcerptStudyKind, { tag: string; devStatus?: DevStatus }> = {
    fact: { tag: '文献要点' },
    formula: { tag: '核心公式' },
    conclusion: { tag: '精读结论', devStatus: 'verified' },
    con: { tag: '边界踩坑', devStatus: 'pitfall' },
  };
  const meta = kindMeta[targetKind];
  const extractedLatex = targetKind === 'formula' ? extractInlineLatexFromText(chunk.chunk_text) : '';

  const node: ThinkingNode = {
    id,
    kind: targetKind,
    tag: cleanCardTag(chunk.heading) || meta.tag,
    label: summarizeChunkHeadline(chunk.chunk_text, chunk.heading),
    parent_id: parentNodeId,
    origin: 'reference',
    stage: 'committed',
    personal_eligible: false,
    ref_doc_ids: [detail.doc_id],
    note: `摘自《${detail.title.slice(0, 48)}》${chunk.heading ? ` · ${chunk.heading.slice(0, 32)}` : ''}`.slice(0, 360),
    ...(meta.devStatus ? { dev_status: meta.devStatus } : {}),
    ...(extractedLatex ? { latex: extractedLatex } : {}),
  };

  if (quote.length > 0 && cpEnd > cpStart) {
    node.evidence = {
      start: cpStart,
      end: cpEnd,
      quote,
      source_type: 'inbox_doc',
      source_id: detail.doc_id,
      chunk_id: chunk.chunk_id,
    };
  }
  return node;
}
