import {
  collectProtectedAncestorIds,
  findNearestExactEvidenceSpan,
  findWsCollapsedEvidenceSpan,
  getTrackedBodyQuote,
  isDiaryBodyEvidence,
  isEvidenceQuoteSupported,
  isNonBodyOriginNode,
  markBodyAncestorCleared,
  sanitizeNonBodyEvidence,
  stripEdgeEmojiDecorators,
} from '../thinking/prune.ts';
import {
  codePointToUtf16Offset,
  verifyCodePointEvidence,
  type EvidenceSpan,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../thinking/types.ts';

export const CELL_SEPARATOR = '\n\n';
export const EDITOR_VIEW_MODE_STORAGE_KEY = 'pensieve-editor-view-mode-v1';
export const EDITOR_SYNC_MODE_STORAGE_KEY = 'pensieve-editor-sync-mode-v1';
export const CELL_LAYOUT_HISTORY_STORAGE_PREFIX = 'pensieve-cell-layout-history-v1:';
export const CELL_OWNER_MAP_STORAGE_PREFIX = 'pensieve-cell-owners-v1:';
const MAX_CELL_LAYOUT_SNAPSHOTS = 48;
const MAX_CELL_LAYOUT_BODY_CHARS = 120_000;
const MAX_CELL_OWNER_ENTRIES = 2000;

export type EditorViewMode = 'cells' | 'full';
export type EditorSyncMode = 'auto' | 'manual';

export interface ThinkingCell {
  id: string;
  text: string;
}

export interface ThinkingCellSpan {
  id: string;
  index: number;
  text: string;
  /** UTF-16 半开区间 [utf16Start, utf16End) */
  utf16Start: number;
  utf16End: number;
  /** Unicode Code Point 半开区间 [cpStart, cpEnd) */
  cpStart: number;
  cpEnd: number;
}

export interface CellGraphPruneResult {
  graph: ThinkingGraphState;
  removedNodeIds: string[];
  changed: boolean;
  nextOwnerMap: Map<string, string>;
}

export interface GhostCellInsertionPlan {
  mode: 'existing' | 'fill-empty' | 'append';
  cellId: string;
  cells: ThinkingCell[];
  focusUtf16Offset: number;
  utf16LineStart: number;
  utf16LineEnd: number;
  insertedStartInCell: number;
  insertedEndInCell: number;
}

const LEGACY_TEMPLATE_RE = /(?:^|\n)[ \t]*【(?:开头|状态|内容)】/;

let fallbackCellSeq = 0;

export function createThinkingCell(text = '', id?: string): ThinkingCell {
  if (id && id.trim()) {
    return { id: id.trim(), text };
  }
  fallbackCellSeq += 1;
  const rand = Math.random().toString(36).slice(2, 6);
  return {
    id: `cell_${Date.now().toString(36)}_${fallbackCellSeq.toString(36)}_${rand}`,
    text,
  };
}

export function serializeCells(cells: readonly ThinkingCell[]): string {
  if (cells.length === 0) return '';
  return cells.map((cell) => cell.text).join(CELL_SEPARATOR);
}

/**
 * 将历史连续正文无损拆分为思考格数组（确保 serializeCells(result) === body 字节级守恒）：
 * - 空正文返回一个空白格；
 * - 含旧版【开头/状态/内容】模板头的日记保持单格，避免拆碎模板；
 * - 其余自由多段正文按 `\n\n(?![\n])` 拆分为多格（遇到 3 个以上连续换行时将多余换行留在上一格末尾）。
 */
export function splitBodyIntoCells(body: string): ThinkingCell[] {
  if (!body) {
    return [createThinkingCell('')];
  }
  if (LEGACY_TEMPLATE_RE.test(body)) {
    return [createThinkingCell(body)];
  }
  const parts: string[] = [];
  let start = 0;
  let idx = 0;
  while (idx < body.length - 1) {
    if (body.charCodeAt(idx) === 10 && body.charCodeAt(idx + 1) === 10) {
      if (idx + 2 < body.length && body.charCodeAt(idx + 2) === 10) {
        idx += 1;
        continue;
      }
      parts.push(body.slice(start, idx));
      idx += 2;
      start = idx;
      continue;
    }
    idx += 1;
  }
  parts.push(body.slice(start));
  if (parts.length === 0) {
    return [createThinkingCell('')];
  }
  return parts.map((text) => createThinkingCell(text));
}

function isValidCachedCells(raw: unknown): raw is ThinkingCell[] {
  if (!Array.isArray(raw) || raw.length === 0) return false;
  const seen = new Set<string>();
  for (const item of raw) {
    if (!item || typeof item !== 'object') return false;
    const candidate = item as { id?: unknown; text?: unknown };
    if (typeof candidate.id !== 'string' || !candidate.id.trim()) return false;
    if (typeof candidate.text !== 'string') return false;
    if (seen.has(candidate.id)) return false;
    seen.add(candidate.id);
  }
  return true;
}

/** 仅当缓存的 cells 与当前 body 严格无损相等时复用；失配且提供 fallbackScopeKey 时自动回查里程碑快照。 */
export function restoreCellsForBody(
  body: string,
  cached?: unknown,
  fallbackScopeKey?: string,
): ThinkingCell[] {
  if (isValidCachedCells(cached) && serializeCells(cached) === body) {
    return cached.map((cell) => ({ id: cell.id, text: cell.text }));
  }
  if (fallbackScopeKey) {
    const historyMatch = lookupCellLayoutSnapshot(fallbackScopeKey, body);
    if (historyMatch) {
      return historyMatch;
    }
  }
  return splitBodyIntoCells(body);
}

interface CompactCellLayoutEntry {
  totalLen: number;
  hash: number;
  lengths: number[];
  ids: string[];
}

function fnv1a32(text: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

function isValidCompactEntry(raw: unknown): raw is CompactCellLayoutEntry {
  if (!raw || typeof raw !== 'object') return false;
  const cand = raw as {
    totalLen?: unknown;
    hash?: unknown;
    lengths?: unknown;
    ids?: unknown;
  };
  if (typeof cand.totalLen !== 'number' || cand.totalLen <= 0) return false;
  if (typeof cand.hash !== 'number' || !Number.isInteger(cand.hash) || cand.hash < 0) return false;
  if (!Array.isArray(cand.lengths) || !Array.isArray(cand.ids)) return false;
  if (cand.lengths.length === 0 || cand.lengths.length !== cand.ids.length) return false;
  const seen = new Set<string>();
  for (let i = 0; i < cand.lengths.length; i += 1) {
    const len = cand.lengths[i];
    const id = cand.ids[i];
    if (typeof len !== 'number' || !Number.isInteger(len) || len < 0) return false;
    if (typeof id !== 'string' || !id.trim() || seen.has(id)) return false;
    seen.add(id);
  }
  return true;
}

function readCompactLayoutEntries(scopeKey: string): CompactCellLayoutEntry[] {
  if (!scopeKey) return [];
  try {
    const raw = localStorage.getItem(`${CELL_LAYOUT_HISTORY_STORAGE_PREFIX}${scopeKey}`);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(isValidCompactEntry);
  } catch {
    return [];
  }
}

function reconstructCellsFromCompact(
  body: string,
  entry: CompactCellLayoutEntry,
  bodyHash: number,
): ThinkingCell[] | null {
  if (body.length !== entry.totalLen || bodyHash !== entry.hash) return null;
  const out: ThinkingCell[] = [];
  let cursor = 0;
  for (let i = 0; i < entry.lengths.length; i += 1) {
    const segLen = entry.lengths[i]!;
    if (cursor + segLen > body.length) return null;
    if (i > 0) {
      if (body.slice(cursor - CELL_SEPARATOR.length, cursor) !== CELL_SEPARATOR) {
        return null;
      }
    }
    out.push({
      id: entry.ids[i]!,
      text: body.slice(cursor, cursor + segLen),
    });
    cursor += segLen + (i < entry.lengths.length - 1 ? CELL_SEPARATOR.length : 0);
  }
  if (cursor !== body.length) return null;
  return out;
}

/**
 * 记录某篇日记/画板在里程碑快照下的紧凑思考格切分索引（仅存 32 位哈希、每格 UTF-16 长度与 ID，零明文副本开销），
 * 供清空重置、跨页恢复或时间轴回退时无损还原空白夹心格与格内多空行。
 */
export function rememberCellLayoutSnapshot(
  scopeKey: string,
  body: string,
  cells: readonly ThinkingCell[],
  maxEntries = MAX_CELL_LAYOUT_SNAPSHOTS,
): void {
  if (!scopeKey || !body || body.length > MAX_CELL_LAYOUT_BODY_CHARS || cells.length === 0) {
    return;
  }
  if (serializeCells(cells) !== body) {
    return;
  }
  const nextEntry: CompactCellLayoutEntry = {
    totalLen: body.length,
    hash: fnv1a32(body),
    lengths: cells.map((c) => c.text.length),
    ids: cells.map((c) => c.id),
  };
  try {
    const existing = readCompactLayoutEntries(scopeKey).filter(
      (e) =>
        !(
          e.totalLen === nextEntry.totalLen &&
          e.hash === nextEntry.hash &&
          e.lengths.length === nextEntry.lengths.length &&
          e.lengths.every((len, idx) => len === nextEntry.lengths[idx])
        ),
    );
    const limit = Math.max(1, maxEntries);
    const next = [...existing, nextEntry].slice(-limit);
    localStorage.setItem(`${CELL_LAYOUT_HISTORY_STORAGE_PREFIX}${scopeKey}`, JSON.stringify(next));
  } catch {
    // localStorage 受限或配额已满时安全降级
  }
}

/** 按正文快照匹配并精确重构思考格数组。 */
export function lookupCellLayoutSnapshot(
  scopeKey: string,
  body: string,
): ThinkingCell[] | undefined {
  if (!scopeKey || !body) return undefined;
  const entries = readCompactLayoutEntries(scopeKey);
  if (entries.length === 0) return undefined;
  const bodyHash = fnv1a32(body);
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const restored = reconstructCellsFromCompact(body, entries[i]!, bodyHash);
    if (restored && serializeCells(restored) === body) {
      return restored;
    }
  }
  return undefined;
}

/** 从 localStorage 恢复指定日记/画板的无证据卡片思考格归属映射（跨切页与刷新保留归属）。 */
export function readStoredCellOwnerMap(scopeKey: string | null | undefined): Map<string, string> {
  const map = new Map<string, string>();
  if (!scopeKey) return map;
  try {
    const raw = localStorage.getItem(`${CELL_OWNER_MAP_STORAGE_PREFIX}${scopeKey}`);
    if (!raw) return map;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return map;
    for (const [nodeId, cellId] of Object.entries(parsed)) {
      if (
        typeof nodeId === 'string' &&
        nodeId.trim() &&
        typeof cellId === 'string' &&
        cellId.trim()
      ) {
        map.set(nodeId, cellId);
      }
    }
  } catch {
    // localStorage 受限或内容损坏时安全回退空映射
  }
  return map;
}

/** 将指定日记/画板的无证据卡片思考格归属映射持久化到 localStorage（空映射时自动删除条目）。 */
export function writeStoredCellOwnerMap(
  scopeKey: string | null | undefined,
  ownerMap: ReadonlyMap<string, string>,
): void {
  if (!scopeKey) return;
  const storageKey = `${CELL_OWNER_MAP_STORAGE_PREFIX}${scopeKey}`;
  try {
    if (ownerMap.size === 0) {
      localStorage.removeItem(storageKey);
      return;
    }
    const entries = Array.from(ownerMap.entries()).slice(-MAX_CELL_OWNER_ENTRIES);
    const payload: Record<string, string> = {};
    for (const [nodeId, cellId] of entries) {
      if (nodeId.trim() && cellId.trim()) {
        payload[nodeId] = cellId;
      }
    }
    if (Object.keys(payload).length === 0) {
      localStorage.removeItem(storageKey);
      return;
    }
    localStorage.setItem(storageKey, JSON.stringify(payload));
  } catch {
    // localStorage 受限或配额已满时安全降级
  }
}

/** 过滤掉已不在当前图谱中的节点归属项，无变化时返回 null。 */
export function pruneCellOwnerMapForNodes(
  ownerMap: ReadonlyMap<string, string>,
  aliveNodeIds: ReadonlySet<string>,
): Map<string, string> | null {
  let changed = false;
  const next = new Map<string, string>();
  for (const [nodeId, cellId] of ownerMap.entries()) {
    if (aliveNodeIds.has(nodeId)) {
      next.set(nodeId, cellId);
    } else {
      changed = true;
    }
  }
  return changed ? next : null;
}

/** 计算字符串 Unicode Code Point 长度（与后端 Python `len(str)` 口径一致）。 */
export function countCodePoints(text: string): number {
  let cp = 0;
  let idx = 0;
  const len = text.length;
  while (idx < len) {
    const code = text.codePointAt(idx);
    idx += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  return cp;
}

/** 计算所有思考格在拼接全文中的 UTF-16 与 Unicode Code Point 半开区间。 */
export function computeCellSpans(cells: readonly ThinkingCell[]): ThinkingCellSpan[] {
  const spans: ThinkingCellSpan[] = [];
  let utf16Cursor = 0;
  let cpCursor = 0;
  for (let i = 0; i < cells.length; i += 1) {
    const cell = cells[i]!;
    const utf16Len = cell.text.length;
    const cpLen = countCodePoints(cell.text);
    spans.push({
      id: cell.id,
      index: i,
      text: cell.text,
      utf16Start: utf16Cursor,
      utf16End: utf16Cursor + utf16Len,
      cpStart: cpCursor,
      cpEnd: cpCursor + cpLen,
    });
    utf16Cursor += utf16Len;
    cpCursor += cpLen;
    if (i < cells.length - 1) {
      utf16Cursor += CELL_SEPARATOR.length;
      cpCursor += CELL_SEPARATOR.length;
    }
  }
  return spans;
}

/** 按全局 UTF-16 偏移二分定位所属思考格（落入分隔符空隙时吸附到上一格末尾，O(log C)）。 */
export function findCellSpanForUtf16Offset(
  spans: readonly ThinkingCellSpan[],
  utf16Offset: number,
): ThinkingCellSpan | null {
  if (spans.length === 0) return null;
  const clamped = Math.max(0, utf16Offset);
  let lo = 0;
  let hi = spans.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    const span = spans[mid]!;
    if (clamped < span.utf16Start) {
      hi = mid - 1;
    } else if (clamped > span.utf16End) {
      lo = mid + 1;
    } else {
      return span;
    }
  }
  if (hi >= 0) {
    return spans[hi] ?? null;
  }
  return spans[0] ?? null;
}

/**
 * 若本次正文变动精确落在某一个思考格内（或首次输入仅单个非空思考格），返回该思考格 ID；
 * 多格同时变更或纯空白/换行变动时返回 null。
 */
export function resolveSingleEditedCellId(
  prevBody: string,
  nextBody: string,
  spans: readonly ThinkingCellSpan[],
): string | null {
  if (!nextBody || spans.length === 0) return null;
  if (!prevBody) {
    const nonEmpty = spans.filter((s) => s.text.trim().length > 0);
    return nonEmpty.length === 1 ? nonEmpty[0]!.id : null;
  }
  if (prevBody === nextBody) return null;

  let uStart = 0;
  const limit = Math.min(prevBody.length, nextBody.length);
  while (uStart < limit && prevBody.charCodeAt(uStart) === nextBody.charCodeAt(uStart)) {
    uStart += 1;
  }
  if (uStart > 0) {
    const prevLead = prevBody.charCodeAt(uStart - 1);
    if (prevLead >= 0xd800 && prevLead <= 0xdbff) {
      uStart -= 1;
    }
  }

  let uEndPrev = prevBody.length;
  let uEndNext = nextBody.length;
  while (
    uEndPrev > uStart &&
    uEndNext > uStart &&
    prevBody.charCodeAt(uEndPrev - 1) === nextBody.charCodeAt(uEndNext - 1)
  ) {
    uEndPrev -= 1;
    uEndNext -= 1;
  }
  if (uEndNext < nextBody.length) {
    const trail = nextBody.charCodeAt(uEndNext);
    if (trail >= 0xdc00 && trail <= 0xdfff) {
      uEndPrev += 1;
      uEndNext += 1;
    }
  }

  const nextMid = nextBody.slice(uStart, uEndNext);
  if (!nextMid.trim()) {
    return null;
  }

  let editStart = uStart;
  while (editStart < uEndNext && /\s/u.test(nextBody[editStart] ?? '')) {
    editStart += 1;
  }
  let editEnd = uEndNext;
  while (editEnd > editStart && /\s/u.test(nextBody[editEnd - 1] ?? '')) {
    editEnd -= 1;
  }
  if (editEnd <= editStart) {
    return null;
  }

  const startSpan = findCellSpanForUtf16Offset(spans, editStart);
  const endSpan = findCellSpanForUtf16Offset(spans, editEnd - 1);
  if (startSpan && endSpan && startSpan.id === endSpan.id) {
    return startSpan.id;
  }
  return null;
}

/**
 * 依据正文前后真实 diff 区间推断本轮触发生成的思考格 ID（避免用户在防抖或流式期间切换光标导致归属错挂）。
 * 仅当存在非空白字符变化且变动区间完全落入单个思考格时返回该格 ID，否则安全回退 fallbackCellId。
 */
export function resolveEditedCellId(
  prevBody: string,
  nextBody: string,
  spans: readonly ThinkingCellSpan[],
  fallbackCellId: string | null,
): string | null {
  if (!prevBody || prevBody === nextBody) return fallbackCellId;
  return resolveSingleEditedCellId(prevBody, nextBody, spans) ?? fallbackCellId;
}

function isSpanCompatibleWithEvidence(
  span: ThinkingCellSpan,
  evidence: EvidenceSpan,
): boolean {
  if (!evidence.quote) return true;
  if (verifyEvidenceWithinCellSpan(span, evidence.start, evidence.end, evidence.quote)) {
    return true;
  }
  if (span.text.includes(evidence.quote)) {
    return true;
  }
  if (isEvidenceQuoteSupported(span.text, evidence.quote)) {
    return true;
  }
  // 跨格引用（包含 \n\n）允许归属至完整被包含在引文内的非空思考格切片
  if (
    evidence.quote.includes(CELL_SEPARATOR) &&
    span.text.trim().length >= 2 &&
    evidence.quote.includes(span.text.trim())
  ) {
    return true;
  }
  return false;
}

function fallbackSpanForEvidenceQuote(
  spans: readonly ThinkingCellSpan[],
  quote: string,
): ThinkingCellSpan | null {
  if (!quote) return null;
  const exactMatches = spans.filter((s) => s.text.includes(quote));
  if (exactMatches.length === 1) return exactMatches[0]!;
  if (exactMatches.length > 1) return null;
  const supportedMatches = spans.filter((s) => isEvidenceQuoteSupported(s.text, quote));
  return supportedMatches.length === 1 ? supportedMatches[0]! : null;
}

/** 判断某正文节点证据切片最匹配哪个思考格（优先 O(log C) 二分定位并校验引文支撑，杜绝陈旧偏移误挂无关格）。 */
function findBestSpanForEvidence(
  spans: readonly ThinkingCellSpan[],
  evidence: EvidenceSpan,
): ThinkingCellSpan | null {
  if (evidence.source_type === 'inbox_doc' || spans.length === 0) {
    return null;
  }
  let lo = 0;
  let hi = spans.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    const span = spans[mid]!;
    if (evidence.start < span.cpStart) {
      hi = mid - 1;
    } else if (evidence.start > span.cpEnd) {
      lo = mid + 1;
    } else {
      if (evidence.end <= span.cpEnd && span.cpEnd > span.cpStart) {
        if (isSpanCompatibleWithEvidence(span, evidence)) {
          return span;
        }
        return fallbackSpanForEvidenceQuote(spans, evidence.quote);
      }
      break;
    }
  }

  let bestSpan: ThinkingCellSpan | null = null;
  let bestOverlap = 0;
  const scanStart = Math.max(0, hi - 1);
  for (let i = scanStart; i < spans.length; i += 1) {
    const span = spans[i]!;
    if (span.cpStart > evidence.end && bestSpan) break;
    const overlapStart = Math.max(evidence.start, span.cpStart);
    const overlapEnd = Math.min(evidence.end, span.cpEnd);
    const overlap = overlapEnd - overlapStart;
    if (overlap > bestOverlap) {
      bestOverlap = overlap;
      bestSpan = span;
    }
  }
  if (bestSpan) {
    if (isSpanCompatibleWithEvidence(bestSpan, evidence)) {
      return bestSpan;
    }
    return fallbackSpanForEvidenceQuote(spans, evidence.quote);
  }
  for (let i = scanStart; i < spans.length; i += 1) {
    const span = spans[i]!;
    if (evidence.start >= span.cpStart && evidence.start <= span.cpEnd) {
      if (isSpanCompatibleWithEvidence(span, evidence)) {
        return span;
      }
      return fallbackSpanForEvidenceQuote(spans, evidence.quote);
    }
    if (span.cpStart > evidence.start) break;
  }
  return fallbackSpanForEvidenceQuote(spans, evidence.quote);
}

