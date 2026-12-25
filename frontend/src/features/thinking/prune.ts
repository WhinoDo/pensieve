import {
  EMPTY_GRAPH,
  utf16OffsetToCodePoint,
  verifyCodePointEvidence,
  type EvidenceSpan,
  type PinnedPositionMap,
  type Point2D,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export const TOMBSTONE_TTL_MS = 20_000;
export const MAX_TOMBSTONES = 64;

export interface PruneGraphResult {
  graph: ThinkingGraphState;
  removedNodeIds: string[];
  changed: boolean;
}

export interface TextDeletionDiff {
  /** 是否存在任意正文被删或原地修改（非纯新增） */
  hasRemovalOrEdit: boolean;
  /** 是否达到显著删改阈值（覆括净缩短与原地替换） */
  hasSubstantialRemoval: boolean;
  /** 是否为纯删减（有删除且无新增非空白内容） */
  pureDeletion: boolean;
  /** 净缩短的非空白字符数 */
  netRemovedChars: number;
  /** 实际被删或被替换掉的非空白字符数 */
  removedChars: number;
  /** 实际新增的非空白字符数 */
  addedChars: number;
}

export interface PrunedCascadedNode {
  node: ThinkingNode;
  pinnedPos?: Point2D;
  collapsed?: boolean;
  edges: ThinkingEdge[];
}

export interface PrunedNodeTombstone {
  node: ThinkingNode;
  pinnedPos?: Point2D;
  collapsed?: boolean;
  edges: ThinkingEdge[];
  cascadedNodes: PrunedCascadedNode[];
  /** 剪枝前正文的归一化文本（用于精准识别 Cmd+Z 撤销与剪切挪段） */
  sourceBodyNorm: string;
  /** 是否源自正文清空整批剪枝（Cmd+Z 时可一并恢复无 quote 归纳卡） */
  clearAllBatch: boolean;
  prunedAt: number;
}

export interface RestoreTombstonesResult {
  graph: ThinkingGraphState;
  pinnedPositions: PinnedPositionMap;
  collapsedNodeIds: ReadonlySet<string>;
  restoredNodeIds: string[];
  remainingTombstones: PrunedNodeTombstone[];
  /** 本次恢复是否已完整覆盖正文变化（纯撤销或纯挪段，可跳过后端大模型调用） */
  fullyCovered: boolean;
  changed: boolean;
}

function isUnicodeWhitespaceCodePoint(cp: number): boolean {
  if (cp <= 0x20) {
    return cp === 0x20 || cp === 0x0a || cp === 0x0d || cp === 0x09 || cp === 0x0b || cp === 0x0c;
  }
  return (
    cp === 0x00a0 ||
    cp === 0x1680 ||
    (cp >= 0x2000 && cp <= 0x200a) ||
    cp === 0x2028 ||
    cp === 0x2029 ||
    cp === 0x202f ||
    cp === 0x205f ||
    cp === 0x3000 ||
    cp === 0xfeff
  );
}

/** 统计非空白 Unicode Code Point 长度（零正则副本与零数组分配），避免纯空格/换行抖动误判为删减。 */
export function nonWhitespaceLength(text: string): number {
  if (!text) return 0;
  let count = 0;
  let i = 0;
  const len = text.length;
  while (i < len) {
    const cp = text.codePointAt(i)!;
    if (!isUnicodeWhitespaceCodePoint(cp)) count += 1;
    i += cp > 0xffff ? 2 : 1;
  }
  return count;
}

/** 去除空白与标点符号并转小写，用于抗标点/空格改动的引用片段匹配。 */
export function normalizeForEvidenceMatch(text: string): string {
  if (!text) return '';
  return text.toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, '');
}

