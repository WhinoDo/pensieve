import type {
  CardKind,
  ConfirmedMemoryItem,
  GlossaryEntry,
  KbMode,
} from './types.ts';

export const PROFILE_PREFIX_MAX_CHARS = 650;
const MAX_ROLE_CHARS = 600;
const MAX_PREFS_CHARS = 600;
const MAX_GLOSSARY_ITEMS = 80;
const MAX_TERM_CHARS = 60;
const MAX_DEF_CHARS = 200;

export interface MemoryContextChunkHit {
  doc_id: string;
  title: string;
  heading: string;
  snippet: string;
  score: number;
}

export interface MemorySidecarPreviewItem {
  ref_id: string;
  source_type: 'dataset_item' | 'diary_revision' | 'inbox_document';
  source_id: string;
  title: string;
  snippet: string;
  full_excerpt: string;
  score: number;
  created_at: string;
  diary_date?: string | null;
  doc_id?: string | null;
  kb_mode?: string | null;
  item_kind?: string | null;
  heading?: string | null;
}

export interface MemoryRecallPreviewResult {
  query: string;
  profile_enabled: boolean;
  profile_chars: number;
  profile_budget_max: number;
  compiled_profile: string;
  kb_counts: Record<KbMode, number>;
  context_chunks: MemoryContextChunkHit[];
  sidecar_items: MemorySidecarPreviewItem[];
}

export interface LiveProfileCompilation {
  compiled: string;
  rawChars: number;
  usedChars: number;
  budgetMax: number;
  truncated: boolean;
  usageRatio: number;
}

export type SidecarProvenanceAction =
  | {
      kind: 'reader';
      docId: string;
      label: string;
      highlightQuote: string;
    }
  | {
      kind: 'route';
      route: string;
      label: string;
    };

export interface SidecarProvenanceInspection {
  fullExcerpt: string;
  hasExtendedExcerpt: boolean;
  heading: string | null;
  kbModeLabel: string | null;
  action: SidecarProvenanceAction | null;
}

export interface RecalledCandidateCardSpec {
  kind: CardKind;
  tag: string;
  icon: string;
  label: string;
  note: string;
}

function cleanMultiline(raw: string, maxLen: number): string {
  const lines = raw
    .replace(/\r\n/g, '\n')
    .split('\n')
    .map((line) => line.replace(/[ \t]+/g, ' ').trim())
    .filter(Boolean);
  return lines.join('\n').slice(0, maxLen);
}

/**
 * 与后端 `compile_personal_profile_block` 保持逐字一致的客户端实时前缀编译器，
 * 供用户在编辑角色、术语表、拆解偏好或长期记忆开关时 0ms 预览 650 字 RadixAttention 前缀预算。
 */
