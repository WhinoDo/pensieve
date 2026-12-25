import { isEvidenceQuoteSupported, isNonBodyOriginNode } from '../thinking/prune.ts';
import {
  codePointToUtf16Offset,
  utf16OffsetToCodePoint,
  verifyCodePointEvidence,
  type EvidenceSpan,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../thinking/types.ts';

export const CELL_SEPARATOR = '\n\n';
export const EDITOR_VIEW_MODE_STORAGE_KEY = 'pensieve-editor-view-mode-v1';
export const EDITOR_SYNC_MODE_STORAGE_KEY = 'pensieve-editor-sync-mode-v1';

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

/** 仅当缓存的 cells 与当前 body 严格无损相等时复用（保住单格 ID 与格内空行）。 */
export function restoreCellsForBody(
  body: string,
  cached?: unknown,
): ThinkingCell[] {
  if (isValidCachedCells(cached) && serializeCells(cached) === body) {
    return cached.map((cell) => ({ id: cell.id, text: cell.text }));
  }
  return splitBodyIntoCells(body);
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

/** 判断某正文节点证据切片最匹配哪个思考格（优先 O(log C) 二分定位完全包含区间）。 */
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
        return span;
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
  if (bestSpan) return bestSpan;
  for (let i = scanStart; i < spans.length; i += 1) {
    const span = spans[i]!;
    if (evidence.start >= span.cpStart && evidence.start <= span.cpEnd) {
      return span;
    }
    if (span.cpStart > evidence.start) break;
  }
  return null;
}

/**
 * 解析某语义卡片归属的思考格 ID：
 * 1. 非正文来源卡片（node_input / reference / ai_diverged / source / candidate）返回 null；
 * 2. 有正文 evidence 切片且非 ghost_question 时按区间落点确定归属；
 * 3. 其次读取会话内维护的 cellOwnerMap（覆盖无 quote 归纳卡）；
 * 4. 最后沿 parent_id 向上继承祖先归属（覆盖附属 ghost_question 与派生子卡）。
 */
export function resolveNodeCellId(
  node: ThinkingNode,
  spans: readonly ThinkingCellSpan[],
  nodesById: ReadonlyMap<string, ThinkingNode>,
  cellOwnerMap: ReadonlyMap<string, string>,
  precomputedAliveCellIds?: ReadonlySet<string>,
): string | null {
  if (spans.length === 0 || isNonBodyOriginNode(node)) return null;
  const aliveCellIds = precomputedAliveCellIds ?? new Set(spans.map((s) => s.id));

  if (node.kind !== 'ghost_question' && node.evidence && node.evidence.source_type !== 'inbox_doc') {
    const hit = findBestSpanForEvidence(spans, node.evidence);
    if (hit) return hit.id;
  }

  const directOwner = cellOwnerMap.get(node.id);
  if (directOwner && aliveCellIds.has(directOwner)) {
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
  for (const node of graph.nodes) {
    const cid = resolveNodeCellId(node, spans, nodesById, cellOwnerMap, aliveCellIds);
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

/** 在指定思考格对应的区间内优先使用局部码点重锚 evidence.quote，局部未命中才回退全文。 */
function reanchorEvidenceInRange(
  nextBody: string,
  evidence: EvidenceSpan,
  preferredSpan: ThinkingCellSpan | null,
): EvidenceSpan {
  if (evidence.source_type === 'inbox_doc') return evidence;
  if (
    preferredSpan &&
    verifyEvidenceWithinCellSpan(preferredSpan, evidence.start, evidence.end, evidence.quote)
  ) {
    return evidence;
  }
  const { quote } = evidence;
  if (!quote) return evidence;

  if (preferredSpan && preferredSpan.text.length >= quote.length) {
    let localCursor = 0;
    let bestGlobalCpStart = -1;
    let bestDist = Number.POSITIVE_INFINITY;
    while (localCursor <= preferredSpan.text.length - quote.length) {
      const idx = preferredSpan.text.indexOf(quote, localCursor);
      if (idx < 0) break;
      const globalCpStart = preferredSpan.cpStart + utf16OffsetToCodePoint(preferredSpan.text, idx);
      const dist = Math.abs(globalCpStart - evidence.start);
      if (dist < bestDist) {
        bestDist = dist;
        bestGlobalCpStart = globalCpStart;
      }
      localCursor = idx + Math.max(1, quote.length);
    }
    if (bestGlobalCpStart >= 0) {
      return {
        ...evidence,
        start: bestGlobalCpStart,
        end: bestGlobalCpStart + countCodePoints(quote),
        quote,
      };
    }
  }

  if (verifyCodePointEvidence(nextBody, evidence) !== null) {
    return evidence;
  }

  let cursor = 0;
  let bestCpStart = -1;
  let bestDist = Number.POSITIVE_INFINITY;
  while (cursor <= nextBody.length - quote.length) {
    const idx = nextBody.indexOf(quote, cursor);
    if (idx < 0) break;
    const cpStart = utf16OffsetToCodePoint(nextBody, idx);
    const dist = Math.abs(cpStart - evidence.start);
    if (dist < bestDist) {
      bestDist = dist;
      bestCpStart = cpStart;
    }
    cursor = idx + Math.max(1, quote.length);
  }
  if (bestCpStart < 0) return evidence;
  return {
    ...evidence,
    start: bestCpStart,
    end: bestCpStart + countCodePoints(quote),
    quote,
  };
}

/** 将平移后的 Code Point 偏移优先在目标格局部文本内校验，失配时安全回退重锚。 */
function shiftOrReanchorEvidence(
  nextBody: string,
  evidence: EvidenceSpan,
  deltaCp: number,
  preferredNextSpan: ThinkingCellSpan | null,
): EvidenceSpan {
  if (evidence.source_type === 'inbox_doc') return evidence;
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
}): { graph: ThinkingGraphState; changed: boolean } {
  const { graph, prevSpans, nextSpans, nextBody, cellOwnerMap } = params;
  if (graph.nodes.length === 0 || prevSpans.length === 0 || nextSpans.length === 0) {
    return { graph, changed: false };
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
  const nextNodes = graph.nodes.map((node) => {
    if (isNonBodyOriginNode(node) || !node.evidence || node.evidence.source_type === 'inbox_doc') {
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

  return changed ? { graph: { nodes: nextNodes, edges: graph.edges }, changed: true } : { graph, changed: false };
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

    if (action === 'clear' || action === 'delete') {
      removedIds.add(node.id);
      continue;
    }

    // replace 模式：仅校验目标格内的正文卡片是否仍被新格文本支撑
    if (node.kind === 'ghost_question') {
      continue;
    }
    const nextCellText = targetNextSpan?.text ?? '';
    const quote = node.evidence?.quote;
    if (!nextCellText.trim()) {
      removedIds.add(node.id);
    } else if (quote && !isEvidenceQuoteSupported(nextCellText, quote)) {
      removedIds.add(node.id);
    }
  }

  // Pass 2：级联清理父节点已移除且自身无独立原文证据支撑的悬空 body 子节点 / 盲点卡
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (removedIds.has(node.id) || isNonBodyOriginNode(node)) continue;
      const hasIndependentEvidence =
        node.kind !== 'ghost_question' && Boolean(node.evidence?.quote);
      if (hasIndependentEvidence) continue;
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

  for (const rid of removedIds) {
    nextOwnerMap.delete(rid);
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

  let anyNodeMutated = removedIds.size > 0;
  const survivingIds = new Set<string>();
  const reparentPairs: Array<{ from: string; to: string }> = [];
  const nextNodes: ThinkingNode[] = [];

  for (const node of graph.nodes) {
    if (removedIds.has(node.id)) continue;
    survivingIds.add(node.id);
    const oldCid = cellIdByNodeId.get(node.id) ?? null;
    const oldSpan = oldCid ? prevById.get(oldCid) ?? null : null;
    const nextSpan = oldCid ? nextById.get(oldCid) ?? null : null;

    let nextEv = node.evidence;
    if (node.evidence && node.evidence.source_type !== 'inbox_doc' && !isNonBodyOriginNode(node)) {
      const deltaForNode =
        oldSpan && nextSpan
          ? nextSpan.cpStart - oldSpan.cpStart
          : oldSpan && oldSpan.index > targetPrevSpan.index
            ? afterDeltaCp
            : node.evidence.start >= targetPrevSpan.cpEnd
              ? afterDeltaCp
              : 0;
      nextEv = shiftOrReanchorEvidence(nextBody, node.evidence, deltaForNode, nextSpan);
      if (
        nextEv.start !== node.evidence.start ||
        nextEv.end !== node.evidence.end ||
        nextEv.quote !== node.evidence.quote
      ) {
        anyNodeMutated = true;
      }
    }

    let nextParentId = node.parent_id;
    if (nextParentId && removedIds.has(nextParentId)) {
      nextParentId = findSurvivingAncestor(nextParentId);
      anyNodeMutated = true;
      if (nextParentId) {
        reparentPairs.push({ from: nextParentId, to: node.id });
      }
    }

    if (nextParentId !== node.parent_id || nextEv !== node.evidence) {
      const updated: ThinkingNode = { ...node, parent_id: nextParentId };
      if (nextEv) updated.evidence = nextEv;
      nextNodes.push(updated);
    } else {
      nextNodes.push(node);
    }
  }

  if (!anyNodeMutated) {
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