const LABEL_GENERIC_FILLER_BIGRAMS = new Set([
  '今天',
  '今日',
  '当前',
  '进行',
  '一个',
  '相关',
  '内容',
  '主要',
  '情况',
  '方面',
  '问题',
]);
const LABEL_ASCII_TOKEN_RE = /[a-z0-9]{2,}/g;
const LABEL_CJK_RUN_RE = /[\u4e00-\u9fff]+/g;

function normalizeForLabelMatch(text: string): string {
  return text.toLowerCase().replace(/[\s\p{P}\p{S}_]+/gu, '');
}

function extractLabelMatchTokens(label: string): { tokens: string[]; compactLen: number } {
  const lowered = label.toLowerCase();
  const seen = new Set<string>();
  const tokens: string[] = [];
  for (const match of lowered.matchAll(LABEL_ASCII_TOKEN_RE)) {
    const tok = match[0];
    if (!seen.has(tok)) {
      seen.add(tok);
      tokens.push(tok);
    }
  }
  for (const match of lowered.matchAll(LABEL_CJK_RUN_RE)) {
    const run = match[0];
    if (run.length < 2) continue;
    for (let i = 0; i < run.length - 1; i += 1) {
      const bg = run.slice(i, i + 2);
      if (LABEL_GENERIC_FILLER_BIGRAMS.has(bg) || seen.has(bg)) continue;
      seen.add(bg);
      tokens.push(bg);
    }
  }
  const compactLen = normalizeForLabelMatch(label).length;
  return { tokens, compactLen };
}