export function compileLiveProfilePreview(params: {
  enabled: boolean;
  roleContext: string;
  glossary: ReadonlyArray<GlossaryEntry>;
  splittingPrefs: string;
  autoMergeMemories: boolean;
  confirmedMemories: ReadonlyArray<ConfirmedMemoryItem>;
  maxChars?: number;
}): LiveProfileCompilation {
  const budgetMax = params.maxChars ?? PROFILE_PREFIX_MAX_CHARS;
  if (!params.enabled) {
    return {
      compiled: '',
      rawChars: 0,
      usedChars: 0,
      budgetMax,
      truncated: false,
      usageRatio: 0,
    };
  }

  const role = cleanMultiline(params.roleContext, MAX_ROLE_CHARS);
  const prefs = cleanMultiline(params.splittingPrefs, MAX_PREFS_CHARS);

  const dedupGlossary: GlossaryEntry[] = [];
  const seenTerms = new Set<string>();
  for (const item of params.glossary) {
    const term = item.term.replace(/\s+/g, ' ').trim().slice(0, MAX_TERM_CHARS);
    if (!term) continue;
    const lower = term.toLowerCase();
    if (seenTerms.has(lower)) continue;
    seenTerms.add(lower);
    const definition = item.definition.replace(/\s+/g, ' ').trim().slice(0, MAX_DEF_CHARS);
    dedupGlossary.push({ term, definition });
    if (dedupGlossary.length >= MAX_GLOSSARY_ITEMS) break;
  }

  const sections: string[] = [];
  if (role) {
    sections.push(`角色与工作背景：${role}`);
  }
  if (dedupGlossary.length > 0) {
    const termsText = dedupGlossary
      .map((item) => (item.definition ? `${item.term}（${item.definition}）` : item.term))
      .join('；');
    sections.push(`常用术语表：${termsText}`);
  }
  if (prefs) {
    sections.push(`拆解角度与粒度偏好：${prefs}`);
  }
  if (params.autoMergeMemories && params.confirmedMemories.length > 0) {
    const top8 = params.confirmedMemories.slice(0, 8).slice().sort((a, b) => {
      if (a.kind !== b.kind) return a.kind < b.kind ? -1 : 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    const memText = top8.map((m) => m.text).join('；');
    if (memText) {
      sections.push(`已确认的长期个人事实与偏好：${memText}`);
    }
  }

  if (sections.length === 0) {
    return {
      compiled: '',
      rawChars: 0,
      usedChars: 0,
      budgetMax,
      truncated: false,
      usageRatio: 0,
    };
  }

  const raw = sections.join('\n');
  const rawChars = raw.length;
  const truncated = rawChars > budgetMax;
  const compiled = truncated ? `${raw.slice(0, Math.max(0, budgetMax - 1)).trimEnd()}…` : raw;
  return {
    compiled,
    rawChars,
    usedChars: compiled.length,
    budgetMax,
    truncated,
    usageRatio: Math.min(1, rawChars / Math.max(1, budgetMax)),
  };
}

/**
 * 解析卡片右上角 `📎` 旁路历史参考或召回预演条目的完整语境与一键溯源动作。
 */
export function inspectSidecarProvenance(input: {
  source_type: string;
  source_id: string;
  snippet: string;
  full_excerpt?: string;
  metadata?: Record<string, unknown>;
}): SidecarProvenanceInspection {
  const meta = input.metadata ?? {};
  const metaExcerpt = typeof meta.full_excerpt === 'string' ? meta.full_excerpt.trim() : '';
  const rawFull = (input.full_excerpt ?? metaExcerpt).trim();
  const fullExcerpt = rawFull.length > input.snippet.trim().length ? rawFull : input.snippet.trim();
  const hasExtendedExcerpt = fullExcerpt.length > input.snippet.trim().length + 12;

  const heading =
    typeof meta.heading === 'string' && meta.heading.trim() ? meta.heading.trim() : null;

  const rawMode = typeof meta.kb_mode === 'string' ? meta.kb_mode : null;
  const kbModeLabel =
    rawMode === 'context'
      ? '背景注入'
      : rawMode === 'sidecar'
        ? '仅旁路'
        : rawMode === 'off'
          ? '已停用'
          : null;

  let action: SidecarProvenanceAction | null = null;
  if (input.source_type === 'inbox_document' && input.source_id.trim()) {
    action = {
      kind: 'reader',
      docId: input.source_id.trim(),
      label: '📖 阅读原文',
      highlightQuote: input.snippet.replace(/^…|…$/g, '').trim(),
    };
  } else if (input.source_type === 'diary_revision') {
    const diaryDate =
      typeof meta.diary_date === 'string' && meta.diary_date.trim()
        ? meta.diary_date.trim()
        : null;
    if (diaryDate) {
      action = {
        kind: 'route',
        route: `/write?date=${encodeURIComponent(diaryDate)}`,
        label: `↗ ${diaryDate} 日记`,
      };
    }
  } else if (input.source_type === 'dataset_item') {
    action = {
      kind: 'route',
      route: '/answer',
      label: '↗ 已沉淀条目',
    };
  }

  return {
    fullExcerpt,
    hasExtendedExcerpt,
    heading,
    kbModeLabel,
    action,
  };
}

/**
 * 将召回预演沙盒命中的长期记忆转化为受控虚线候选卡（`stage='candidate', personalEligible=false`），
 * 严禁未经用户二次采纳直接污染正式个人数据集。
 */
export function buildCandidateCardFromSidecarPreview(
  item: MemorySidecarPreviewItem,
): RecalledCandidateCardSpec {
  const cleanSnippet = item.snippet.replace(/^…|…$/g, '').replace(/\s+/g, ' ').trim();
  if (item.source_type === 'dataset_item') {
    const isPref = item.item_kind === 'preference';
    return {
      kind: isPref ? 'conclusion' : 'fact',
      tag: isPref ? '已确认偏好' : '已确认事实',
      icon: isPref ? '⭐' : '📌',
      label: (cleanSnippet || item.title).slice(0, 88),
      note: `召回自个人长期记忆（${item.created_at.slice(0, 10) || '已确认'}）：\n${item.full_excerpt.slice(0, 260)}`,
    };
  }
  if (item.source_type === 'diary_revision') {
    return {
      kind: 'fact',
      tag: item.diary_date ? `${item.diary_date} 经验` : '历史日记',
      icon: '🕰️',
      label: (cleanSnippet || item.title).slice(0, 88),
      note: `召回自《${item.title}》：\n${item.full_excerpt.slice(0, 260)}`,
    };
  }
  return {
    kind: 'fact',
    tag: item.heading ? item.heading.slice(0, 18) : '知识库参考',
    icon: '📚',
    label: (cleanSnippet || item.title).slice(0, 88),
    note: `召回自知识库《${item.title}》（${item.kb_mode === 'sidecar' ? '仅旁路' : '背景注入'}）：\n${item.full_excerpt.slice(0, 260)}`,
  };
}
