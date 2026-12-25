import {
  cleanCardTag,
  normalizeLatexInput,
  utf16OffsetToCodePoint,
  type CardKind,
} from './types.ts';

export type DesktopStudySpawnKind = 'source' | 'fact' | 'formula' | 'conclusion' | 'con';

export interface ExactCodePointSelection {
  quote: string;
  start: number;
  end: number;
}

export interface DesktopExcerptSpawnPayload {
  spawnCardKind: DesktopStudySpawnKind;
  spawnLabel: string;
  spawnTag: string;
  spawnLatex?: string;
}

export interface DistilledQaCandidateSpec {
  kind: CardKind;
  tag: string;
  icon: string;
  label: string;
  note: string;
  latex?: string;
}

export function extractLatexFromSelection(text: string): string {
  const displayMatch = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]/.exec(text);
  if (displayMatch) {
    return normalizeLatexInput(displayMatch[1] ?? displayMatch[2] ?? '');
  }
  const inlineMatch = /\$([^$\n]{2,240})\$|\\\(([^\n]{2,240})\\\)/.exec(text);
  if (inlineMatch) {
    return normalizeLatexInput(inlineMatch[1] ?? inlineMatch[2] ?? '');
  }
  if (/\\[a-zA-Z]+\{|[=<>_^{}]/.test(text)) {
    const candidateLine =
      text
        .split(/\r?\n/)
        .map((l) => l.trim())
        .find((l) => l.length >= 3 && /[=\\]/.test(l)) ?? text.trim();
    return normalizeLatexInput(candidateLine.slice(0, 220));
  }
  return '';
}

/**
 * 基于 DOM Selection 在全文中的近似 UTF-16 起点，从所有重复出现位置中锁定距离最近的一次，
 * 并精确转换为 Unicode 码点半开区间 `[start, end)`（严格保证 `Array.from(fullText).slice(start, end).join('') === quote`）。
 */
export function resolveExactSelectionCodePointSpan(
  fullText: string,
  rawSelection: string,
  approxUtf16Start: number,
  maxCodePoints = 400,
): ExactCodePointSelection | null {
  const trimmed = rawSelection.trim();
  const points = Array.from(trimmed);
  if (points.length < 4 || !fullText) return null;

  const clippedPoints = points.slice(0, maxCodePoints);
  const clippedQuote = clippedPoints.join('');

  const clampedApprox = Math.max(0, Math.min(fullText.length, approxUtf16Start));
  let bestUtf16 = -1;
  let bestDist = Number.POSITIVE_INFINITY;
  let searchPos = 0;

  while (searchPos <= fullText.length - clippedQuote.length) {
    const idx = fullText.indexOf(clippedQuote, searchPos);
    if (idx < 0) break;
    const dist = Math.abs(idx - clampedApprox);
    if (dist < bestDist) {
      bestDist = dist;
      bestUtf16 = idx;
      if (dist === 0) break;
    }
    searchPos = idx + 1;
  }

  if (bestUtf16 < 0) return null;

  const cpStart = utf16OffsetToCodePoint(fullText, bestUtf16);
  const cpEnd = cpStart + clippedPoints.length;
  return {
    quote: clippedQuote,
    start: cpStart,
    end: cpEnd,
  };
}

export function findActiveOutlineHeading(
  outline: ReadonlyArray<{ level?: number; heading: string; char_start: number }>,
  codePointOffset: number,
): string | null {
  let matched: string | null = null;
  for (const item of outline) {
    if (item.char_start <= codePointOffset) {
      matched = item.heading;
    } else {
      break;
    }
  }
  return matched;
}

export function buildDesktopExcerptPayload(params: {
  quote: string;
  docTitle: string;
  heading?: string | null;
  targetKind: DesktopStudySpawnKind;
}): DesktopExcerptSpawnPayload {
  const { quote, docTitle, heading, targetKind } = params;
  const defaultTags: Record<DesktopStudySpawnKind, string> = {
    source: '文献源',
    fact: '文献要点',
    formula: '核心公式',
    conclusion: '精读结论',
    con: '边界风险',
  };
  const spawnTag = cleanCardTag(heading ?? '') || defaultTags[targetKind];

  if (targetKind === 'source') {
    const cleanQ = quote.replace(/\s+/g, ' ').trim();
    return {
      spawnCardKind: 'source',
      spawnLabel: cleanQ ? `摘录：${cleanQ.slice(0, 26)}` : docTitle.slice(0, 42),
      spawnTag,
    };
  }

  const stripped = quote
    .replace(/\$\$[\s\S]*?\$\$/g, ' ')
    .replace(/\$[^$\n]+\$/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  const firstSentence = stripped.split(/(?<=[。！？.!?;；])/)[0]?.trim() || stripped;
  const baseHeadline = firstSentence.slice(0, 78);
  const cleanHeading = (heading ?? '').trim();
  const spawnLabel =
    cleanHeading && baseHeadline && !baseHeadline.startsWith(cleanHeading.slice(0, 8))
      ? `${cleanHeading.slice(0, 22)}：${baseHeadline}`.slice(0, 120)
      : (baseHeadline || cleanHeading || `${docTitle.slice(0, 28)} 核心摘录`).slice(0, 120);

  const extractedLatex = targetKind === 'formula' ? extractLatexFromSelection(quote) : '';
  return {
    spawnCardKind: targetKind,
    spawnLabel,
    spawnTag,
    ...(extractedLatex ? { spawnLatex: extractedLatex } : {}),
  };
}

/**
 * 将「卡片提问」中的 AI 回复提炼为一张虚线待确认候选子卡（`stage: 'candidate'`）：
 * - 保持对话默认纯只读不改卡，仅在用户主动点击「↘ 转为候选子卡」时触发；
 * - 自动识别公式、风险盲区或脉络结论类型。
 */
export function summarizeAssistantAnswerForCandidateCard(
  answerText: string,
  questionText: string,
): DistilledQaCandidateSpec {
  const cleanAnswer = answerText.replace(/\*\*([^*]+)\*\*/g, '$1').trim();
  const latex = extractLatexFromSelection(answerText);
  const lines = cleanAnswer
    .split(/\r?\n/)
    .map((l) => l.replace(/^[-*•\d.)\s]+/, '').trim())
    .filter((l) => l.length >= 4);

  const headline = (lines[0] ?? cleanAnswer).replace(/\s+/g, ' ').slice(0, 92) || '卡片问答提炼要点';
  const qLower = `${questionText} ${headline}`.toLowerCase();

  let kind: CardKind = 'conclusion';
  let tag = '问答提炼';
  let icon = '💡';
  if (latex && (/\$\$|\\frac|\\sum|\\mathcal/.test(answerText) || /公式|推导|复杂度/.test(qLower))) {
    kind = 'formula';
    tag = '问答公式';
    icon = '∑';
  } else if (/盲区|风险|缺陷|反例|踩坑|瓶颈|隐患/.test(qLower)) {
    kind = 'con';
    tag = '潜在盲区';
    icon = '⚠️';
  } else if (/行动|下一步|验证|排查|实验/.test(qLower)) {
    kind = 'action';
    tag = '验证行动';
    icon = '🎯';
  }

  const cleanQ = questionText.replace(/\s+/g, ' ').trim().slice(0, 64);
  const bodySummary = cleanAnswer.replace(/\s+/g, ' ').slice(0, 260);
  const note = cleanQ ? `提问「${cleanQ}」：${bodySummary}`.slice(0, 340) : bodySummary.slice(0, 340);

  return {
    kind,
    tag,
    icon,
    label: headline,
    note,
    ...(latex ? { latex } : {}),
  };
}