interface LabelMatchResult {
  span: ThinkingCellSpan;
  hits: number;
  exactSub: boolean;
}

function matchBestSpanForLabel(
  spans: readonly ThinkingCellSpan[],
  label: string,
): LabelMatchResult | null {
  if (spans.length < 2) return null;
  const normLabel = normalizeForLabelMatch(label);
  if (!normLabel) return null;
  const { tokens, compactLen } = extractLabelMatchTokens(label);
  const compactLabel = label.toLowerCase().replace(/\s+/g, '');

  let bestSpan: ThinkingCellSpan | null = null;
  let bestHits = 0;
  let bestExactSub = false;
  let bestScore = 0;
  let secondQualifiedScore = 0;

  for (const span of spans) {
    if (!span.text.trim()) continue;
    const normSeg = normalizeForLabelMatch(span.text);
    if (!normSeg) continue;
    let hits = 0;
    let coverage = 0;
    let exactSub = false;

    if (normLabel.length >= 4 && normSeg.includes(normLabel)) {
      exactSub = true;
      hits = Math.max(2, Math.floor(normLabel.length / 2));
      coverage = 1;
    } else if (tokens.length > 0 && compactLen > 0) {
      const segLower = span.text.toLowerCase();
      const matched = new Array<boolean>(compactLabel.length).fill(false);
      for (const tok of tokens) {
        if (segLower.includes(tok) || normSeg.includes(tok)) {
          hits += 1;
          let pos = compactLabel.indexOf(tok);
          while (pos >= 0) {
            for (let k = pos; k < Math.min(matched.length, pos + tok.length); k += 1) {
              matched[k] = true;
            }
            pos = compactLabel.indexOf(tok, pos + 1);
          }
        }
      }
      let covered = 0;
      for (let i = 0; i < compactLabel.length; i += 1) {
        if (matched[i] && /[\p{L}\p{N}]/u.test(compactLabel[i]!)) {
          covered += 1;
        }
      }
      coverage = covered / compactLen;
    }

    const qualifies = exactSub || (hits >= 2 && coverage >= 0.4);
    if (!qualifies) continue;
    const score = (exactSub ? 10 : 0) + hits;
    if (score > bestScore) {
      secondQualifiedScore = bestScore;
      bestScore = score;
      bestSpan = span;
      bestHits = hits;
      bestExactSub = exactSub;
    } else if (score > secondQualifiedScore) {
      secondQualifiedScore = score;
    }
  }

  if (!bestSpan) return null;
  if (secondQualifiedScore > 0 && bestScore < secondQualifiedScore + 2) return null;
  return { span: bestSpan, hits: bestHits, exactSub: bestExactSub };
}

