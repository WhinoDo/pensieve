/**
 * 模板 v1 本地解析：与 server/template.py 同一套规则的前端镜像。
 * 只用于即时结构提示，不调用模型、不改写用户文本。
 */

export const TEMPLATE_VERSION = 'diary-template/1';

const BLOCK_HEADER_RE = /^[ \t]*(?:【([^】]+)】|#{1,3}[ \t]+(.+?))[ \t]*$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const FIELD_RE = /^[ \t]*([^：:]{1,20})[ \t]*[：:][ \t]*(.*)$/;

const BLOCK_ALIASES: Record<string, string> = {
  开头: '开头', header: '开头', start: '开头',
  状态: '状态', status: '状态', state: '状态',
  内容: '内容', content: '内容', body: '内容',
};

const FIELD_ALIASES: Record<string, string> = {
  日期: '日期', date: '日期',
  一句话: '一句话', summary: '一句话', one_liner: '一句话',
  精力: '精力', energy: '精力',
  心情: '心情', mood: '心情',
};

const REQUIRED_BLOCKS = ['开头', '状态', '内容'] as const;

/** 本地时区的 YYYY-MM-DD：toISOString 按 UTC 取日期，东八区凌晨会拿到昨天。 */
function todayLocal(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** 校验真实存在的日历日期（与 server/template.py 的 date.fromisoformat 对齐）。 */
function isCalendarDate(value: string): boolean {
  const [y, m, d] = value.split('-').map(Number);
  if (y === undefined || m === undefined || d === undefined) return false;
  const date = new Date(y, m - 1, d);
  return date.getFullYear() === y && date.getMonth() === m - 1 && date.getDate() === d;
}

export type TemplateBlock = {
  name: string;
  start: number;
  end: number;
  headerLine: number;
  fields: Record<string, string>;
};

export type TemplateParse = {
  templateVersion: string;
  date: string | null;
  fields: Record<string, string>;
  contentText: string;
  hasRequiredBlocks: boolean;
  structureHints: string[];
  blocks: TemplateBlock[];
};

function normalizeHeader(raw: string): string {
  const key = raw.trim().toLowerCase();
  return BLOCK_ALIASES[key] ?? BLOCK_ALIASES[raw.trim()] ?? raw.trim();
}

function normalizeField(raw: string): string {
  const stripped = raw.trim();
  return FIELD_ALIASES[stripped] ?? FIELD_ALIASES[stripped.toLowerCase()] ?? stripped;
}

export function defaultTemplate(today?: string): string {
  const date = today ?? todayLocal();
  return `【开头】\n日期：${date}\n一句话：\n\n【状态】\n精力：\n心情：\n\n【内容】\n\n`;
}

export function parseTemplate(text: string): TemplateParse {
  const result: TemplateParse = {
    templateVersion: TEMPLATE_VERSION,
    date: null,
    fields: {},
    contentText: '',
    hasRequiredBlocks: false,
    structureHints: [],
    blocks: [],
  };
  if (!text.trim()) {
    result.structureHints.push('内容为空');
    return result;
  }

  const lines = text.split('\n');
  const headerIndices: Array<{ index: number; name: string }> = [];
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (line === undefined) continue;
    const match = BLOCK_HEADER_RE.exec(line);
    if (!match) continue;
    const raw = (match[1] ?? match[2] ?? '').trim();
    if (!raw) continue;
    headerIndices.push({ index: i, name: normalizeHeader(raw) });
  }

  if (headerIndices.length === 0) {
    result.structureHints.push('缺少【开头】【状态】【内容】分块标题');
    result.contentText = text;
    return result;
  }

  for (let i = 0; i < headerIndices.length; i += 1) {
    const header = headerIndices[i];
    if (!header) continue;
    const { index: hIdx, name } = header;
    const next = headerIndices[i + 1];
    const endLine = next ? next.index : lines.length;
    const block: TemplateBlock = {
      name,
      start: hIdx,
      end: endLine,
      headerLine: hIdx + 1,
      fields: {},
    };
    for (let j = hIdx + 1; j < endLine; j += 1) {
      const line = lines[j];
      if (line === undefined) continue;
      // 与 server 对齐：字段行只在【开头】/【状态】块识别，
      // 【内容】里的“心情：…”这类冒号行不能覆盖规范字段
      if (name !== '开头' && name !== '状态') continue;
      const fieldMatch = FIELD_RE.exec(line);
      if (fieldMatch && line.trim() && !line.trim().startsWith('-')) {
        const rawKey = fieldMatch[1];
        const rawValue = fieldMatch[2];
        if (rawKey === undefined) continue;
        const key = normalizeField(rawKey);
        const value = (rawValue ?? '').trim();
        block.fields[key] = value;
        result.fields[key] = value;
      }
    }
    result.blocks.push(block);
  }

  const dateValue = result.fields['日期'];
  if (dateValue) {
    if (!DATE_RE.test(dateValue)) {
      result.structureHints.push('日期格式需是 YYYY-MM-DD');
    } else if (!isCalendarDate(dateValue)) {
      result.structureHints.push(`日期不存在：${dateValue}`);
    } else {
      result.date = dateValue;
    }
  }

  for (const block of result.blocks) {
    if (block.name === '内容') {
      result.contentText = lines.slice(block.start + 1, block.end).join('\n').trim();
    }
  }

  const present = new Set(result.blocks.map((b) => b.name));
  const missing = REQUIRED_BLOCKS.filter((name) => !present.has(name));
  if (missing.length > 0) {
    result.structureHints.push(`缺少分块：${missing.map((m) => `【${m}】`).join('、')}`);
  }
  for (const name of REQUIRED_BLOCKS) {
    const count = result.blocks.filter((b) => b.name === name).length;
    if (count > 1) result.structureHints.push(`重复的【${name}】分块`);
  }
  const unknown = result.blocks.filter((b) => !(REQUIRED_BLOCKS as readonly string[]).includes(b.name));
  if (unknown.length > 0) {
    result.structureHints.push(`未识别的分块：${unknown.map((b) => b.name).join('、')}`);
  }
  if (present.has('内容') && !result.contentText.trim()) {
    result.structureHints.push('【内容】为空，正式整理需要实际文本');
  }

  result.hasRequiredBlocks = missing.length === 0;
  return result;
}

export function isSubmittable(text: string): { ok: boolean; problems: string[] } {
  const parsed = parseTemplate(text);
  const problems = [...parsed.structureHints];
  if (!parsed.hasRequiredBlocks) return { ok: false, problems };
  if (!parsed.date) problems.push('缺少有效日期');
  if (!parsed.contentText.trim()) problems.push('缺少实际内容');
  const ok = parsed.hasRequiredBlocks && Boolean(parsed.date) && Boolean(parsed.contentText.trim());
  return { ok, problems };
}

export function repairStructure(text: string, today?: string): string {
  const parsed = parseTemplate(text);
  // 与 server/template.py 对齐：三块齐全时原文返回（日期问题由提示处理），
  // 否则会把整段原文再拼进新骨架，造成标题重复。
  if (parsed.hasRequiredBlocks) return text;
  const dateValue = parsed.date ?? today ?? todayLocal();
  const header = [
    '【开头】',
    `日期：${dateValue}`,
    `一句话：${parsed.fields['一句话'] ?? ''}`,
    '',
    '【状态】',
    `精力：${parsed.fields['精力'] ?? ''}`,
    `心情：${parsed.fields['心情'] ?? ''}`,
    '',
    '【内容】',
  ];
  // 已有分块（标题已存在）时不把原文整段回填【内容】；仅完全未分块时收拢原文。
  const content = parsed.contentText.trim() || (parsed.blocks.length > 0 ? '' : text.trim());
  return `${header.join('\n')}\n${content}\n`;
}