/** 轻量 LCS 长度计算（用于估算原地替换中的真实删改字数）。 */
function computeLcsLength(a: readonly string[], b: readonly string[]): number {
  const m = a.length;
  const n = b.length;
  if (m === 0 || n === 0) return 0;
  let prev = new Int32Array(n + 1);
  let curr = new Int32Array(n + 1);
  for (let i = 1; i <= m; i += 1) {
    const ac = a[i - 1];
    curr[0] = 0;
    for (let j = 1; j <= n; j += 1) {
      if (ac === b[j - 1]) {
        curr[j] = (prev[j - 1] ?? 0) + 1;
      } else {
        const up = prev[j] ?? 0;
        const left = curr[j - 1] ?? 0;
        curr[j] = up >= left ? up : left;
      }
    }
    const tmp = prev;
    prev = curr;
    curr = tmp;
  }
  return prev[n] ?? 0;
}

/**
 * 轻量 Diff 删改检测：通过公共前后缀剥离 + LCS/频次差估算真实被删与新增的非空白字符数，
 * 同时覆盖「纯删减」与「选中覆盖改写（删 A 写 B 等长/变长替换）」。
 */
export function detectTextDeletion(prevText: string, currText: string): TextDeletionDiff {
  if (!prevText || prevText === currText) {
    const currLen = !prevText ? nonWhitespaceLength(currText) : 0;
    return {
      hasRemovalOrEdit: false,
      hasSubstantialRemoval: false,
      pureDeletion: false,
      netRemovedChars: 0,
      removedChars: 0,
      addedChars: currLen,
    };
  }
  if (!currText.trim()) {
    const prevLen = nonWhitespaceLength(prevText);
    return {
      hasRemovalOrEdit: prevLen > 0,
      hasSubstantialRemoval: prevLen > 0,
      pureDeletion: prevLen > 0,
      netRemovedChars: prevLen,
      removedChars: prevLen,
      addedChars: 0,
    };
  }

  // 在 UTF-16 整数层直接剥离公共前后缀（回退半个代理对防止切碎 Emoji），避免对数万字全文执行 Array.from 堆分配
  let uStart = 0;
  const uLimit = Math.min(prevText.length, currText.length);
  while (uStart < uLimit && prevText.charCodeAt(uStart) === currText.charCodeAt(uStart)) {
    uStart += 1;
  }
  if (uStart > 0) {
    const prevLead = prevText.charCodeAt(uStart - 1);
    if (prevLead >= 0xd800 && prevLead <= 0xdbff) {
      uStart -= 1;
    }
  }

  let uEndPrev = prevText.length;
  let uEndCurr = currText.length;
  while (
    uEndPrev > uStart &&
    uEndCurr > uStart &&
    prevText.charCodeAt(uEndPrev - 1) === currText.charCodeAt(uEndCurr - 1)
  ) {
    uEndPrev -= 1;
    uEndCurr -= 1;
  }
  if (uEndPrev < prevText.length) {
    const trail = prevText.charCodeAt(uEndPrev);
    if (trail >= 0xdc00 && trail <= 0xdfff) {
      uEndPrev += 1;
      uEndCurr += 1;
    }
  }

  const prevMidNonWs: string[] = [];
  for (const ch of prevText.slice(uStart, uEndPrev)) {
    if (!isUnicodeWhitespaceCodePoint(ch.codePointAt(0)!)) prevMidNonWs.push(ch);
  }
  const currMidNonWs: string[] = [];
  for (const ch of currText.slice(uStart, uEndCurr)) {
    if (!isUnicodeWhitespaceCodePoint(ch.codePointAt(0)!)) currMidNonWs.push(ch);
  }
  const netRemovedChars = Math.max(0, prevMidNonWs.length - currMidNonWs.length);

  if (prevMidNonWs.length === 0) {
    return {
      hasRemovalOrEdit: false,
      hasSubstantialRemoval: false,
      pureDeletion: false,
      netRemovedChars: 0,
      removedChars: 0,
      addedChars: currMidNonWs.length,
    };
  }

  const prevLen = nonWhitespaceLength(prevText);
  if (currMidNonWs.length === 0) {
    const removedChars = prevMidNonWs.length;
    const hasSubstantialRemoval =
      removedChars >= 8 ||
      (prevLen > 0 && removedChars >= 4 && removedChars / prevLen >= 0.15);
    return {
      hasRemovalOrEdit: true,
      hasSubstantialRemoval,
      pureDeletion: true,
      netRemovedChars,
      removedChars,
      addedChars: 0,
    };
  }

  let removedChars: number;
  let addedChars: number;
  if (prevMidNonWs.length * currMidNonWs.length <= 200_000) {
    const lcs = computeLcsLength(prevMidNonWs, currMidNonWs);
    removedChars = prevMidNonWs.length - lcs;
    addedChars = currMidNonWs.length - lcs;
  } else {
    const prevFreq = new Map<string, number>();
    for (const ch of prevMidNonWs) {
      prevFreq.set(ch, (prevFreq.get(ch) ?? 0) + 1);
    }
    let shared = 0;
    for (const ch of currMidNonWs) {
      const remain = prevFreq.get(ch) ?? 0;
      if (remain > 0) {
        shared += 1;
        prevFreq.set(ch, remain - 1);
      }
    }
    removedChars = prevMidNonWs.length - shared;
    addedChars = currMidNonWs.length - shared;
  }

  const hasSubstantialRemoval =
    removedChars >= 8 ||
    (prevLen > 0 && removedChars >= 4 && removedChars / prevLen >= 0.15);

  return {
    hasRemovalOrEdit: removedChars > 0,
    hasSubstantialRemoval,
    pureDeletion: removedChars > 0 && addedChars === 0,
    netRemovedChars,
    removedChars,
    addedChars,
  };
}