function findBestSpanForLabel(
  spans: readonly ThinkingCellSpan[],
  label: string,
): ThinkingCellSpan | null {
  return matchBestSpanForLabel(spans, label)?.span ?? null;
}

/**
 * 收集已承载任意正文卡片的思考格 ID（包含有 evidence 的卡片、持有 directOwner 的卡片，
 * 以及缺 directOwner 但可由词法唯一命中的卡片），防止词法回退从已有卡片的思考格误夺新生归属。
 */
function collectOccupiedCellIds(
  nodes: Iterable<ThinkingNode>,
  spans: readonly ThinkingCellSpan[],
  cellOwnerMap: ReadonlyMap<string, string>,
  aliveCellIds: ReadonlySet<string>,
): Set<string> {
  const occupied = new Set<string>();
  if (spans.length === 0) return occupied;
  for (const n of nodes) {
    if (isNonBodyOriginNode(n) || n.kind === 'ghost_question') continue;
    if (n.evidence && n.evidence.source_type !== 'inbox_doc') {
      const hit = findBestSpanForEvidence(spans, n.evidence);
      if (hit) {
        occupied.add(hit.id);
        continue;
      }
    }
    const directOwner = cellOwnerMap.get(n.id);
    if (directOwner && aliveCellIds.has(directOwner)) {
      occupied.add(directOwner);
      continue;
    }
    const labelHit = findBestSpanForLabel(spans, n.label);
    if (labelHit) {
      occupied.add(labelHit.id);
    }
  }
  return occupied;
}

/**
 * 解析某语义卡片归属的思考格 ID：
 * 1. 非正文来源卡片（node_input / reference / ai_diverged / source / candidate）返回 null；
 * 2. 有正文 evidence 切片且非 ghost_question 时按区间落点确定归属；
 * 3. 多格文档中缺 evidence 的正文卡片若无 directOwner 且词法唯一显著命中某非空格，则归属该格；
 *    仅当目标格尚无任何归属卡片且具备强词法匹配（exactSub 或 hits >= 3）时才修正旧版 stale ownerMap；
 * 4. 其次读取会话持久化的 cellOwnerMap（覆盖无 quote 归纳卡与逐字重复格）；
 * 5. 最后沿 parent_id 向上继承祖先归属（覆盖附属 ghost_question 与派生子卡）。
 */
