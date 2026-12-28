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
export const CLEARED_ANCESTOR_NOTE = '来源正文已清空（保留以承接下方子卡片）';
const MAX_NODE_NOTE_CODE_POINTS = 400;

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

export interface PrunedReparentRecord {
  childId: string;
  prevParentId: string;
  tempParentId: string | null;
}

export interface PrunedNodeTombstone {
  node: ThinkingNode;
  pinnedPos?: Point2D;
  collapsed?: boolean;
  edges: ThinkingEdge[];
  cascadedNodes: PrunedCascadedNode[];
  /** 剪枝时被临时改挂 parent_id 的存活直接子节点记录，供原节点复活时精确恢复拓扑与清除临时跳过边 */
  reparentedChildren?: PrunedReparentRecord[];
  /** 剪枝前正文的归一化文本（用于精准识别 Cmd+Z 撤销与剪切挪段） */
  sourceBodyNorm: string;
  /** 剪枝后正文的归一化文本（防止清格/删格后紧随的同步拿未恢复正文误复活墓碑） */
  postPruneBodyNorm?: string;
  /** 剪枝后正文中该节点引用 quote 的精确出现次数（防止跨格同文误复活） */
  postPruneQuoteCount?: number;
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
 * 计算归一化引文被正文中连续匹配片段（长度 >= minRunLen）覆盖的非重叠字符占比，
 * 防止长引文仅靠公共引导前缀撞上 8 字滑窗被误判仍受支撑。
 */
function measureMatchedQuoteCoverage(
  normText: string,
  qChars: readonly string[],
  minRunLen: number = 8,
): number {
  const qLen = qChars.length;
  if (qLen === 0 || !normText) return 0;
  let matchedChars = 0;
  let i = 0;
  while (i <= qLen - minRunLen) {
    const seed = qChars.slice(i, i + minRunLen).join('');
    if (!normText.includes(seed)) {
      i += 1;
      continue;
    }
    let end = i + minRunLen;
    while (end < qLen && normText.includes(qChars.slice(i, end + 1).join(''))) {
      end += 1;
    }
    matchedChars += end - i;
    i = end;
  }
  return matchedChars / qLen;
}

const QUOTE_CLAUSE_BOUNDARY_RE = /[。！？!?；;\n：:]+/u;
const LABEL_ASCII_TOKEN_RE = /[a-z0-9]{2,}/giu;
const LABEL_CJK_RUN_RE = /[\u4e00-\u9fff]{2,}/gu;

/** 按句末/冒号边界拆分多句引文，仅在确有 >= 2 段时返回精确原文字面切片列表。 */
function extractQuoteClauses(quote: string): string[] {
  if (!QUOTE_CLAUSE_BOUNDARY_RE.test(quote)) return [];
  const rawParts = quote.split(QUOTE_CLAUSE_BOUNDARY_RE);
  const clauses: string[] = [];
  for (const part of rawParts) {
    const trimmed = part.trim();
    if (trimmed) {
      clauses.push(trimmed);
    }
  }
  return clauses.length >= 2 ? clauses : [];
}

function extractDistinctiveLabelTokens(label: string): string[] {
  const clean = (label || '').trim().toLowerCase();
  if (!clean) return [];
  const tokens = new Set<string>();
  for (const match of clean.matchAll(LABEL_ASCII_TOKEN_RE)) {
    tokens.add(match[0]);
  }
  for (const match of clean.matchAll(LABEL_CJK_RUN_RE)) {
    const run = match[0];
    for (let i = 0; i < run.length - 1; i += 1) {
      tokens.add(run.slice(i, i + 2));
    }
  }
  return Array.from(tokens);
}

/**
 * 在多句/含引导冒号的长引文中寻找仍逐字存活且高置信度承载节点标题语义的独立句段，
 * 供兄弟句被剪切后的存活节点重锚定与段首粘贴复活使用。
 */
function findBestSurvivingSegmentForLabel(
  rawText: string,
  quote: string,
  nodeLabel?: string,
  options?: { excludeNormText?: string; excludeNormQuotes?: ReadonlySet<string> },
): string | undefined {
  if (!rawText || !quote || !nodeLabel) return undefined;
  const clauses = extractQuoteClauses(quote);
  if (clauses.length === 0) return undefined;
  const tokens = extractDistinctiveLabelTokens(nodeLabel);
  if (tokens.length === 0) return undefined;

  let bestSeg: string | undefined;
  let bestScore = -1;
  let bestLen = -1;
  for (const seg of clauses) {
    if (nonWhitespaceLength(seg) < 8) continue;
    if (!rawText.includes(seg)) continue;
    const normSeg = normalizeForEvidenceMatch(seg);
    if (!normSeg) continue;
    if (options?.excludeNormText && options.excludeNormText.includes(normSeg)) continue;
    if (options?.excludeNormQuotes?.has(normSeg)) continue;
    const segLower = seg.toLowerCase();
    let hits = 0;
    for (const tok of tokens) {
      if (segLower.includes(tok)) hits += 1;
    }
    const coverage = hits / tokens.length;
    const qualified =
      (tokens.length === 1 && hits === 1) || (hits >= 2 && coverage >= 0.45);
    if (!qualified) continue;
    const segLen = nonWhitespaceLength(seg);
    if (hits > bestScore || (hits === bestScore && segLen > bestLen)) {
      bestScore = hits;
      bestLen = segLen;
      bestSeg = seg;
    }
  }
  return bestSeg;
}

/**
 * 判断带 evidence.quote 的卡片是否仍被当前正文支撑：
 * 1. 原文或其去标点空白归一化文本中仍完整包含该引用片段；
 * 2. 短中引文（<= 16 字）检查核心连续子串；长引文（> 16 字）要求 >= 45% 非重叠连续匹配覆盖，
 *    避免仅凭公共引导前缀撞上 8 字滑窗保留幽灵卡；
 * 3. 或仅存在 1-2 个错字级别的局部编辑（半全局编辑距离 <= maxTypos），防止误删改错字的卡片。
 */
export function isEvidenceQuoteSupported(rawText: string, quote: string): boolean {
  if (!rawText.trim()) return false;
  if (!quote) return true;
  if (rawText.includes(quote)) return true;

  // 纯 Emoji / 复合 ZWJ（U+200D 属 Cf 格式符）/ 符号引文不含字母或数字，按去空白精确匹配校验，严禁在删去表情后误判仍受支撑。
  if (!/[\p{L}\p{N}]/u.test(quote)) {
    const quoteNoWs = quote.replace(/\s+/gu, '');
    if (!quoteNoWs) return false;
    return rawText.replace(/\s+/gu, '').includes(quoteNoWs);
  }

  const normText = normalizeForEvidenceMatch(rawText);
  const normQuote = normalizeForEvidenceMatch(quote);
  if (!normText) return false;
  if (!normQuote) return false;
  if (normText.includes(normQuote)) return true;

  const qChars = Array.from(normQuote);
  const qLen = qChars.length;
  // 极短引用（<= 3 字）避免用 2 字通用词跨句误匹配，仅要求归一化子串存在
  if (qLen <= 3) return false;

  if (qLen > 16) {
    if (measureMatchedQuoteCoverage(normText, qChars, 8) >= 0.45) {
      return true;
    }
  } else if (qLen >= 6) {
    // 短中引文要求高覆盖率（>= 75%）连续匹配，避免反向改写凭半程子串（如 6/12）误保为幽灵卡
    const minRunLen = Math.min(8, Math.max(5, Math.ceil(qLen * 0.5)));
    if (measureMatchedQuoteCoverage(normText, qChars, minRunLen) >= 0.75) {
      return true;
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

const BLANK_CELL_SEP_RE = /\n[ \t]*\n/;
const EDGE_EMOJI_PREFIX_RE = /^[\p{Extended_Pictographic}\u{1F1E6}-\u{1F1FF}\u{1F3FB}-\u{1F3FF}\u{200D}\u{FE0E}\u{FE0F}\u{20E3}\u{E0020}-\u{E007F}\s]+/u;
const EDGE_EMOJI_SUFFIX_RE = /[\p{Extended_Pictographic}\u{1F1E6}-\u{1F1FF}\u{1F3FB}-\u{1F3FF}\u{200D}\u{FE0E}\u{FE0F}\u{20E3}\u{E0020}-\u{E007F}\s]+$/u;

/** 剥离引文首尾装饰性 Emoji / ZWJ / 变体选择符与空白（保留方括号、标点与文字），纯 Emoji 引文返回空串。 */
export function stripEdgeEmojiDecorators(quote: string): string {
  if (!quote) return '';
  const core = quote.replace(EDGE_EMOJI_PREFIX_RE, '').replace(EDGE_EMOJI_SUFFIX_RE, '');
  if (!core || core === quote || !/[\p{L}\p{N}]/u.test(core)) return '';
  let cpCount = 0;
  let i = 0;
  while (i < core.length) {
    const cp = core.codePointAt(i)!;
    cpCount += 1;
    i += cp > 0xffff ? 2 : 1;
  }
  return cpCount >= 4 ? core : '';
}

/** 在原文中按最近 hintStart 精确查找 needle 的 Unicode Code Point 切片。 */
export function findNearestExactEvidenceSpan(
  rawText: string,
  needle: string,
  hintStart: number,
): EvidenceSpan | undefined {
  if (!rawText || !needle || rawText.length < needle.length) return undefined;
  let searchFrom = 0;
  let bestCpStart = -1;
  let bestDist = Number.POSITIVE_INFINITY;
  while (searchFrom <= rawText.length - needle.length) {
    const idx = rawText.indexOf(needle, searchFrom);
    if (idx < 0) break;
    const cpStart = utf16OffsetToCodePoint(rawText, idx);
    const dist = Math.abs(cpStart - hintStart);
    if (dist < bestDist) {
      bestDist = dist;
      bestCpStart = cpStart;
    }
    searchFrom = idx + 1;
  }
  if (bestCpStart < 0) return undefined;
  return {
    start: bestCpStart,
    end: bestCpStart + Array.from(needle).length,
    quote: needle,
  };
}

export function findWsCollapsedEvidenceSpan(
  rawText: string,
  quote: string,
  hintStart: number,
): EvidenceSpan | undefined {
  const normChars: string[] = [];
  const cpMap: number[] = [];
  let inWs = false;
  let cpIdx = 0;
  let i = 0;
  while (i < rawText.length) {
    const cp = rawText.codePointAt(i)!;
    const ch = cp > 0xffff ? rawText.slice(i, i + 2) : rawText[i]!;
    if (isUnicodeWhitespaceCodePoint(cp)) {
      if (normChars.length > 0 && !inWs) {
        normChars.push(' ');
        cpMap.push(cpIdx);
        inWs = true;
      }
    } else {
      normChars.push(ch);
      cpMap.push(cpIdx);
      inWs = false;
    }
    i += cp > 0xffff ? 2 : 1;
    cpIdx += 1;
  }
  if (normChars[normChars.length - 1] === ' ') {
    normChars.pop();
    cpMap.pop();
  }
  const normQuote = quote.replace(/\s+/gu, ' ').trim();
  if (!normQuote) return undefined;
  const normRaw = normChars.join('');
  if (normQuote.length > normRaw.length) return undefined;

  const rawCps = Array.from(rawText);
  const normQuoteCpLen = Array.from(normQuote).length;
  let normCpOffset = 0;
  let searchFrom = 0;
  let bestStart = -1;
  let bestEnd = -1;
  let bestDist = Number.POSITIVE_INFINITY;
  while (searchFrom <= normRaw.length - normQuote.length) {
    const idx = normRaw.indexOf(normQuote, searchFrom);
    if (idx < 0) break;
    normCpOffset += Array.from(normRaw.slice(searchFrom, idx)).length;
    const origStart = cpMap[normCpOffset];
    const origEndBase = cpMap[normCpOffset + normQuoteCpLen - 1];
    if (origStart !== undefined && origEndBase !== undefined) {
      const origEnd = origEndBase + 1;
      const rawSlice = rawCps.slice(origStart, origEnd).join('');
      if (!BLANK_CELL_SEP_RE.test(rawSlice)) {
        const dist = Math.abs(origStart - hintStart);
        if (dist < bestDist) {
          bestDist = dist;
          bestStart = origStart;
          bestEnd = origEnd;
        }
      }
    }
    searchFrom = idx + 1;
    normCpOffset += Array.from(normRaw.slice(idx, idx + 1)).length;
  }
  if (bestStart < 0 || bestEnd <= bestStart) return undefined;
  return {
    start: bestStart,
    end: bestEnd,
    quote: rawCps.slice(bestStart, bestEnd).join(''),
  };
}

/** 维护正文证据切片恒等不变量：精确命中则保留，漂移则重锚（含跨空白/折行、首尾装饰 Emoji 剥离与多句引文存活句段重锚），彻底失配则清除返回 undefined。 */
function reanchorEvidenceSpan(
  rawText: string,
  evidence: EvidenceSpan,
  nodeLabel?: string,
): EvidenceSpan | undefined {
  if (evidence.source_type === 'inbox_doc' || evidence.source_type === 'node_note') {
    return evidence;
  }
  if (verifyCodePointEvidence(rawText, evidence) !== null) {
    return evidence;
  }
  const { quote } = evidence;
  if (!quote) return undefined;
  const exactMatch = findNearestExactEvidenceSpan(rawText, quote, evidence.start);
  if (exactMatch) {
    return { ...evidence, ...exactMatch };
  }
  const wsMatch = findWsCollapsedEvidenceSpan(rawText, quote, evidence.start);
  if (wsMatch) {
    return { ...evidence, ...wsMatch };
  }
  const core = stripEdgeEmojiDecorators(quote);
  if (core) {
    const coreExact = findNearestExactEvidenceSpan(rawText, core, evidence.start);
    if (coreExact) {
      return { ...evidence, ...coreExact };
    }
    const coreWs = findWsCollapsedEvidenceSpan(rawText, core, evidence.start);
    if (coreWs) {
      return { ...evidence, ...coreWs };
    }
  }
  const survivingSeg = findBestSurvivingSegmentForLabel(rawText, quote, nodeLabel);
  if (survivingSeg) {
    const segExact = findNearestExactEvidenceSpan(rawText, survivingSeg, evidence.start);
    if (segExact) {
      return { ...evidence, ...segExact };
    }
  }
  return undefined;
}

/** 读取正文节点用于剪枝与重锚跟踪的引文（优先有效 evidence.quote，其次暂存的 detached_evidence_quote）。 */
export function getTrackedBodyQuote(node: ThinkingNode): string | undefined {
  return node.evidence?.quote ?? node.detached_evidence_quote;
}

/** 不可变地更新节点 evidence 与瞬态 detached_evidence_quote（失配剥离 evidence 时留存原引文，恢复锚点后自动清除）。 */
function withReanchoredEvidence(
  node: ThinkingNode,
  prevQuote: string | undefined,
  nextEv: EvidenceSpan | undefined,
): ThinkingNode {
  const { evidence: _oldEv, detached_evidence_quote: _oldDetached, ...rest } = node;
  if (nextEv) {
    return { ...rest, evidence: nextEv };
  }
  if (prevQuote) {
    return { ...rest, detached_evidence_quote: prevQuote };
  }
  return rest;
}

/** 对存量节点执行偏移重锚与失配 diary_body evidence 清除（不删除节点）；非正文节点仅维护失效 diary_body 证据与悬空 source_id。 */
export function reanchorGraphEvidenceForText(
  graph: ThinkingGraphState,
  rawText: string,
): { graph: ThinkingGraphState; changed: boolean } {
  if (!rawText || graph.nodes.length === 0) {
    return { graph, changed: false };
  }
  const survivingIds = new Set(graph.nodes.map((n) => n.id));
  let changed = false;
  const nextNodes = graph.nodes.map((node) => {
    if (isNonBodyOriginNode(node)) {
      const sanitized = sanitizeNonBodyEvidence(node, rawText, survivingIds, node.parent_id);
      if (sanitized.changed) changed = true;
      return sanitized.node;
    }
    if (node.kind === 'ghost_question') {
      return node;
    }
    if (node.evidence) {
      const nextEv = reanchorEvidenceSpan(rawText, node.evidence, node.label);
      if (nextEv === node.evidence) {
        return node;
      }
      changed = true;
      return withReanchoredEvidence(node, node.evidence.quote, nextEv);
    }
    if (node.detached_evidence_quote) {
      const recovered = reanchorEvidenceSpan(
        rawText,
        { start: 0, end: 0, quote: node.detached_evidence_quote },
        node.label,
      );
      if (!recovered) {
        return node;
      }
      changed = true;
      return withReanchoredEvidence(node, undefined, recovered);
    }
    return node;
  });
  return changed ? { graph: { nodes: nextNodes, edges: graph.edges }, changed: true } : { graph, changed: false };
}

/**
 * 全文视图编辑时的精确增量重锚：
 * - 公共前后缀之外的下游卡片按 Unicode Code Point 差值直接平移（即使存在重复引文也能一一对齐）；
 * - 纯新增场景清除因句中插入而失效的 evidence，避免保留错误偏移；
 * - 删改/覆盖场景保留失配 evidence，交由后续剪枝/撤销处理，防止提前丢失 quote 漏删旧卡。
 */
export function reanchorGraphEvidenceForTextEdit(
  graph: ThinkingGraphState,
  prevText: string,
  nextText: string,
  options?: { clearUnmatched?: boolean },
): { graph: ThinkingGraphState; changed: boolean } {
  if (!nextText || graph.nodes.length === 0 || prevText === nextText) {
    return { graph, changed: false };
  }
  const clearUnmatched =
    options?.clearUnmatched ?? !detectTextDeletion(prevText, nextText).hasRemovalOrEdit;
  if (!prevText) {
    return clearUnmatched ? reanchorGraphEvidenceForText(graph, nextText) : { graph, changed: false };
  }

  let uStart = 0;
  const uLimit = Math.min(prevText.length, nextText.length);
  while (uStart < uLimit && prevText.charCodeAt(uStart) === nextText.charCodeAt(uStart)) {
    uStart += 1;
  }
  if (uStart > 0) {
    const prevLead = prevText.charCodeAt(uStart - 1);
    if (prevLead >= 0xd800 && prevLead <= 0xdbff) {
      uStart -= 1;
    }
  }
  let uEndPrev = prevText.length;
  let uEndNext = nextText.length;
  while (
    uEndPrev > uStart &&
    uEndNext > uStart &&
    prevText.charCodeAt(uEndPrev - 1) === nextText.charCodeAt(uEndNext - 1)
  ) {
    uEndPrev -= 1;
    uEndNext -= 1;
  }
  if (uEndPrev < prevText.length) {
    const trail = prevText.charCodeAt(uEndPrev);
    if (trail >= 0xdc00 && trail <= 0xdfff) {
      uEndPrev += 1;
      uEndNext += 1;
    }
  }

  const cpStart = utf16OffsetToCodePoint(prevText, uStart);
  const cpEndPrev = utf16OffsetToCodePoint(prevText, uEndPrev);
  const cpEndNext = utf16OffsetToCodePoint(nextText, uEndNext);
  const deltaCp = cpEndNext - cpEndPrev;

  let changed = false;
  const nextNodes = graph.nodes.map((node) => {
    const evidence = node.evidence;
    if (
      !evidence ||
      node.kind === 'ghost_question' ||
      !isDiaryBodyEvidence(evidence)
    ) {
      return node;
    }
    const isNonBody = isNonBodyOriginNode(node);

    let nextEv: EvidenceSpan | undefined;
    if (evidence.end <= cpStart) {
      if (verifyCodePointEvidence(nextText, evidence) !== null) {
        return node;
      }
      nextEv = clearUnmatched ? reanchorEvidenceSpan(nextText, evidence, node.label) : evidence;
    } else if (evidence.start >= cpEndPrev) {
      const shiftedStart = evidence.start + deltaCp;
      const shiftedEnd = evidence.end + deltaCp;
      const shifted: EvidenceSpan = { ...evidence, start: shiftedStart, end: shiftedEnd };
      if (shiftedStart >= 0 && verifyCodePointEvidence(nextText, shifted) !== null) {
        nextEv = shifted;
      } else if (clearUnmatched) {
        nextEv = reanchorEvidenceSpan(
          nextText,
          {
            ...evidence,
            start: Math.max(0, shiftedStart),
            end: Math.max(0, shiftedEnd),
          },
          node.label,
        );
      } else {
        nextEv = evidence;
      }
    } else if (clearUnmatched) {
      nextEv = reanchorEvidenceSpan(nextText, evidence, node.label);
    } else {
      return node;
    }

    if (nextEv === evidence) {
      return node;
    }
    if (
      nextEv &&
      nextEv.start === evidence.start &&
      nextEv.end === evidence.end &&
      nextEv.quote === evidence.quote
    ) {
      return node;
    }
    changed = true;
    return withReanchoredEvidence(node, isNonBody ? undefined : evidence.quote, nextEv);
  });

  return changed ? { graph: { nodes: nextNodes, edges: graph.edges }, changed: true } : { graph, changed: false };
}

/**
 * 判定当前正文的纯空白/换行调整（如删除空首格/中间空思考格、或插入空思考格）
 * 是否已令后端活跃检查点与最新正文/图谱之间的证据偏移或切片失效，从而需要持久化轻量重锚检查点。
 * 句末新增空格或空行不会让现有切片失效，返回 false 以避免无谓落库。
 */
export function needsWhitespaceReanchorPersist(params: {
  checkpointBody: string | null | undefined;
  checkpointGraph: ThinkingGraphState | null | undefined;
  currentGraph: ThinkingGraphState;
  currentBody: string;
}): boolean {
  const { checkpointBody, checkpointGraph, currentGraph, currentBody } = params;
  if (!checkpointGraph || currentGraph.nodes.length === 0) return false;
  if (checkpointBody === currentBody) return false;

  const ckptNodesById = new Map<string, ThinkingNode>();
  for (const node of checkpointGraph.nodes) {
    ckptNodesById.set(node.id, node);
  }

  for (const node of currentGraph.nodes) {
    if (node.kind === 'ghost_question' || isNonBodyOriginNode(node)) continue;
    const ckptNode = ckptNodesById.get(node.id);
    const ckptEv = ckptNode?.evidence;
    if (!ckptEv || ckptEv.source_type === 'inbox_doc' || ckptEv.source_type === 'node_note') {
      continue;
    }
    if (verifyCodePointEvidence(currentBody, ckptEv) === null) {
      return true;
    }
    const currEv = node.evidence;
    if (
      currEv &&
      currEv.source_type !== 'inbox_doc' &&
      currEv.source_type !== 'node_note' &&
      (currEv.start !== ckptEv.start || currEv.end !== ckptEv.end || currEv.quote !== ckptEv.quote)
    ) {
      return true;
    }
  }
  return false;
}

/** 判断 evidence 是否引用主正文（diary_body 或未显式标记 source_type），文献与节点笔记均返回 false。 */
export function isDiaryBodyEvidence(evidence: EvidenceSpan | undefined): evidence is EvidenceSpan {
  return Boolean(evidence && evidence.source_type !== 'inbox_doc' && evidence.source_type !== 'node_note');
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
 * 收集承接非文献源（non-source）受保护子节点的最小结构祖先集合：
 * - 遇到 `kind === 'source'` 独立文献源节点即停止上溯，防止文献子树误绑死已清空正文议题。
 */
export function collectProtectedAncestorIds(
  graph: ThinkingGraphState,
  candidateRemovedIds: ReadonlySet<string>,
): Set<string> {
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const ancestors = new Set<string>();
  for (const node of graph.nodes) {
    if (candidateRemovedIds.has(node.id)) continue;
    if (!isNonBodyOriginNode(node) || node.kind === 'source') continue;
    let cursor = node.parent_id;
    const seen = new Set<string>([node.id]);
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      const parent = byId.get(cursor);
      if (!parent || parent.kind === 'source') break;
      if (candidateRemovedIds.has(cursor)) {
        ancestors.add(cursor);
      }
      cursor = parent.parent_id;
    }
  }
  return ancestors;
}

/** 降级保留承接子树的 body 祖先：剥离正文 evidence/瞬态引文，并幂等标注「来源正文已清空」。 */
export function markBodyAncestorCleared(node: ThinkingNode): ThinkingNode {
  const { evidence: prevEv, detached_evidence_quote: _detached, ...rest } = node;
  const keepEv = prevEv && !isDiaryBodyEvidence(prevEv) ? prevEv : undefined;
  const prevNote = (node.note ?? '').trim();
  const nextNote = prevNote.includes('来源正文已清空')
    ? prevNote
    : Array.from(prevNote ? `${prevNote}\n${CLEARED_ANCESTOR_NOTE}` : CLEARED_ANCESTOR_NOTE)
        .slice(0, MAX_NODE_NOTE_CODE_POINTS)
        .join('');
  return {
    ...rest,
    ...(keepEv ? { evidence: keepEv } : {}),
    note: nextNote,
  };
}

/**
 * 维护受保护非正文节点的 diary_body 证据不变量（绝不删除节点本身、绝不触碰 inbox_doc / node_note）：
 * - 正文为空或引文已失配时彻底剥离失效 evidence（不留 detached_evidence_quote）；
 * - 引文仍存活时修正偏移，并清理/重指已删除节点的悬空 source_id。
 */
export function sanitizeNonBodyEvidence(
  node: ThinkingNode,
  rawText: string,
  survivingIds: ReadonlySet<string>,
  fallbackParentId: string | null,
): { node: ThinkingNode; changed: boolean } {
  const ev = node.evidence;
  if (!isDiaryBodyEvidence(ev)) {
    return { node, changed: false };
  }
  if (!rawText.trim()) {
    const { evidence: _removed, detached_evidence_quote: _detached, ...rest } = node;
    return { node: rest, changed: true };
  }
  const reanchored = reanchorEvidenceSpan(rawText, ev, node.label);
  if (!reanchored) {
    const { evidence: _removed, detached_evidence_quote: _detached, ...rest } = node;
    return { node: rest, changed: true };
  }
  let nextSourceId = reanchored.source_id;
  if (nextSourceId && !survivingIds.has(nextSourceId)) {
    nextSourceId = fallbackParentId && survivingIds.has(fallbackParentId) ? fallbackParentId : undefined;
  }
  const finalEv: EvidenceSpan = nextSourceId
    ? { ...reanchored, source_id: nextSourceId }
    : (() => {
        const { source_id: _droppedSid, ...evRest } = reanchored;
        return evRest;
      })();
  const evChanged =
    finalEv.start !== ev.start ||
    finalEv.end !== ev.end ||
    finalEv.quote !== ev.quote ||
    finalEv.source_id !== ev.source_id;
  if (!evChanged) {
    return { node, changed: false };
  }
  const { evidence: _prevEv, detached_evidence_quote: _detached, ...rest } = node;
  return { node: { ...rest, evidence: finalEv }, changed: true };
}

/**
 * 本地零延迟剪枝：
 * - 正文清空时清空源自正文的卡片，保留非正文独立子树及承接非文献源子节点的最小结构祖先（不变量 #1）；
 * - 同步清理存活非正文节点上失效的 diary_body 偏移与悬空 source_id，保障 raw.slice(start, end) === quote；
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
    const bodyCandidateIds = new Set(
      graph.nodes.filter((n) => !isNonBodyOriginNode(n)).map((n) => n.id),
    );
    const preservedAncestorIds = collectProtectedAncestorIds(graph, bodyCandidateIds);
    const keptIds = new Set<string>([
      ...protectedNodes.map((n) => n.id),
      ...preservedAncestorIds,
    ]);
    const removedIds = graph.nodes.filter((n) => !keptIds.has(n.id)).map((n) => n.id);
    let nodeMutated = removedIds.length > 0;
    const nextNodes = graph.nodes
      .filter((n) => keptIds.has(n.id))
      .map((n) => {
        const nextParentId = n.parent_id && !keptIds.has(n.parent_id) ? null : n.parent_id;
        if (nextParentId !== n.parent_id) nodeMutated = true;
        const baseNode = nextParentId !== n.parent_id ? { ...n, parent_id: nextParentId } : n;
        if (preservedAncestorIds.has(n.id)) {
          const marked = markBodyAncestorCleared(baseNode);
          if (
            marked.evidence !== baseNode.evidence ||
            marked.detached_evidence_quote !== baseNode.detached_evidence_quote ||
            marked.note !== baseNode.note
          ) {
            nodeMutated = true;
          }
          return marked;
        }
        const sanitized = sanitizeNonBodyEvidence(baseNode, '', keptIds, nextParentId);
        if (sanitized.changed) nodeMutated = true;
        return sanitized.node;
      });
    const nextEdges = graph.edges.filter((e) => keptIds.has(e.from) && keptIds.has(e.to));
    if (!nodeMutated && nextEdges.length === graph.edges.length) {
      return { graph, removedNodeIds: [], changed: false };
    }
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
  // Pass 1：仅检查源自正文（body）且带跟踪引文（含失配暂存 detached_evidence_quote）的卡片；非正文来源节点免误删
  for (const node of graph.nodes) {
    if (isNonBodyOriginNode(node)) continue;
    const quote = getTrackedBodyQuote(node);
    if (
      quote &&
      !isEvidenceQuoteSupported(rawText, quote) &&
      !findBestSurvivingSegmentForLabel(rawText, quote, node.label)
    ) {
      removedIds.add(node.id);
    }
  }

  // 若没有任何卡片被移除，仅在偏移漂移时静默重锚或清除失配 evidence（保留 detached_evidence_quote 防后续删净漏剪）
  if (removedIds.size === 0) {
    const realigned = reanchorGraphEvidenceForText(graph, rawText);
    return { graph: realigned.graph, removedNodeIds: [], changed: realigned.changed };
  }

  // Pass 2：级联清理悬空子节点（父节点已被移除且自身无独立原文证据支撑的节点，如 ghost_question / 派生子节点）
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (removedIds.has(node.id)) continue;
      if (isNonBodyOriginNode(node)) continue;
      const hasIndependentEvidence =
        node.kind !== 'ghost_question' && Boolean(getTrackedBodyQuote(node));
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

  const survivingIds = new Set<string>(
    graph.nodes.filter((node) => !removedIds.has(node.id)).map((node) => node.id),
  );
  const reparentPairs: Array<{ from: string; to: string }> = [];
  const nextNodes: ThinkingNode[] = [];
  for (const node of graph.nodes) {
    if (removedIds.has(node.id)) continue;
    let nextParentId = node.parent_id;
    if (nextParentId && removedIds.has(nextParentId)) {
      nextParentId = findSurvivingAncestor(nextParentId);
      if (nextParentId) {
        reparentPairs.push({ from: nextParentId, to: node.id });
      }
    }
    const baseNode = nextParentId !== node.parent_id ? { ...node, parent_id: nextParentId } : node;
    if (isNonBodyOriginNode(node)) {
      nextNodes.push(
        sanitizeNonBodyEvidence(baseNode, rawText, survivingIds, nextParentId).node,
      );
      continue;
    }
    if (node.kind !== 'ghost_question') {
      if (node.evidence) {
        const nextEvidence = reanchorEvidenceSpan(rawText, node.evidence, node.label);
        nextNodes.push(
          nextEvidence === node.evidence
            ? baseNode
            : withReanchoredEvidence(baseNode, node.evidence.quote, nextEvidence),
        );
        continue;
      }
      if (node.detached_evidence_quote) {
        const recovered = reanchorEvidenceSpan(
          rawText,
          { start: 0, end: 0, quote: node.detached_evidence_quote },
          node.label,
        );
        nextNodes.push(
          recovered ? withReanchoredEvidence(baseNode, undefined, recovered) : baseNode,
        );
        continue;
      }
    }
    nextNodes.push(baseNode);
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

function countExactQuoteOccurrences(rawText: string, quote: string): number {
  if (!rawText || !quote) return 0;
  let count = 0;
  let searchFrom = 0;
  while (searchFrom <= rawText.length - quote.length) {
    const idx = rawText.indexOf(quote, searchFrom);
    if (idx < 0) break;
    count += 1;
    searchFrom = idx + 1;
  }
  return count;
}

/** 严格判定单条墓碑是否可在当前正文中无失真复活（非整批清空墓碑禁止模糊子串跨格复活）。 */
function resolveRestorableTombstoneEvidence(
  entry: PrunedNodeTombstone,
  rawText: string,
  existingBodyNormQuotes: ReadonlySet<string>,
): EvidenceSpan | undefined {
  const evidence = entry.node.evidence;
  const quote = evidence?.quote;
  if (!evidence || !quote) return undefined;
  const normQ = normalizeForEvidenceMatch(quote);
  if (normQ && existingBodyNormQuotes.has(normQ)) {
    return undefined;
  }
  if (rawText.includes(quote)) {
    if (
      entry.postPruneQuoteCount !== undefined &&
      countExactQuoteOccurrences(rawText, quote) <= entry.postPruneQuoteCount
    ) {
      return undefined;
    }
    const reanchored = reanchorEvidenceSpan(rawText, evidence, entry.node.label);
    return reanchored !== undefined && verifyCodePointEvidence(rawText, reanchored) !== null
      ? reanchored
      : undefined;
  }
  // 兼容多句/含引导冒号引文在剪切整句后被粘回段首（句序重排）：仅恢复曾被删净、现已逐字回归且匹配标题的核心句段。
  if (entry.postPruneBodyNorm === undefined) {
    return undefined;
  }
  const restoredSeg = findBestSurvivingSegmentForLabel(rawText, quote, entry.node.label, {
    excludeNormText: entry.postPruneBodyNorm,
    excludeNormQuotes: existingBodyNormQuotes,
  });
  if (!restoredSeg) return undefined;
  const segSpan = findNearestExactEvidenceSpan(rawText, restoredSeg, evidence.start);
  if (!segSpan) return undefined;
  const candidate: EvidenceSpan = { ...evidence, ...segSpan };
  return verifyCodePointEvidence(rawText, candidate) !== null ? candidate : undefined;
}

function canRestoreTombstoneEntry(
  entry: PrunedNodeTombstone,
  rawText: string,
  currNorm: string,
  existingBodyNormQuotes: ReadonlySet<string>,
): boolean {
  if (entry.clearAllBatch) {
    return areNormalizedTextsCharEquivalent(currNorm, entry.sourceBodyNorm);
  }
  if (entry.postPruneBodyNorm !== undefined && currNorm === entry.postPruneBodyNorm) {
    return false;
  }
  return resolveRestorableTombstoneEvidence(entry, rawText, existingBodyNormQuotes) !== undefined;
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
  postBody?: string;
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
  const postPruneBodyNorm =
    params.postBody !== undefined ? normalizeForEvidenceMatch(params.postBody) : undefined;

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

  const findSurvivingAncestorInPrev = (startParentId: string | null): string | null => {
    let cursor = startParentId;
    const seen = new Set<string>();
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      if (!removedSet.has(cursor) && byId.has(cursor)) {
        return cursor;
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
    return null;
  };

  const collectReparentedChildren = (removedNodeId: string): PrunedReparentRecord[] => {
    const records: PrunedReparentRecord[] = [];
    for (const candidate of params.prevGraph.nodes) {
      if (removedSet.has(candidate.id)) continue;
      if (candidate.parent_id !== removedNodeId) continue;
      records.push({
        childId: candidate.id,
        prevParentId: removedNodeId,
        tempParentId: findSurvivingAncestorInPrev(removedNodeId),
      });
    }
    return records;
  };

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
    const reparentedChildren = [
      ...collectReparentedChildren(id),
      ...cascadedRaw.flatMap((child) => collectReparentedChildren(child.id)),
    ];
    const quote = node.evidence?.quote;
    const postPruneQuoteCount =
      params.postBody !== undefined && quote
        ? countExactQuoteOccurrences(params.postBody, quote)
        : undefined;
    createdEntries.push({
      node,
      pinnedPos: params.prevPinned[id],
      collapsed: params.prevCollapsed.has(id) || undefined,
      edges: relatedEdges,
      cascadedNodes,
      ...(reparentedChildren.length > 0 ? { reparentedChildren } : {}),
      sourceBodyNorm,
      ...(postPruneBodyNorm !== undefined ? { postPruneBodyNorm } : {}),
      ...(postPruneQuoteCount !== undefined ? { postPruneQuoteCount } : {}),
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
  const existingBodyNormQuotes = new Set<string>();
  for (const node of graph.nodes) {
    if (isNonBodyOriginNode(node)) continue;
    const q = node.evidence?.quote;
    if (q) {
      const nq = normalizeForEvidenceMatch(q);
      if (nq) existingBodyNormQuotes.add(nq);
    }
  }
  const currNorm = normalizeForEvidenceMatch(rawText);
  for (const entry of tombstones) {
    if (nowMs - entry.prunedAt > TOMBSTONE_TTL_MS) continue;
    if (existingIds.has(entry.node.id)) continue;
    if (canRestoreTombstoneEntry(entry, rawText, currNorm, existingBodyNormQuotes)) {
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

  const matchedSet = new Set<PrunedNodeTombstone>();
  const resolvedByEntry = new Map<PrunedNodeTombstone, EvidenceSpan | undefined>();
  // 仅允许同一剪枝批次共享同一 quote 一并复活（如父子卡共享整句），并优先保留最新批次以防旧批次重复叠加
  const claimedBatchByQuote = new Map<string, string>();
  const newestFirstIndices = active
    .map((_, idx) => idx)
    .sort((a, b) => active[b]!.prunedAt - active[a]!.prunedAt);

  for (const idx of newestFirstIndices) {
    const entry = active[idx]!;
    if (existingIds.has(entry.node.id)) {
      continue;
    }
    const batchKey = `${entry.prunedAt}:${entry.sourceBodyNorm}`;
    if (entry.clearAllBatch) {
      if (areNormalizedTextsCharEquivalent(currNorm, entry.sourceBodyNorm)) {
        const resolvedEv = entry.node.evidence
          ? reanchorEvidenceSpan(params.rawText, entry.node.evidence, entry.node.label)
          : undefined;
        matchedSet.add(entry);
        resolvedByEntry.set(entry, resolvedEv);
        const normQ = resolvedEv?.quote ? normalizeForEvidenceMatch(resolvedEv.quote) : '';
        if (normQ && !claimedBatchByQuote.has(normQ)) {
          claimedBatchByQuote.set(normQ, batchKey);
        }
        continue;
      }
      continue;
    }
    if (entry.postPruneBodyNorm !== undefined && currNorm === entry.postPruneBodyNorm) {
      continue;
    }
    const resolvedEv = resolveRestorableTombstoneEvidence(
      entry,
      params.rawText,
      existingBodyNormQuotes,
    );
    if (resolvedEv !== undefined) {
      const normQ = normalizeForEvidenceMatch(resolvedEv.quote);
      const normOrig = entry.node.evidence?.quote
        ? normalizeForEvidenceMatch(entry.node.evidence.quote)
        : '';
      const claimedQ = normQ ? claimedBatchByQuote.get(normQ) : undefined;
      const claimedOrig = normOrig ? claimedBatchByQuote.get(normOrig) : undefined;
      if (
        (claimedQ && claimedQ !== batchKey) ||
        (claimedOrig && claimedOrig !== batchKey)
      ) {
        continue;
      }
      matchedSet.add(entry);
      resolvedByEntry.set(entry, resolvedEv);
      if (normQ) claimedBatchByQuote.set(normQ, batchKey);
      if (normOrig) claimedBatchByQuote.set(normOrig, batchKey);
    }
  }

  const matched: Array<{ entry: PrunedNodeTombstone; resolvedEv?: EvidenceSpan }> = [];
  const remaining: PrunedNodeTombstone[] = [];
  for (const entry of active) {
    if (existingIds.has(entry.node.id)) {
      continue;
    }
    if (matchedSet.has(entry)) {
      matched.push({ entry, resolvedEv: resolvedByEntry.get(entry) });
    } else {
      remaining.push(entry);
    }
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
    if (isNonBodyOriginNode(node) || node.kind === 'ghost_question') return node;
    if (node.evidence) {
      const reanchored = reanchorEvidenceSpan(params.rawText, node.evidence, node.label);
      if (reanchored === node.evidence) return node;
      return withReanchoredEvidence(node, node.evidence.quote, reanchored);
    }
    if (node.detached_evidence_quote) {
      const recovered = reanchorEvidenceSpan(
        params.rawText,
        { start: 0, end: 0, quote: node.detached_evidence_quote },
        node.label,
      );
      if (!recovered) return node;
      return withReanchoredEvidence(node, undefined, recovered);
    }
    return node;
  });
  const nextPinned: PinnedPositionMap = { ...params.pinnedPositions };
  const nextCollapsed = new Set<string>(params.collapsedNodeIds);
  const restoredNodeIds: string[] = [];
  const addedNodeIdSet = new Set<string>(existingIds);
  const candidateEdges: ThinkingEdge[] = [];

  for (const { entry, resolvedEv } of matched) {
    if (!addedNodeIdSet.has(entry.node.id)) {
      const { evidence: _oldEv, detached_evidence_quote: _oldDetached, ...restEntryNode } = entry.node;
      nextNodes.push({
        ...restEntryNode,
        ...(resolvedEv ? { evidence: resolvedEv } : {}),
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

  // 先修复复活节点自身的悬空 parent_id，再把剪枝时临时拔根/重挂的存活子节点挂回原父节点
  const restoredIdSet = new Set<string>(restoredNodeIds);
  const parentFixedNodes = nextNodes.map((node) => {
    if (node.parent_id && !addedNodeIdSet.has(node.parent_id)) {
      return { ...node, parent_id: null };
    }
    return node;
  });
  const parentById = new Map<string, string | null>(
    parentFixedNodes.map((node) => [node.id, node.parent_id]),
  );
  const isAncestor = (ancestorId: string, nodeId: string): boolean => {
    let cursor = parentById.get(nodeId) ?? null;
    const seen = new Set<string>();
    while (cursor && !seen.has(cursor)) {
      if (cursor === ancestorId) return true;
      seen.add(cursor);
      cursor = parentById.get(cursor) ?? null;
    }
    return false;
  };

  interface ReattachCandidate {
    prevParentId: string;
    tempParentId: string | null;
    prunedAt: number;
  }
  const reattachByChild = new Map<string, ReattachCandidate[]>();
  const recordReattach = (childId: string, cand: ReattachCandidate) => {
    if (!existingIds.has(childId) || !restoredIdSet.has(cand.prevParentId)) return;
    if (childId === cand.prevParentId || isAncestor(childId, cand.prevParentId)) return;
    const currParent = parentById.get(childId) ?? null;
    if (currParent !== cand.tempParentId && currParent !== cand.prevParentId) return;
    const bucket = reattachByChild.get(childId) ?? [];
    bucket.push(cand);
    reattachByChild.set(childId, bucket);
  };

  for (const { entry } of matched) {
    if (entry.reparentedChildren && entry.reparentedChildren.length > 0) {
      for (const rec of entry.reparentedChildren) {
        recordReattach(rec.childId, {
          prevParentId: rec.prevParentId,
          tempParentId: rec.tempParentId,
          prunedAt: entry.prunedAt,
        });
      }
      continue;
    }
    // 兼容未携带 reparentedChildren 的历史/手造墓碑：允许将已被拔根的存活子节点按原始树边挂回
    const entryEdges = [
      ...entry.edges,
      ...entry.cascadedNodes.flatMap((c) => c.edges),
    ];
    for (const edge of entryEdges) {
      if (edge.edge_kind === 'reference_link') continue;
      if (!restoredIdSet.has(edge.from) || !existingIds.has(edge.to)) continue;
      recordReattach(edge.to, {
        prevParentId: edge.from,
        tempParentId: null,
        prunedAt: entry.prunedAt,
      });
    }
  }

  const chosenParentByChild = new Map<string, string>();
  const tempSkipEdgeKeys = new Set<string>();
  for (const [childId, candidates] of reattachByChild.entries()) {
    let best = candidates[0]!;
    for (let i = 1; i < candidates.length; i += 1) {
      const next = candidates[i]!;
      if (isAncestor(best.prevParentId, next.prevParentId)) {
        best = next;
      } else if (
        !isAncestor(next.prevParentId, best.prevParentId) &&
        next.prunedAt > best.prunedAt
      ) {
        best = next;
      }
    }
    chosenParentByChild.set(childId, best.prevParentId);
    if (best.tempParentId && best.tempParentId !== best.prevParentId) {
      tempSkipEdgeKeys.add(`${best.tempParentId}\0${childId}\0e_${best.tempParentId}_${childId}`);
    }
  }

  const normalizedNodes = parentFixedNodes.map((node) => {
    const targetParent = chosenParentByChild.get(node.id);
    if (targetParent !== undefined && node.parent_id !== targetParent) {
      return { ...node, parent_id: targetParent };
    }
    return node;
  });

  const nextEdges: ThinkingEdge[] = params.graph.edges.filter((edge) => {
    if (edge.edge_kind === 'reference_link' || edge.relation) return true;
    return !tempSkipEdgeKeys.has(`${edge.from}\0${edge.to}\0${edge.id}`);
  });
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
      restoredIdSet.has(node.id) &&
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

  const fullyCovered = matched.some(({ entry }) =>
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