/** 判定两段归一化文本是否字符多重集等价（精确覆盖 Cmd+Z 撤销与 Cmd+X → Cmd+V 段落移动）。 */
export function areNormalizedTextsCharEquivalent(normA: string, normB: string): boolean {
  if (!normA || !normB) return false;
  if (normA === normB) return true;
  if (normA.length !== normB.length) return false;
  const counts = new Map<string, number>();
  for (const ch of normA) {
    counts.set(ch, (counts.get(ch) ?? 0) + 1);
  }
  for (const ch of normB) {
    const next = (counts.get(ch) ?? 0) - 1;
    if (next < 0) return false;
    counts.set(ch, next);
  }
  return true;
}

/**
 * 计算模式串 qChars 与文本 tChars 任意子串之间的最小编辑距离（半全局 Levenshtein），
 * 用于区分「改了 1-2 个错字」与「删掉了整句/核心内容」。
 */
function semiGlobalEditDistance(
  qChars: readonly string[],
  tChars: readonly string[],
): number {
  const m = qChars.length;
  const n = tChars.length;
  if (m === 0) return 0;
  if (n === 0) return m;

  let prev = new Int32Array(m + 1);
  let curr = new Int32Array(m + 1);
  for (let i = 0; i <= m; i += 1) {
    prev[i] = i;
  }

  let best = m;
  for (let j = 1; j <= n; j += 1) {
    const tc = tChars[j - 1];
    curr[0] = 0;
    for (let i = 1; i <= m; i += 1) {
      const cost = qChars[i - 1] === tc ? 0 : 1;
      const delCost = (prev[i] ?? m) + 1;
      const insCost = (curr[i - 1] ?? m) + 1;
      const subCost = (prev[i - 1] ?? m) + cost;
      curr[i] = delCost < insCost
        ? (delCost < subCost ? delCost : subCost)
        : (insCost < subCost ? insCost : subCost);
    }
    const rowEnd = curr[m] ?? m;
    if (rowEnd < best) {
      best = rowEnd;
      if (best === 0) return 0;
    }
    const tmp = prev;
    prev = curr;
    curr = tmp;
  }
  return best;
}

