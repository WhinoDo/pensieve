import { nonWhitespaceLength } from './prune.ts';
import type { ThinkingRuntimeMode } from './types.ts';

export const DEBOUNCE_CLOSED_MS = 420;
export const DEBOUNCE_OPEN_CLAUSE_MS = 1200;
export const DEBOUNCE_CLOUD_CLOSED_MS = 1200;
export const DEBOUNCE_CLOUD_OPEN_CLAUSE_MS = 2000;
export const CLOUD_MIN_INCREMENTAL_CHARS = 4;

const SENTENCE_END_RE = /[。！？!?；;\n]$/;
const CLAUSE_SPLIT_RE = /[，,、。！？!?；;\n]+/;
const OPEN_TRAIL_PHRASES = [
  '包括', '如何', '怎么', '怎样', '借助', '通过', '利用', '使用', '采用',
  '关于', '对于', '针对', '围绕', '基于', '以及', '并且', '或者', '还是',
  '如果', '假如', '要是', '虽然', '尽管', '因为', '由于', '所以', '因此',
  '但是', '然而', '不过', '比如', '例如', '像是', '是否', '能否',
  '准备', '打算', '正在', '需要', '想要', '希望', '以便', '为了',
];
const OPEN_TRAIL_SINGLE_RE = /[把将与和及对向从在被让由或且的地得（([【「『《“"]$/;

export interface DebounceRuntimeHint {
  runtimeMode?: ThinkingRuntimeMode;
  primaryIsLocal?: boolean;
}

export function isCloudPrimaryRuntime(hint?: DebounceRuntimeHint): boolean {
  if (!hint) return false;
  if (hint.runtimeMode === 'cloud_api') return true;
  if (hint.primaryIsLocal === false && hint.runtimeMode !== 'mock') return true;
  return false;
}

/**
 * 双速自适应停笔防抖（按本地 SGLang / 公网云端 API 自动分档）：
 * - 本地 SGLang / 混合态（主模型在本地）：句末闭合 420ms 极速触发，悬空半句 1200ms 缓冲等待续写；
 * - 公网云端 API 主模型态：句末闭合放宽至 1200ms，悬空半句放宽至 2000ms，减少半句 abort() 造成的 Token 浪费。
 */
export function computeThinkingDebounceMs(
  text: string,
  hint?: DebounceRuntimeHint,
): number {
  const cloud = isCloudPrimaryRuntime(hint);
  const closedMs = cloud ? DEBOUNCE_CLOUD_CLOSED_MS : DEBOUNCE_CLOSED_MS;
  const openClauseMs = cloud ? DEBOUNCE_CLOUD_OPEN_CLAUSE_MS : DEBOUNCE_OPEN_CLAUSE_MS;

  const trimmed = text.trimEnd();
  if (!trimmed) return 350;
  if (SENTENCE_END_RE.test(trimmed)) return closedMs;
  if (/[，,]$/.test(trimmed)) {
    const beforeComma = trimmed.slice(0, -1).split(CLAUSE_SPLIT_RE).pop()?.trim() ?? '';
    return nonWhitespaceLength(beforeComma) >= 10 ? closedMs : openClauseMs;
  }
  const trailingClause = trimmed.split(CLAUSE_SPLIT_RE).pop()?.trim() ?? '';
  const compact = trailingClause.replace(/\s+/g, '');
  if (
    nonWhitespaceLength(compact) < 12 ||
    OPEN_TRAIL_SINGLE_RE.test(compact) ||
    OPEN_TRAIL_PHRASES.some((phrase) => compact.endsWith(phrase))
  ) {
    return openClauseMs;
  }
  return closedMs;
}

/**
 * 云端 API 主模型下对极短纯追加片段做节流，避免每敲 1–3 个字就重发整包上下文：
 * - 本地 SGLang / Mock 模式恒不节流；
 * - 首次建图（尚无节点）、存在正文删改、或刚落句末标点且至少新增 2 字时放行；
 * - 其余云端纯追加需累计达到 >= 4 个非空白字符后触发同步。
 */
export function shouldDeferCloudIncrementalSync(params: {
  text: string;
  addedChars: number;
  hasExistingNodes: boolean;
  hasRemovalOrEdit: boolean;
  canRestoreTombstone: boolean;
  hint?: DebounceRuntimeHint;
}): boolean {
  if (!isCloudPrimaryRuntime(params.hint)) return false;
  if (!params.hasExistingNodes || params.hasRemovalOrEdit || params.canRestoreTombstone) {
    return false;
  }
  const trimmed = params.text.trimEnd();
  if (SENTENCE_END_RE.test(trimmed) && params.addedChars >= 2) {
    return false;
  }
  return params.addedChars < CLOUD_MIN_INCREMENTAL_CHARS;
}
