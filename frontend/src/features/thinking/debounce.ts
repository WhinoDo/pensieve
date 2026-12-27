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
  '从而', '进而', '导致', '使得', '来自', '成为', '直至', '乃至', '甚至',
];
const OPEN_TRAIL_SINGLE_RE = /[把将与和及对向从在被让由或且的地得（([【「『《“"]$/;
const OPEN_TRAIL_VERB_COMP_RE =
  /(?:(?:迁移|切换|转移|回退|回滚|降级|升级|扩展|缩放|路由|映射|写入|同步|推送|发布|部署|加载|绑定|挂载|关联|整合|合并|接入|收敛|下沉|提取|抽离|持久化|落盘|转换|转化|调整|变更|替换|归属|分配|划分|定位|锚定|拉|推|引|加|并|合|拆|分|调|配|升|降|搬|挪|切|迁|移|转|改|换|放|连|接|导|存|写|传|退|回|落|沉)[到至]|(?:改|换|变|转|设|定|视|列|选|升级|降级|替换|切换|重构|拆分|合并|定义|配置|修改|调整|设置|指定|归类|划分|转换|转化|抽象|封装|演变|演进|退化|优化|重写|改写|简化)[为成]|(?<![有无所])作为|(?:发|传|交|留|转|还|分|配|提供|分配|推送|发送|返回|暴露|委托|授权|下发|同步|转发|透传|移交)给|(?:用|属|源|位|处|关|对|基|限|归|倾向|等同|相当|优|劣|大|小|等|高|低|来自|借助|依赖|受限|归因|立足|着眼|致力)于)$/;
const COMPLETE_TRAILING_WORDS_ON_SINGLE_CHAR = [
  '落地', '本地', '场地', '基地', '目的地', '实地', '原地', '土地', '当地', '各地', '异地', '余地',
  '目的', '标的', '存在', '饱和', '总和', '理由', '自由', '方向', '倾向', '导向', '走向',
  '反对', '应对', '核对', '比对', '校对', '配对', '参与', '普及', '心得', '所得',
];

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
  const openSingleTrail =
    OPEN_TRAIL_SINGLE_RE.test(compact) &&
    !COMPLETE_TRAILING_WORDS_ON_SINGLE_CHAR.some((word) => compact.endsWith(word));
  if (
    nonWhitespaceLength(compact) < 12 ||
    openSingleTrail ||
    OPEN_TRAIL_VERB_COMP_RE.test(compact) ||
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