export function resolveNodeCellId(
  node: ThinkingNode,
  spans: readonly ThinkingCellSpan[],
  nodesById: ReadonlyMap<string, ThinkingNode>,
  cellOwnerMap: ReadonlyMap<string, string>,
  precomputedAliveCellIds?: ReadonlySet<string>,
  precomputedOccupiedCellIds?: ReadonlySet<string>,
): string | null {
  if (spans.length === 0 || isNonBodyOriginNode(node)) return null;
  const aliveCellIds = precomputedAliveCellIds ?? new Set(spans.map((s) => s.id));

  if (node.kind !== 'ghost_question' && node.evidence && node.evidence.source_type !== 'inbox_doc') {
    const hit = findBestSpanForEvidence(spans, node.evidence);
    if (hit) return hit.id;
  }

  const directOwner = cellOwnerMap.get(node.id);
  const hasDirectOwner = Boolean(directOwner && aliveCellIds.has(directOwner));

  if (node.kind !== 'ghost_question' && (!node.evidence || node.evidence.source_type !== 'inbox_doc')) {
    const labelMatch = matchBestSpanForLabel(spans, node.label);
    if (!hasDirectOwner && labelMatch) {
      return labelMatch.span.id;
    }
    if (
      hasDirectOwner &&
      labelMatch &&
      labelMatch.span.id !== directOwner &&
      (labelMatch.exactSub || labelMatch.hits >= 3)
    ) {
      const occupiedCellIds =
        precomputedOccupiedCellIds ??
        collectOccupiedCellIds(nodesById.values(), spans, cellOwnerMap, aliveCellIds);
      if (!occupiedCellIds.has(labelMatch.span.id)) {
        return labelMatch.span.id;
      }
    }
  }

  if (hasDirectOwner && directOwner) {
    return directOwner;
  }

  let cursor = node.parent_id;
  const guard = new Set<string>([node.id]);
  while (cursor && !guard.has(cursor)) {
    guard.add(cursor);
    const ancestor = nodesById.get(cursor);
    if (!ancestor || isNonBodyOriginNode(ancestor)) return null;
    if (ancestor.kind !== 'ghost_question' && ancestor.evidence && ancestor.evidence.source_type !== 'inbox_doc') {
      const hit = findBestSpanForEvidence(spans, ancestor.evidence);
      if (hit) return hit.id;
    }
    const ancOwner = cellOwnerMap.get(ancestor.id);
    if (ancOwner && aliveCellIds.has(ancOwner)) {
      return ancOwner;
    }
    cursor = ancestor.parent_id;
  }

  return null;
}

/** 汇总每个思考格当前归属的正文语义卡片数量与明细（供左轨徽章与双向高亮使用）。 */
export function buildCellNodeIndex(
  graph: ThinkingGraphState,
  spans: readonly ThinkingCellSpan[],
  cellOwnerMap: ReadonlyMap<string, string>,
): {
  nodeIdsByCellId: Map<string, string[]>;
  cellIdByNodeId: Map<string, string>;
} {
  const nodeIdsByCellId = new Map<string, string[]>();
  const cellIdByNodeId = new Map<string, string>();
  const aliveCellIds = new Set<string>();
  for (const span of spans) {
    nodeIdsByCellId.set(span.id, []);
    aliveCellIds.add(span.id);
  }
  if (graph.nodes.length === 0 || spans.length === 0) {
    return { nodeIdsByCellId, cellIdByNodeId };
  }
  const nodesById = new Map(graph.nodes.map((n) => [n.id, n]));
  const occupiedCellIds = collectOccupiedCellIds(graph.nodes, spans, cellOwnerMap, aliveCellIds);
  for (const node of graph.nodes) {
    const cid = resolveNodeCellId(node, spans, nodesById, cellOwnerMap, aliveCellIds, occupiedCellIds);
    if (!cid) continue;
    cellIdByNodeId.set(node.id, cid);
    const bucket = nodeIdsByCellId.get(cid);
    if (bucket) bucket.push(node.id);
  }
  return { nodeIdsByCellId, cellIdByNodeId };
}

/** 在局部思考格文本内按局部 Code Point 区间高速校验 evidence.quote（避免从全文下标 0 线性扫描数万字）。 */
function verifyEvidenceWithinCellSpan(
  span: ThinkingCellSpan,
  globalStart: number,
  globalEnd: number,
  quote: string,
): boolean {
  if (globalStart < span.cpStart || globalEnd > span.cpEnd || globalEnd <= globalStart) {
    return false;
  }
  const localEv: EvidenceSpan = {
    start: globalStart - span.cpStart,
    end: globalEnd - span.cpStart,
    quote,
  };
  return verifyCodePointEvidence(span.text, localEv) !== null;
}

/** 在指定思考格对应的区间内优先使用局部码点重锚 evidence.quote（含首尾装饰 Emoji 剥离与空白折行），局部未命中才回退全文；彻底失配时返回 undefined 清除过期切片。 */
function reanchorEvidenceInRange(
  nextBody: string,
  evidence: EvidenceSpan,
  preferredSpan: ThinkingCellSpan | null,
): EvidenceSpan | undefined {
  if (evidence.source_type === 'inbox_doc' || evidence.source_type === 'node_note') {
    return evidence;
  }
  if (
    preferredSpan &&
    verifyEvidenceWithinCellSpan(preferredSpan, evidence.start, evidence.end, evidence.quote)
  ) {
    return evidence;
  }
  const { quote } = evidence;
  if (!quote) return undefined;

  const searchInSpan = (needle: string): EvidenceSpan | undefined => {
    if (!preferredSpan) return undefined;
    const localHint = evidence.start - preferredSpan.cpStart;
    const hit =
      findNearestExactEvidenceSpan(preferredSpan.text, needle, localHint) ??
      findWsCollapsedEvidenceSpan(preferredSpan.text, needle, localHint);
    if (!hit) return undefined;
    return {
      ...evidence,
      start: preferredSpan.cpStart + hit.start,
      end: preferredSpan.cpStart + hit.end,
      quote: hit.quote,
    };
  };

  const localHit = searchInSpan(quote);
  if (localHit) return localHit;

  const core = stripEdgeEmojiDecorators(quote);
  if (core) {
    const localCoreHit = searchInSpan(core);
    if (localCoreHit) return localCoreHit;
  }

  if (verifyCodePointEvidence(nextBody, evidence) !== null) {
    return evidence;
  }

  const globalHit =
    findNearestExactEvidenceSpan(nextBody, quote, evidence.start) ??
    findWsCollapsedEvidenceSpan(nextBody, quote, evidence.start);
  if (globalHit) {
    return { ...evidence, ...globalHit };
  }
  if (core) {
    const globalCoreHit =
      findNearestExactEvidenceSpan(nextBody, core, evidence.start) ??
      findWsCollapsedEvidenceSpan(nextBody, core, evidence.start);
    if (globalCoreHit) {
      return { ...evidence, ...globalCoreHit };
    }
  }
  return undefined;
}

