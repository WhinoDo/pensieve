import {
  EMPTY_GRAPH,
  utf16OffsetToCodePoint,
  verifyCodePointEvidence,
  type EvidenceSpan,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export interface PruneGraphResult {
  graph: ThinkingGraphState;
  removedNodeIds: string[];
  changed: boolean;
}

/** 统计非空白 Unicode Code Point 长度，避免纯空格/换行抖动误判为删减。 */
export function nonWhitespaceLength(text: string): number {
  if (!text) return 0;
  return Array.from(text.replace(/\s+/g, '')).length;
}

/** 去除空白与标点符号并转小写，用于抗标点/空格改动的引用片段匹配。 */
export function normalizeForEvidenceMatch(text: string): string {
  if (!text) return '';
  return text.toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, '');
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