/**
 * 判断带 evidence.quote 的卡片是否仍被当前正文支撑：
 * 1. 原文或其去标点空白归一化文本中仍完整包含该引用片段；
 * 2. 或仍完整保留该引用片段的核心连续子串（长度 >= min(8, max(5, ceil(0.5 * L)))）；
 * 3. 或仅存在 1-2 个错字级别的局部编辑（半全局编辑距离 <= maxTypos），防止误删改错字的卡片。
 */
export function isEvidenceQuoteSupported(rawText: string, quote: string): boolean {
  if (!rawText.trim()) return false;
  if (!quote) return true;
  if (rawText.includes(quote)) return true;

  const normText = normalizeForEvidenceMatch(rawText);
  const normQuote = normalizeForEvidenceMatch(quote);
  if (!normText) return false;
  if (!normQuote) return true;
  if (normText.includes(normQuote)) return true;

  const qChars = Array.from(normQuote);
  const qLen = qChars.length;
  // 极短引用（<= 3 字）避免用 2 字通用词跨句误匹配，仅要求归一化子串存在
  if (qLen <= 3) return false;

  // 核心连续子串保留检测：避免通用前缀（如 4 字“备选方案”）跨句误匹配
  if (qLen >= 6) {
    const coreLen = Math.min(8, Math.max(5, Math.ceil(qLen * 0.5)));
    for (let i = 0; i <= qLen - coreLen; i += 1) {
      const slice = qChars.slice(i, i + coreLen).join('');
      if (normText.includes(slice)) {
        return true;
      }
    }
  }

  // 错字容错：4-7 字允许 1 处编辑，8 字及以上允许 2 处编辑
  const maxTypos = qLen <= 7 ? 1 : 2;
  if (qLen <= 80) {
    const tChars = Array.from(normText);
    if (tChars.length <= 12000) {
      return semiGlobalEditDistance(qChars, tChars) <= maxTypos;
    }
  }
  return false;
}

/** 若上游段落删减导致原文引用偏移移动，重新锚定 Unicode Code Point 切片以保持双向定位高亮。 */
function reanchorEvidenceSpan(rawText: string, evidence: EvidenceSpan): EvidenceSpan {
  if (verifyCodePointEvidence(rawText, evidence) !== null) {
    return evidence;
  }
  const { quote } = evidence;
  if (!quote) return evidence;
  let searchFrom = 0;
  let bestCpStart = -1;
  let bestDist = Number.POSITIVE_INFINITY;
  while (searchFrom <= rawText.length - quote.length) {
    const idx = rawText.indexOf(quote, searchFrom);
    if (idx < 0) break;
    const cpStart = utf16OffsetToCodePoint(rawText, idx);
    const dist = Math.abs(cpStart - evidence.start);
    if (dist < bestDist) {
      bestDist = dist;
      bestCpStart = cpStart;
    }
    searchFrom = idx + Math.max(1, quote.length);
  }
  if (bestCpStart < 0) {
    return evidence;
  }
  const quoteCpLen = Array.from(quote).length;
  return {
    ...evidence,
    start: bestCpStart,
    end: bestCpStart + quoteCpLen,
    quote,
  };
}

/** 判断节点是否由非主正文来源产生（节点发散、文献源或文献派生卡），受不变量 #1 保护免被正文剪枝误删。 */
export function isNonBodyOriginNode(node: ThinkingNode): boolean {
  if (node.kind === 'source') return true;
  if (node.stage === 'candidate') return true;
  if (node.origin && node.origin !== 'body') return true;
  if (node.evidence?.source_type === 'inbox_doc') return true;
  return false;
}

/**
 * 本地零延迟剪枝：
 * - 正文清空时清空源自正文的卡片，保留从节点发散或挂载文献生成的独立子树（不变量 #1）；
 * - 部分删除时仅移除源自正文且引用片段及核心子串已完全消失的卡片，级联移除其连线与无独立支撑的悬空子节点；
 * - 对仍被正文支撑的保留节点自动修正偏移，并在父节点被删时平滑重挂到最近存活祖先。
 */