/** 将平移后的 Code Point 偏移优先在目标格局部文本内校验，失配时安全回退重锚或清除过期切片。 */
function shiftOrReanchorEvidence(
  nextBody: string,
  evidence: EvidenceSpan,
  deltaCp: number,
  preferredNextSpan: ThinkingCellSpan | null,
): EvidenceSpan | undefined {
  if (evidence.source_type === 'inbox_doc' || evidence.source_type === 'node_note') {
    return evidence;
  }
  if (deltaCp === 0) {
    return reanchorEvidenceInRange(nextBody, evidence, preferredNextSpan);
  }
  const shiftedStart = evidence.start + deltaCp;
  const shiftedEnd = evidence.end + deltaCp;
  if (shiftedStart >= 0 && shiftedEnd > shiftedStart) {
    if (
      preferredNextSpan &&
      verifyEvidenceWithinCellSpan(preferredNextSpan, shiftedStart, shiftedEnd, evidence.quote)
    ) {
      return {
        ...evidence,
        start: shiftedStart,
        end: shiftedEnd,
      };
    }
    const candidate: EvidenceSpan = {
      ...evidence,
      start: shiftedStart,
      end: shiftedEnd,
    };
    if (!preferredNextSpan && verifyCodePointEvidence(nextBody, candidate) !== null) {
      return candidate;
    }
    if (
      preferredNextSpan &&
      (shiftedStart < preferredNextSpan.cpStart || shiftedEnd > preferredNextSpan.cpEnd) &&
      verifyCodePointEvidence(nextBody, candidate) !== null
    ) {
      return candidate;
    }
  }
  return reanchorEvidenceInRange(nextBody, evidence, preferredNextSpan);
}

/**
 * 普通格内打字/增减字数时，按前序格长度变化 Δcp 实时平移后续思考格卡片的证据偏移，
 * 保证上方格增删几字时，下方所有思考格与右侧卡片的双向高亮始终精准对齐。
 */
export function shiftGraphEvidenceForCellEdit(params: {
  graph: ThinkingGraphState;
  prevSpans: readonly ThinkingCellSpan[];
  nextSpans: readonly ThinkingCellSpan[];
  nextBody: string;
  cellOwnerMap: ReadonlyMap<string, string>;
}): {
  graph: ThinkingGraphState;
  changed: boolean;
  nextOwnerMap: Map<string, string>;
  ownerMapChanged: boolean;
} {
  const { graph, prevSpans, nextSpans, nextBody, cellOwnerMap } = params;
  const nextOwnerMap = new Map(cellOwnerMap);
  if (graph.nodes.length === 0 || prevSpans.length === 0 || nextSpans.length === 0) {
    return { graph, changed: false, nextOwnerMap, ownerMapChanged: false };
  }
  const prevById = new Map<string, ThinkingCellSpan>();
  const prevAliveIds = new Set<string>();
  for (const s of prevSpans) {
    prevById.set(s.id, s);
    prevAliveIds.add(s.id);
  }
  const nextById = new Map(nextSpans.map((s) => [s.id, s]));
  const nodesById = new Map(graph.nodes.map((n) => [n.id, n]));

  let changed = false;
  let ownerMapChanged = false;
  const nextNodes = graph.nodes.map((node) => {
    if (!isDiaryBodyEvidence(node.evidence)) {
      return node;
    }
    if (isNonBodyOriginNode(node)) {
      const nextEv = shiftOrReanchorEvidence(nextBody, node.evidence, 0, null);
      if (!nextEv) {
        return node;
      }
      if (
        nextEv.start !== node.evidence.start ||
        nextEv.end !== node.evidence.end ||
        nextEv.quote !== node.evidence.quote
      ) {
        changed = true;
        return { ...node, evidence: nextEv };
      }
      return node;
    }
    const cid = resolveNodeCellId(node, prevSpans, nodesById, cellOwnerMap, prevAliveIds);
    if (!cid) return node;
    const prevSpan = prevById.get(cid);
    const nextSpan = nextById.get(cid);
    if (!prevSpan || !nextSpan) return node;
    const deltaCp = nextSpan.cpStart - prevSpan.cpStart;
    if (deltaCp === 0 && prevSpan.text === nextSpan.text) {
      return node;
    }
    const nextEv = shiftOrReanchorEvidence(nextBody, node.evidence, deltaCp, nextSpan);
    if (!nextEv) {
      changed = true;
      // 保留丢失 evidence 节点的原归属思考格，防止其凭词法重叠静默飘移到其他已有卡片的思考格。
      if (nextOwnerMap.get(node.id) !== cid) {
        nextOwnerMap.set(node.id, cid);
        ownerMapChanged = true;
      }
      const { evidence: _removed, ...rest } = node;
      return rest;
    }
    if (
      nextEv.start !== node.evidence.start ||
      nextEv.end !== node.evidence.end ||
      nextEv.quote !== node.evidence.quote
    ) {
      changed = true;
      return { ...node, evidence: nextEv };
    }
    return node;
  });

  return changed || ownerMapChanged
    ? { graph: changed ? { nodes: nextNodes, edges: graph.edges } : graph, changed, nextOwnerMap, ownerMapChanged }
    : { graph, changed: false, nextOwnerMap, ownerMapChanged: false };
}

/**
 * 思考格确定性剪枝与偏移平移（0ms 响应）：
 * - `clear` / `delete`：直接整组移除归属目标格的所有 body 节点与悬空附属盲点，
 *   绝不触碰非正文来源节点（node_input / reference / ai_diverged / source / candidate）及其他格卡片；
 * - `replace`：仅核对归属目标格的 body 节点是否仍被该格新文本支撑，不误伤其他思考格；
 * - 对排在目标格之后的存活卡片按 Δcp 精确平移证据区间。
 */
export function pruneGraphForCellChange(params: {
  graph: ThinkingGraphState;
  prevSpans: readonly ThinkingCellSpan[];
  nextSpans: readonly ThinkingCellSpan[];
  nextBody: string;
  changedCellId: string;
  action: 'clear' | 'delete' | 'replace';
  cellOwnerMap: ReadonlyMap<string, string>;
}): CellGraphPruneResult {
  const { graph, prevSpans, nextSpans, nextBody, changedCellId, action, cellOwnerMap } = params;
  const nextOwnerMap = new Map(cellOwnerMap);
  const targetPrevSpan = prevSpans.find((s) => s.id === changedCellId) ?? null;

  if (!targetPrevSpan || graph.nodes.length === 0) {
    return { graph, removedNodeIds: [], changed: false, nextOwnerMap };
  }

  const prevById = new Map(prevSpans.map((s) => [s.id, s]));
  const nextById = new Map(nextSpans.map((s) => [s.id, s]));
  const targetNextSpan = nextById.get(changedCellId) ?? null;
  const nodesById = new Map(graph.nodes.map((n) => [n.id, n]));
  const incomingById = new Map<string, Set<string>>();
  for (const edge of graph.edges) {
    if (!nodesById.has(edge.from) || !nodesById.has(edge.to) || edge.from === edge.to) {
      continue;
    }
    let set = incomingById.get(edge.to);
    if (!set) {
      set = new Set<string>();
      incomingById.set(edge.to, set);
    }
    set.add(edge.from);
  }

  const removedIds = new Set<string>();
  const { cellIdByNodeId } = buildCellNodeIndex(graph, prevSpans, cellOwnerMap);

  // Pass 1：按格归属精准选出待删 body 节点
  for (const node of graph.nodes) {
    if (isNonBodyOriginNode(node)) continue;
    const ownerCellId = cellIdByNodeId.get(node.id);
    if (ownerCellId !== changedCellId) continue;

    // 防止因陈旧 offset 误归属而误删其他未改动思考格中的原句卡片（逐字重复格因 targetPrevSpan 仍含 quote，不受影响）
    const nodeQuote = getTrackedBodyQuote(node);
    if (
      node.kind !== 'ghost_question' &&
      nodeQuote &&
      !isEvidenceQuoteSupported(targetPrevSpan.text, nodeQuote) &&
      nextSpans.some((s) => s.id !== changedCellId && s.text.includes(nodeQuote))
    ) {
      continue;
    }

    if (action === 'clear' || action === 'delete') {
      removedIds.add(node.id);
      continue;
    }

    // replace 模式：仅校验目标格内的正文卡片是否仍被新格文本支撑
    if (node.kind === 'ghost_question') {
      continue;
    }
    const nextCellText = targetNextSpan?.text ?? '';
    if (!nextCellText.trim()) {
      removedIds.add(node.id);
    } else if (nodeQuote && !isEvidenceQuoteSupported(nextCellText, nodeQuote)) {
      removedIds.add(node.id);
    }
  }

  // 清格时先挽救承接非文献源受保护子节点的最小结构祖先，防止 Pass 2 级联误删挂在保留祖先下的其他格盲点卡
  const preservedAncestorIds =
    action === 'clear' && removedIds.size > 0
      ? collectProtectedAncestorIds(graph, removedIds)
      : new Set<string>();
  for (const aid of preservedAncestorIds) {
    removedIds.delete(aid);
  }

  // Pass 2：级联清理父节点已移除且自身无独立原文证据支撑的悬空 body 子节点 / 盲点卡
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (removedIds.has(node.id) || isNonBodyOriginNode(node)) continue;
      const hasIndependentEvidence =
        node.kind !== 'ghost_question' && Boolean(getTrackedBodyQuote(node));
      const directOwner = cellOwnerMap.get(node.id);
      const resolvedOwner = cellIdByNodeId.get(node.id);
      const ownedBySurvivingOtherCell =
        node.kind !== 'ghost_question' &&
        Boolean(
          (directOwner &&
            directOwner !== changedCellId &&
            nextById.get(directOwner)?.text.trim()) ||
            (resolvedOwner &&
              resolvedOwner !== changedCellId &&
              nextById.get(resolvedOwner)?.text.trim()),
        );
      if (hasIndependentEvidence || ownedBySurvivingOtherCell) continue;
      const parentRemoved = Boolean(node.parent_id && removedIds.has(node.parent_id));
      const incoming = incomingById.get(node.id);
      const allIncomingRemoved =
        !node.parent_id &&
        Boolean(incoming && incoming.size > 0) &&
        Array.from(incoming ?? []).every((src) => removedIds.has(src));
      if (parentRemoved || allIncomingRemoved) {
        removedIds.add(node.id);
        expanded = true;
      }
    }
  }

  let ownerMapChanged = false;
  for (const rid of removedIds) {
    nextOwnerMap.delete(rid);
  }
  for (const aid of preservedAncestorIds) {
    if (nextOwnerMap.delete(aid)) {
      ownerMapChanged = true;
    }
  }

  const findSurvivingAncestor = (startParentId: string | null): string | null => {
    let cursor = startParentId;
    const guard = new Set<string>();
    while (cursor && !guard.has(cursor)) {
      guard.add(cursor);
      if (!removedIds.has(cursor) && nodesById.has(cursor)) {
        return cursor;
      }
      cursor = nodesById.get(cursor)?.parent_id ?? null;
    }
    return null;
  };

  // 计算目标格之后各格的统一偏移量（删除格时使用首个后续格的位移差）
  let afterDeltaCp = 0;
  if (action === 'clear' || action === 'replace') {
    afterDeltaCp =
      (targetNextSpan ? targetNextSpan.cpEnd - targetNextSpan.cpStart : 0) -
      (targetPrevSpan.cpEnd - targetPrevSpan.cpStart);
  } else if (action === 'delete') {
    const nextAfterPrev = prevSpans[targetPrevSpan.index + 1];
    if (nextAfterPrev) {
      const matchedAfter = nextById.get(nextAfterPrev.id);
      afterDeltaCp = matchedAfter ? matchedAfter.cpStart - nextAfterPrev.cpStart : 0;
    }
  }

  let anyNodeMutated = removedIds.size > 0 || preservedAncestorIds.size > 0;
  const survivingIds = new Set<string>(
    graph.nodes.filter((n) => !removedIds.has(n.id)).map((n) => n.id),
  );
  const reparentPairs: Array<{ from: string; to: string }> = [];
  const nextNodes: ThinkingNode[] = [];

  for (const node of graph.nodes) {
    if (removedIds.has(node.id)) continue;
    const oldCid = cellIdByNodeId.get(node.id) ?? null;
    const oldSpan = oldCid ? prevById.get(oldCid) ?? null : null;
    const nextSpan = oldCid ? nextById.get(oldCid) ?? null : null;

    let nextParentId = node.parent_id;
    if (nextParentId && removedIds.has(nextParentId)) {
      nextParentId = findSurvivingAncestor(nextParentId);
      anyNodeMutated = true;
      if (nextParentId) {
        reparentPairs.push({ from: nextParentId, to: node.id });
      }
    }

    if (preservedAncestorIds.has(node.id)) {
      const baseNode = nextParentId !== node.parent_id ? { ...node, parent_id: nextParentId } : node;
      nextNodes.push(markBodyAncestorCleared(baseNode));
      anyNodeMutated = true;
      continue;
    }

    if (isNonBodyOriginNode(node)) {
      const baseNode = nextParentId !== node.parent_id ? { ...node, parent_id: nextParentId } : node;
      const sanitized = sanitizeNonBodyEvidence(baseNode, nextBody, survivingIds, nextParentId);
      if (sanitized.changed) {
        anyNodeMutated = true;
      }
      nextNodes.push(sanitized.node);
      continue;
    }

    let nextEv: EvidenceSpan | undefined = node.evidence;
    let nextDetachedQuote: string | undefined = node.detached_evidence_quote;
    if (node.evidence && isDiaryBodyEvidence(node.evidence)) {
      const deltaForNode =
        oldSpan && nextSpan
          ? nextSpan.cpStart - oldSpan.cpStart
          : oldSpan && oldSpan.index > targetPrevSpan.index
            ? afterDeltaCp
            : node.evidence.start >= targetPrevSpan.cpEnd
              ? afterDeltaCp
              : 0;
      nextEv = shiftOrReanchorEvidence(nextBody, node.evidence, deltaForNode, nextSpan);
      if (!nextEv) {
        nextDetachedQuote = node.evidence.quote;
        if (oldCid && nextById.has(oldCid) && nextOwnerMap.get(node.id) !== oldCid) {
          nextOwnerMap.set(node.id, oldCid);
          ownerMapChanged = true;
        }
      } else {
        nextDetachedQuote = undefined;
      }
      if (
        !nextEv ||
        nextEv.start !== node.evidence.start ||
        nextEv.end !== node.evidence.end ||
        nextEv.quote !== node.evidence.quote
      ) {
        anyNodeMutated = true;
      }
    } else if (
      !node.evidence &&
      node.detached_evidence_quote &&
      node.kind !== 'ghost_question'
    ) {
      const recovered = shiftOrReanchorEvidence(
        nextBody,
        { start: 0, end: 0, quote: node.detached_evidence_quote },
        0,
        nextSpan,
      );
      if (recovered) {
        nextEv = recovered;
        nextDetachedQuote = undefined;
        anyNodeMutated = true;
      }
    }

    if (
      nextParentId !== node.parent_id ||
      nextEv !== node.evidence ||
      nextDetachedQuote !== node.detached_evidence_quote
    ) {
      const { evidence: _prevEv, detached_evidence_quote: _prevDetached, ...restNode } = node;
      const updated: ThinkingNode = { ...restNode, parent_id: nextParentId };
      if (nextEv) {
        updated.evidence = nextEv;
      } else if (nextDetachedQuote) {
        updated.detached_evidence_quote = nextDetachedQuote;
      }
      nextNodes.push(updated);
    } else {
      nextNodes.push(node);
    }
  }

  if (!anyNodeMutated && !ownerMapChanged) {
    return { graph, removedNodeIds: [], changed: false, nextOwnerMap };
  }

  const nextEdges: ThinkingEdge[] = graph.edges.filter(
    (edge) =>
      !removedIds.has(edge.from) &&
      !removedIds.has(edge.to) &&
      survivingIds.has(edge.from) &&
      survivingIds.has(edge.to),
  );
  for (const pair of reparentPairs) {
    if (!nextEdges.some((e) => e.from === pair.from && e.to === pair.to)) {
      nextEdges.push({
        id: `e_${pair.from}_${pair.to}`,
        from: pair.from,
        to: pair.to,
        relation: '',
      });
    }
  }

  return {
    graph: { nodes: nextNodes, edges: nextEdges },
    removedNodeIds: Array.from(removedIds),
    changed: true,
    nextOwnerMap,
  };
}