export function pruneGraphForText(
  graph: ThinkingGraphState,
  rawText: string,
): PruneGraphResult {
  if (graph.nodes.length === 0) {
    return { graph, removedNodeIds: [], changed: false };
  }
  if (!rawText.trim()) {
    const protectedNodes = graph.nodes.filter((n) => isNonBodyOriginNode(n));
    if (protectedNodes.length === 0) {
      return {
        graph: EMPTY_GRAPH,
        removedNodeIds: graph.nodes.map((n) => n.id),
        changed: true,
      };
    }
    const keptIds = new Set(protectedNodes.map((n) => n.id));
    const removedIds = graph.nodes.filter((n) => !keptIds.has(n.id)).map((n) => n.id);
    if (removedIds.length === 0) {
      return { graph, removedNodeIds: [], changed: false };
    }
    const nextNodes = protectedNodes.map((n) =>
      n.parent_id && !keptIds.has(n.parent_id) ? { ...n, parent_id: null } : n,
    );
    const nextEdges = graph.edges.filter((e) => keptIds.has(e.from) && keptIds.has(e.to));
    return {
      graph: { nodes: nextNodes, edges: nextEdges },
      removedNodeIds: removedIds,
      changed: true,
    };
  }

  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const incomingById = new Map<string, Set<string>>();
  for (const edge of graph.edges) {
    if (!byId.has(edge.from) || !byId.has(edge.to) || edge.from === edge.to) {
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
  // Pass 1：仅检查源自正文（body）且带正文 evidence.quote 的卡片；非正文来源节点免误删
  for (const node of graph.nodes) {
    if (isNonBodyOriginNode(node)) continue;
    const quote = node.evidence?.quote;
    if (quote && !isEvidenceQuoteSupported(rawText, quote)) {
      removedIds.add(node.id);
    }
  }

  // 若没有任何卡片被移除，仅在偏移漂移时静默重锚 evidence
  if (removedIds.size === 0) {
    let anyReanchored = false;
    const reanchoredNodes = graph.nodes.map((node) => {
      if (!node.evidence) return node;
      const nextEv = reanchorEvidenceSpan(rawText, node.evidence);
      if (nextEv !== node.evidence) {
        anyReanchored = true;
        return { ...node, evidence: nextEv };
      }
      return node;
    });
    return anyReanchored
      ? { graph: { nodes: reanchoredNodes, edges: graph.edges }, removedNodeIds: [], changed: true }
      : { graph, removedNodeIds: [], changed: false };
  }

  // Pass 2：级联清理悬空子节点（父节点已被移除且自身无独立原文证据支撑的节点，如 ghost_question / 派生子节点）
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (removedIds.has(node.id)) continue;
      if (isNonBodyOriginNode(node)) continue;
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

  const findSurvivingAncestor = (startParentId: string | null): string | null => {
    let cursor = startParentId;
    const guard = new Set<string>();
    while (cursor && !guard.has(cursor)) {
      guard.add(cursor);
      if (!removedIds.has(cursor) && byId.has(cursor)) {
        return cursor;
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
    return null;
  };

  const survivingIds = new Set<string>();
  const reparentPairs: Array<{ from: string; to: string }> = [];
  const nextNodes: ThinkingNode[] = [];
  for (const node of graph.nodes) {
    if (removedIds.has(node.id)) continue;
    survivingIds.add(node.id);
    const nextEvidence = node.evidence
      ? reanchorEvidenceSpan(rawText, node.evidence)
      : undefined;
    let nextParentId = node.parent_id;
    if (nextParentId && removedIds.has(nextParentId)) {
      nextParentId = findSurvivingAncestor(nextParentId);
      if (nextParentId) {
        reparentPairs.push({ from: nextParentId, to: node.id });
      }
    }
    const updated: ThinkingNode = {
      ...node,
      parent_id: nextParentId,
    };
    if (nextEvidence) {
      updated.evidence = nextEvidence;
    }
    nextNodes.push(updated);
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
  };
}

/**
 * 将本地剪枝刚移除的 body 节点及其坐标/连线/级联悬空子节点写入 20 秒内存墓碑，
 * 以便用户 Cmd+Z 撤销或剪切粘贴挪段时原 ID、原坐标无缝复活。
 */
export function capturePrunedTombstones(params: {
  existing: readonly PrunedNodeTombstone[];
  prevGraph: ThinkingGraphState;
  prevPinned: PinnedPositionMap;
  prevCollapsed: ReadonlySet<string>;
  removedNodeIds: readonly string[];
  prevBody: string;
  clearAllBatch: boolean;
  nowMs?: number;
}): PrunedNodeTombstone[] {
  const nowMs = params.nowMs ?? Date.now();
  const activeExisting = params.existing.filter(
    (entry) => nowMs - entry.prunedAt <= TOMBSTONE_TTL_MS,
  );
  if (params.removedNodeIds.length === 0) {
    return activeExisting;
  }

  const removedSet = new Set(params.removedNodeIds);
  const byId = new Map<string, ThinkingNode>(params.prevGraph.nodes.map((n) => [n.id, n]));
  const sourceBodyNorm = normalizeForEvidenceMatch(params.prevBody);

  const primaryIds = new Set<string>();
  const cascadedByPrimary = new Map<string, ThinkingNode[]>();

  for (const id of params.removedNodeIds) {
    const node = byId.get(id);
    if (!node) continue;
    const isPrimary =
      node.kind !== 'ghost_question' &&
      (Boolean(node.evidence?.quote) || params.clearAllBatch);
    if (isPrimary) {
      primaryIds.add(id);
    }
  }

  // 把随父节点级联清理的悬空子节点（如 ghost_question）挂载到最近被移除的主条目上
  const findRemovedPrimaryAncestor = (startParentId: string | null): string | null => {
    let cursor = startParentId;
    const seen = new Set<string>();
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      if (primaryIds.has(cursor)) return cursor;
      if (!removedSet.has(cursor)) return null;
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
    return null;
  };

  for (const id of params.removedNodeIds) {
    if (primaryIds.has(id)) continue;
    const node = byId.get(id);
    if (!node) continue;
    const owner = findRemovedPrimaryAncestor(node.parent_id);
    if (owner) {
      const bucket = cascadedByPrimary.get(owner) ?? [];
      bucket.push(node);
      cascadedByPrimary.set(owner, bucket);
    }
  }

  const createdEntries: PrunedNodeTombstone[] = [];
  for (const id of primaryIds) {
    const node = byId.get(id);
    if (!node) continue;
    const relatedEdges = params.prevGraph.edges.filter((e) => e.from === id || e.to === id);
    const cascadedRaw = cascadedByPrimary.get(id) ?? [];
    const cascadedNodes: PrunedCascadedNode[] = cascadedRaw.map((child) => ({
      node: child,
      pinnedPos: params.prevPinned[child.id],
      collapsed: params.prevCollapsed.has(child.id) || undefined,
      edges: params.prevGraph.edges.filter((e) => e.from === child.id || e.to === child.id),
    }));
    createdEntries.push({
      node,
      pinnedPos: params.prevPinned[id],
      collapsed: params.prevCollapsed.has(id) || undefined,
      edges: relatedEdges,
      cascadedNodes,
      sourceBodyNorm,
      clearAllBatch: params.clearAllBatch,
      prunedAt: nowMs,
    });
  }

  if (createdEntries.length === 0) {
    return activeExisting;
  }

  const createdIds = new Set(createdEntries.map((e) => e.node.id));
  const merged = [
    ...activeExisting.filter((entry) => !createdIds.has(entry.node.id)),
    ...createdEntries,
  ];
  return merged.length > MAX_TOMBSTONES
    ? merged.slice(merged.length - MAX_TOMBSTONES)
    : merged;
}

/** 轻量判断当前正文是否能命中至少一条未过期的墓碑条目（用于加速恢复防抖）。 */
export function hasMatchingPrunedTombstone(
  tombstones: readonly PrunedNodeTombstone[],
  graph: ThinkingGraphState,
  rawText: string,
  nowMs: number = Date.now(),
): boolean {
  if (!rawText.trim() || tombstones.length === 0) return false;
  const existingIds = new Set(graph.nodes.map((n) => n.id));
  const currNorm = normalizeForEvidenceMatch(rawText);
  for (const entry of tombstones) {
    if (nowMs - entry.prunedAt > TOMBSTONE_TTL_MS) continue;
    if (existingIds.has(entry.node.id)) continue;
    if (entry.clearAllBatch) {
      if (areNormalizedTextsCharEquivalent(currNorm, entry.sourceBodyNorm)) {
        return true;
      }
      continue;
    }
    const quote = entry.node.evidence?.quote;
    if (quote && isEvidenceQuoteSupported(rawText, quote)) {
      return true;
    }
  }
  return false;
}

/**
 * 尝试从 20 秒内存墓碑中原位复活被删卡片（保持原 ID、手调坐标、折叠态、连线与附属盲点），
 * 并自动重锚正文偏移；若文本与删前字符多重集等价（纯 Cmd+Z 或剪切挪段），标记 fullyCovered=true 以跳过模型调用。
 */
export function restoreGraphFromTombstones(params: {
  graph: ThinkingGraphState;
  pinnedPositions: PinnedPositionMap;
  collapsedNodeIds: ReadonlySet<string>;
  rawText: string;
  tombstones: readonly PrunedNodeTombstone[];
  nowMs?: number;
}): RestoreTombstonesResult {
  const nowMs = params.nowMs ?? Date.now();
  const active = params.tombstones.filter(
    (entry) => nowMs - entry.prunedAt <= TOMBSTONE_TTL_MS,
  );
  if (!params.rawText.trim() || active.length === 0) {
    return {
      graph: params.graph,
      pinnedPositions: params.pinnedPositions,
      collapsedNodeIds: params.collapsedNodeIds,
      restoredNodeIds: [],
      remainingTombstones: active,
      fullyCovered: false,
      changed: false,
    };
  }

  const currNorm = normalizeForEvidenceMatch(params.rawText);
  const existingIds = new Set(params.graph.nodes.map((n) => n.id));
  const existingBodyNormQuotes = new Set<string>();
  for (const node of params.graph.nodes) {
    if (isNonBodyOriginNode(node)) continue;
    const q = node.evidence?.quote;
    if (q) {
      const nq = normalizeForEvidenceMatch(q);
      if (nq) existingBodyNormQuotes.add(nq);
    }
  }

  const matched: PrunedNodeTombstone[] = [];
  const remaining: PrunedNodeTombstone[] = [];

  for (const entry of active) {
    if (existingIds.has(entry.node.id)) {
      continue;
    }
    if (entry.clearAllBatch) {
      if (areNormalizedTextsCharEquivalent(currNorm, entry.sourceBodyNorm)) {
        matched.push(entry);
        const quote = entry.node.evidence?.quote;
        if (quote) {
          const normQ = normalizeForEvidenceMatch(quote);
          if (normQ) existingBodyNormQuotes.add(normQ);
        }
        continue;
      }
      remaining.push(entry);
      continue;
    }
    const quote = entry.node.evidence?.quote;
    if (quote) {
      const normQ = normalizeForEvidenceMatch(quote);
      if (normQ && existingBodyNormQuotes.has(normQ)) {
        remaining.push(entry);
        continue;
      }
      if (isEvidenceQuoteSupported(params.rawText, quote)) {
        matched.push(entry);
        if (normQ) existingBodyNormQuotes.add(normQ);
        continue;
      }
    }
    remaining.push(entry);
  }

  if (matched.length === 0) {
    return {
      graph: params.graph,
      pinnedPositions: params.pinnedPositions,
      collapsedNodeIds: params.collapsedNodeIds,
      restoredNodeIds: [],
      remainingTombstones: remaining,
      fullyCovered: false,
      changed: false,
    };
  }

  const nextNodes: ThinkingNode[] = params.graph.nodes.map((node) => {
    if (!node.evidence || isNonBodyOriginNode(node)) return node;
    const reanchored = reanchorEvidenceSpan(params.rawText, node.evidence);
    return reanchored !== node.evidence ? { ...node, evidence: reanchored } : node;
  });
  const nextPinned: PinnedPositionMap = { ...params.pinnedPositions };
  const nextCollapsed = new Set<string>(params.collapsedNodeIds);
  const restoredNodeIds: string[] = [];
  const addedNodeIdSet = new Set<string>(existingIds);
  const candidateEdges: ThinkingEdge[] = [];

  for (const entry of matched) {
    if (!addedNodeIdSet.has(entry.node.id)) {
      const nextEv = entry.node.evidence
        ? reanchorEvidenceSpan(params.rawText, entry.node.evidence)
        : undefined;
      nextNodes.push({
        ...entry.node,
        ...(nextEv ? { evidence: nextEv } : {}),
        bornAt: nowMs,
      });
      addedNodeIdSet.add(entry.node.id);
      restoredNodeIds.push(entry.node.id);
      if (entry.pinnedPos) {
        nextPinned[entry.node.id] = entry.pinnedPos;
      }
      if (entry.collapsed) {
        nextCollapsed.add(entry.node.id);
      }
      candidateEdges.push(...entry.edges);
    }
    for (const child of entry.cascadedNodes) {
      if (addedNodeIdSet.has(child.node.id)) continue;
      nextNodes.push({ ...child.node, bornAt: nowMs });
      addedNodeIdSet.add(child.node.id);
      restoredNodeIds.push(child.node.id);
      if (child.pinnedPos) {
        nextPinned[child.node.id] = child.pinnedPos;
      }
      if (child.collapsed) {
        nextCollapsed.add(child.node.id);
      }
      candidateEdges.push(...child.edges);
    }
  }

  // 修正 parent_id（若原父节点也在画布或同批复活则保留，否则回落为 null）
  const normalizedNodes = nextNodes.map((node) => {
    if (node.parent_id && !addedNodeIdSet.has(node.parent_id)) {
      return { ...node, parent_id: null };
    }
    return node;
  });

  const nextEdges: ThinkingEdge[] = [...params.graph.edges];
  const hasEdge = (from: string, to: string, edgeKind?: string): boolean =>
    nextEdges.some(
      (e) =>
        e.from === from &&
        e.to === to &&
        (e.edge_kind ?? 'tree') === (edgeKind ?? 'tree'),
    );

  for (const edge of candidateEdges) {
    if (!addedNodeIdSet.has(edge.from) || !addedNodeIdSet.has(edge.to)) continue;
    if (edge.edge_kind !== 'reference_link') {
      const dst = normalizedNodes.find((n) => n.id === edge.to);
      if (dst && dst.parent_id !== edge.from) continue;
    }
    if (!hasEdge(edge.from, edge.to, edge.edge_kind)) {
      nextEdges.push({ ...edge, bornAt: nowMs });
    }
  }
  for (const node of normalizedNodes) {
    if (
      restoredNodeIds.includes(node.id) &&
      node.parent_id &&
      addedNodeIdSet.has(node.parent_id) &&
      !hasEdge(node.parent_id, node.id, 'tree')
    ) {
      nextEdges.push({
        id: `e_${node.parent_id}_${node.id}`,
        from: node.parent_id,
        to: node.id,
        relation: '',
        bornAt: nowMs,
      });
    }
  }

  const fullyCovered = matched.some((entry) =>
    areNormalizedTextsCharEquivalent(currNorm, entry.sourceBodyNorm),
  );

  return {
    graph: { nodes: normalizedNodes, edges: nextEdges },
    pinnedPositions: nextPinned,
    collapsedNodeIds: nextCollapsed,
    restoredNodeIds,
    remainingTombstones: remaining,
    fullyCovered,
    changed: true,
  };
}