/**
 * 规划虚线盲点卡（ghost_question）点击后的思考格插入：
 * - 若已有某格含该引导前缀，直接复用并定位行尾；
 * - 若末尾格为空，填入末尾格；
 * - 否则在下方自动新建专属回答格。
 */
export function planGhostInsertionInCells(
  cells: readonly ThinkingCell[],
  skeletonPrefix: string,
  existingUtf16LineStart: number,
  existingUtf16LineEnd: number,
): GhostCellInsertionPlan {
  const safeCells = cells.length > 0 ? cells.map((c) => ({ ...c })) : [createThinkingCell('')];
  const spans = computeCellSpans(safeCells);

  if (existingUtf16LineStart >= 0 && existingUtf16LineEnd >= existingUtf16LineStart) {
    const hitSpan = findCellSpanForUtf16Offset(spans, existingUtf16LineStart);
    if (hitSpan) {
      return {
        mode: 'existing',
        cellId: hitSpan.id,
        cells: safeCells,
        focusUtf16Offset: Math.max(0, Math.min(hitSpan.text.length, existingUtf16LineEnd - hitSpan.utf16Start)),
        utf16LineStart: existingUtf16LineStart,
        utf16LineEnd: existingUtf16LineEnd,
        insertedStartInCell: Math.max(0, existingUtf16LineStart - hitSpan.utf16Start),
        insertedEndInCell: Math.max(0, Math.min(hitSpan.text.length, existingUtf16LineEnd - hitSpan.utf16Start)),
      };
    }
  }

  const last = safeCells[safeCells.length - 1]!;
  if (!last.text.trim()) {
    const nextCells = safeCells.map((cell, idx) =>
      idx === safeCells.length - 1 ? { ...cell, text: skeletonPrefix } : cell,
    );
    const nextSpans = computeCellSpans(nextCells);
    const targetSpan = nextSpans[nextSpans.length - 1]!;
    return {
      mode: 'fill-empty',
      cellId: targetSpan.id,
      cells: nextCells,
      focusUtf16Offset: skeletonPrefix.length,
      utf16LineStart: targetSpan.utf16Start,
      utf16LineEnd: targetSpan.utf16Start + skeletonPrefix.length,
      insertedStartInCell: 0,
      insertedEndInCell: skeletonPrefix.length,
    };
  }

  const newCell = createThinkingCell(skeletonPrefix);
  const nextCells = [...safeCells, newCell];
  const nextSpans = computeCellSpans(nextCells);
  const targetSpan = nextSpans[nextSpans.length - 1]!;
  return {
    mode: 'append',
    cellId: newCell.id,
    cells: nextCells,
    focusUtf16Offset: skeletonPrefix.length,
    utf16LineStart: targetSpan.utf16Start,
    utf16LineEnd: targetSpan.utf16Start + skeletonPrefix.length,
    insertedStartInCell: 0,
    insertedEndInCell: skeletonPrefix.length,
  };
}

/** 将全局 Code Point 区间映射到某思考格内的局部 UTF-16 半开区间。 */
export function mapGlobalCpSpanToCellUtf16(
  span: ThinkingCellSpan,
  cpStart: number,
  cpEnd: number,
): { start: number; end: number } | null {
  const overlapStart = Math.max(span.cpStart, cpStart);
  const overlapEnd = Math.min(span.cpEnd, cpEnd);
  if (overlapEnd <= overlapStart) return null;
  const localStart = codePointToUtf16Offset(span.text, overlapStart - span.cpStart);
  const localEnd = codePointToUtf16Offset(span.text, overlapEnd - span.cpStart);
  if (localEnd <= localStart) return null;
  return { start: localStart, end: localEnd };
}

export function readStoredEditorViewMode(): EditorViewMode {
  try {
    const raw = localStorage.getItem(EDITOR_VIEW_MODE_STORAGE_KEY);
    if (raw === 'cells' || raw === 'full') return raw;
  } catch {
    // 存储受限时回退默认思考格视图
  }
  return 'cells';
}

export function saveStoredEditorViewMode(mode: EditorViewMode): void {
  try {
    localStorage.setItem(EDITOR_VIEW_MODE_STORAGE_KEY, mode);
  } catch {
    // 忽略存储异常
  }
}

export function readStoredEditorSyncMode(): EditorSyncMode {
  try {
    const raw = localStorage.getItem(EDITOR_SYNC_MODE_STORAGE_KEY);
    if (raw === 'auto' || raw === 'manual') return raw;
  } catch {
    // 存储受限时回退默认自动伴写
  }
  return 'auto';
}

export function saveStoredEditorSyncMode(mode: EditorSyncMode): void {
  try {
    localStorage.setItem(EDITOR_SYNC_MODE_STORAGE_KEY, mode);
  } catch {
    // 忽略存储异常
  }
}
