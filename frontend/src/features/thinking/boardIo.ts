import {
  buildGraphSvgMarkup,
  buildSvgDataUrl,
  exportGraphAsSvgOrPng,
  formatSvgBadge,
  sanitizeFileStem,
  triggerBlobDownload,
  type ExportSvgOrPngResult,
  type RenderSvgOptions,
  type SvgExportTheme,
} from './boardSvgExport.ts';
import {
  cleanCardIcon,
  DEV_STATUS_META,
  getCardDisplayMeta,
  getCardMeta,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export {
  buildGraphSvgMarkup,
  buildSvgDataUrl,
  exportGraphAsSvgOrPng,
  formatSvgBadge,
  sanitizeFileStem,
  triggerBlobDownload,
  type ExportSvgOrPngResult,
  type RenderSvgOptions,
  type SvgExportTheme,
};

export type BoardExportFormat =
  | 'dossier'
  | 'md'
  | 'xmind'
  | 'canvas'
  | 'opml'
  | 'mermaid'
  | 'json'
  | 'svg'
  | 'png';

export type PreviewableExportFormat = 'dossier' | 'md' | 'mermaid' | 'svg';

export const BOARD_IMPORT_ACCEPT =
  '.md,.markdown,.txt,.xmind,.canvas,.opml,.xml,.json,text/plain,text/markdown,application/json,application/xml,application/zip';

export const BOARD_EXPORT_OPTIONS: ReadonlyArray<{
  format: BoardExportFormat;
  label: string;
  desc: string;
  group: 'data' | 'visual';
  previewable?: boolean;
}> = [
  {
    format: 'dossier',
    label: '研究汇编 (.dossier.md)',
    desc: '结论速览 + 公式 + 文献脚注',
    group: 'data',
    previewable: true,
  },
  { format: 'md', label: 'Markdown (.md)', desc: '无损往返层级大纲', group: 'data', previewable: true },
  { format: 'xmind', label: 'XMind (.xmind)', desc: 'XMind / MindNode 可编辑', group: 'data' },
  { format: 'canvas', label: 'Obsidian (.canvas)', desc: '保留 2D 坐标与关联边', group: 'data' },
  { format: 'opml', label: 'OPML (.opml)', desc: '通用思维大纲交换', group: 'data' },
  { format: 'mermaid', label: 'Mermaid (.mmd)', desc: 'Git / 技术文档流程图', group: 'data', previewable: true },
  { format: 'json', label: '原生无损包 (.json)', desc: '跨机/插件完整迁移', group: 'data' },
  { format: 'svg', label: '自适应矢量图 (.svg)', desc: '明暗自适应汇报插图', group: 'visual', previewable: true },
  { format: 'png', label: '高清位图 (.png)', desc: '2x 分辨率直接贴图', group: 'visual' },
];

export interface ReadImportFileResult {
  filename: string;
  format: 'auto' | 'json' | 'md' | 'xmind' | 'canvas' | 'opml';
  contentText?: string;
  contentBase64?: string;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = '';
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

export async function readBoardImportFile(file: File): Promise<ReadImportFileResult> {
  const lower = file.name.toLowerCase();
  if (lower.endsWith('.xmind')) {
    const buffer = await file.arrayBuffer();
    return {
      filename: file.name,
      format: 'xmind',
      contentBase64: bytesToBase64(new Uint8Array(buffer)),
    };
  }
  const text = await file.text();
  let format: ReadImportFileResult['format'] = 'auto';
  if (lower.endsWith('.pensieve-board.json') || lower.endsWith('.json')) format = 'json';
  else if (lower.endsWith('.canvas')) format = 'canvas';
  else if (lower.endsWith('.opml') || lower.endsWith('.xml')) format = 'opml';
  else if (lower.endsWith('.md') || lower.endsWith('.markdown') || lower.endsWith('.txt')) format = 'md';
  return {
    filename: file.name,
    format,
    contentText: text,
  };
}

export function triggerBase64Download(base64: string, mimeType: string, filename: string): void {
  const raw = atob(base64);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    bytes[i] = raw.charCodeAt(i);
  }
  triggerBlobDownload(new Blob([bytes], { type: mimeType }), filename);
}

function collectAncestorLabels(
  node: ThinkingNode,
  byId: ReadonlyMap<string, ThinkingNode>,
): string[] {
  const chain: string[] = [];
  const seen = new Set<string>([node.id]);
  let cur = node.parent_id;
  while (cur && !seen.has(cur) && byId.has(cur)) {
    seen.add(cur);
    const parent = byId.get(cur)!;
    chain.push(parent.label);
    cur = parent.parent_id;
  }
  chain.reverse();
  return chain;
}

export function buildSelectedNodesContextText(
  nodes: ThinkingNode[],
  boardTitle?: string,
  fullGraph?: ThinkingGraphState,
  options?: { hideEmojiIcons?: boolean },
): string {
  const hideEmoji = Boolean(options?.hideEmojiIcons);
  const lines: string[] = [];
  const byId = new Map<string, ThinkingNode>(
    (fullGraph?.nodes ?? nodes).map((n) => [n.id, n]),
  );
  if (boardTitle) lines.push(`# 来自 Pensieve 思考画板：${boardTitle}`);
  for (const node of nodes) {
    const meta = getCardDisplayMeta(node);
    const defaultIcon = getCardMeta(node.kind).icon;
    const customIcon = hideEmoji ? '' : cleanCardIcon(node.icon);
    const headTag =
      !hideEmoji && customIcon && customIcon !== defaultIcon
        ? `${customIcon} ${meta.badge}`
        : meta.badge;
    const statusLabel =
      node.dev_status && DEV_STATUS_META[node.dev_status]
        ? hideEmoji
          ? ` · ${DEV_STATUS_META[node.dev_status].label}`
          : ` · ${DEV_STATUS_META[node.dev_status].icon}${DEV_STATUS_META[node.dev_status].label}`
        : '';
    lines.push(`- [${headTag}${statusLabel}] ${node.label}`);
    if (fullGraph && nodes.length <= 3) {
      const ancestors = collectAncestorLabels(node, byId);
      if (ancestors.length > 0) {
        lines.push(`  上游因果链：${ancestors.join(' ➔ ')} ➔ ${node.label}`);
      }
    }
    if (node.latex && node.latex.trim()) {
      lines.push(`  $$\n  ${node.latex.trim()}\n  $$`);
    }
    if (node.note && node.note.trim()) {
      lines.push(`  备注：${node.note.trim()}`);
    }
    if (node.ai_review && node.ai_review.trim()) {
      lines.push(`  AI 审视：${node.ai_review.trim()}`);
    }
  }
  return lines.join('\n');
}

export function buildDistilledInboxMarkdown(
  nodes: ThinkingNode[],
  boardTitle: string,
  fullGraph?: ThinkingGraphState,
): { title: string; content: string } {
  const byId = new Map<string, ThinkingNode>(
    (fullGraph?.nodes ?? nodes).map((n) => [n.id, n]),
  );
  const focusSingle = nodes.length === 1 ? nodes[0]! : null;
  const title = focusSingle
    ? `【排障与知识沉淀】${focusSingle.label.slice(0, 60)}`
    : `【思考画板沉淀】${(boardTitle || '技术复盘').slice(0, 60)}`;
  const lines: string[] = [
    `# ${title}`,
    '',
    `> 来源思考画板：${boardTitle || '未命名思考画板'}（旁路知识库沉淀，不污染个人日记）`,
    '',
  ];
  if (focusSingle && fullGraph) {
    const ancestors = collectAncestorLabels(focusSingle, byId);
    if (ancestors.length > 0) {
      lines.push(`## 因果溯源路径`, '', `${ancestors.join(' ➔ ')} ➔ **${focusSingle.label}**`, '');
    }
  }
  lines.push('## 核心语义卡片提炼', '');
  for (const node of nodes) {
    const meta = getCardDisplayMeta(node);
    const ds =
      node.dev_status && DEV_STATUS_META[node.dev_status]
        ? `（${DEV_STATUS_META[node.dev_status].label}）`
        : '';
    lines.push(`### [${meta.badge}] ${node.label}${ds}`);
    if (node.latex && node.latex.trim()) {
      lines.push('', '$$', node.latex.trim(), '$$');
    }
    if (node.note && node.note.trim()) {
      lines.push('', `- **定位与备注**：${node.note.trim()}`);
    }
    if (node.ai_review && node.ai_review.trim()) {
      lines.push('', `- **边界与风险审视**：${node.ai_review.trim()}`);
    }
    lines.push('');
  }
  return { title, content: lines.join('\n').trim() };
}

const MAX_CLIENT_LATEX_CHARS = 600;

function cleanLatexText(raw?: string | null): string {
  let text = (raw ?? '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  if (!text) return '';
  for (let i = 0; i < 2; i += 1) {
    if (text.length >= 4 && text.startsWith('$$') && text.endsWith('$$')) {
      text = text.slice(2, -2).trim();
    } else if (text.length >= 4 && text.startsWith('\\[') && text.endsWith('\\]')) {
      text = text.slice(2, -2).trim();
    } else if (text.length >= 2 && text.startsWith('$') && text.endsWith('$') && !text.includes('\n')) {
      text = text.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return text.slice(0, MAX_CLIENT_LATEX_CHARS);
}

/**
 * 纯前端离线研究汇编报告生成器（与服务端 export_research_dossier 结构一致，供离线沙箱与无服务端预览使用）。
 */
export function buildClientResearchDossier({
  title,
  body = '',
  graph,
  includeCandidates = false,
}: {
  title: string;
  body?: string;
  graph: ThinkingGraphState;
  includeCandidates?: boolean;
}): string {
  const nodes = includeCandidates
    ? graph.nodes
    : graph.nodes.filter((n) => n.stage !== 'candidate' && n.kind !== 'ghost_question');
  const nodeById = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const childrenMap = new Map<string, ThinkingNode[]>();
  const roots: ThinkingNode[] = [];
  const downstream = new Map<string, string[]>();

  for (const node of nodes) {
    if (node.parent_id && nodeById.has(node.parent_id) && node.parent_id !== node.id) {
      const list = childrenMap.get(node.parent_id) ?? [];
      list.push(node);
      childrenMap.set(node.parent_id, list);
      const ds = downstream.get(node.parent_id) ?? [];
      ds.push(node.id);
      downstream.set(node.parent_id, ds);
    } else {
      roots.push(node);
    }
  }
  for (const e of graph.edges) {
    if (nodeById.has(e.from) && nodeById.has(e.to) && e.from !== e.to) {
      const ds = downstream.get(e.from) ?? [];
      ds.push(e.to);
      downstream.set(e.from, ds);
    }
  }

  const openIssueIds = new Set<string>();
  for (const node of nodes) {
    if (node.stage === 'candidate' || node.kind !== 'issue') continue;
    const visited = new Set<string>([node.id]);
    const stack = [...(downstream.get(node.id) ?? [])];
    let resolved = false;
    while (stack.length > 0) {
      const cid = stack.pop()!;
      if (visited.has(cid)) continue;
      visited.add(cid);
      const curr = nodeById.get(cid);
      if (!curr) continue;
      if (curr.stage !== 'candidate' && (curr.kind === 'conclusion' || curr.kind === 'action')) {
        resolved = true;
        break;
      }
      for (const nxt of downstream.get(cid) ?? []) {
        if (!visited.has(nxt)) stack.push(nxt);
      }
    }
    if (!resolved) openIssueIds.add(node.id);
  }

  const footnotes: Array<[string, string]> = [];
  const nodeFns = new Map<string, string[]>();
  let refIdx = 0;
  let evIdx = 0;
  for (const n of nodes) {
    if (n.kind === 'source') {
      refIdx += 1;
      const fid = `ref-${refIdx}`;
      const noteTail = n.note?.trim() ? ` — “${n.note.trim().slice(0, 160)}”` : '';
      footnotes.push([fid, `**《${n.label.trim()}》**（文献源节点）${noteTail}`]);
      nodeFns.set(n.id, [...(nodeFns.get(n.id) ?? []), fid]);
    }
    if (n.evidence?.quote?.trim()) {
      evIdx += 1;
      const fid = `ev-${evIdx}`;
      footnotes.push([
        fid,
        `思考原文锚点 \`[${n.evidence.start}..${n.evidence.end})\` — “${n.evidence.quote.trim().slice(0, 160)}”`,
      ]);
      nodeFns.set(n.id, [...(nodeFns.get(n.id) ?? []), fid]);
    }
  }
  const fnSuffix = (nid: string): string => {
    const list = nodeFns.get(nid);
    return list && list.length > 0 ? ' ' + list.map((f) => `[^${f}]`).join('') : '';
  };

  const conclusions = nodes.filter((n) => n.stage !== 'candidate' && n.kind === 'conclusion');
  const formulas = nodes.filter(
    (n) => n.stage !== 'candidate' && Boolean(cleanLatexText(n.latex)),
  );
  const openIssues = nodes.filter((n) => openIssueIds.has(n.id));
  const actions = nodes.filter((n) => n.stage !== 'candidate' && n.kind === 'action');
  const cleanTitle = (title || '思考画板研究汇编').trim() || '思考画板研究汇编';

  const lines: string[] = [
    `# ${cleanTitle}`,
    '',
    `> **Pensieve 研究与排障汇编** · 语义卡片 **${nodes.length}** 张 · 核心结论 **${conclusions.length}** 条 · 公式推导 **${formulas.length}** 处 · 待闭环议题 **${openIssues.length}** 项 · 参考文献 **${refIdx}** 篇`,
    '',
  ];

  if (conclusions.length > 0 || formulas.length > 0) {
    lines.push('## 一、核心结论与公式速览', '');
    for (const c of conclusions) {
      const meta = getCardDisplayMeta(c);
      lines.push(`- 💡 **[${meta.badge}]** ${c.label}${fnSuffix(c.id)}`);
      const cLatex = cleanLatexText(c.latex);
      if (cLatex) {
        lines.push('  $$', ...cLatex.split('\n').map((fl) => `  ${fl}`), '  $$');
      }
    }
    for (const f of formulas) {
      if (f.kind === 'conclusion') continue;
      const meta = getCardDisplayMeta(f);
      lines.push(`- ∑ **[${meta.badge}]** ${f.label}${fnSuffix(f.id)}`);
      const fLatex = cleanLatexText(f.latex);
      if (fLatex) {
        lines.push('  $$', ...fLatex.split('\n').map((fl) => `  ${fl}`), '  $$');
      }
    }
    lines.push('');
  }

  if (openIssues.length > 0 || actions.length > 0) {
    lines.push('## 二、待闭环议题与行动清单', '');
    for (const oi of openIssues) {
      lines.push(`- [ ] ⚠️ **[待闭环议题]** ${oi.label}${fnSuffix(oi.id)}`);
    }
    for (const act of actions) {
      lines.push(`- [ ] ✅ **[行动]** ${act.label}${fnSuffix(act.id)}`);
    }
    lines.push('');
  }

  if (roots.length > 0) {
    lines.push('## 三、完整论证与推导脉络', '');
    const emit = (node: ThinkingNode, depth: number) => {
      const meta = getCardDisplayMeta(node);
      const openFlag = openIssueIds.has(node.id) ? ' · ⚠️ 待闭环' : '';
      const head = `${meta.icon} [${meta.badge}${openFlag}]`.trim();
      if (depth === 0) {
        lines.push(`### ${head} ${node.label}${fnSuffix(node.id)}`);
      } else {
        const indent = '  '.repeat(depth - 1);
        const marker = node.kind === 'action' ? '- [ ] ' : '- ';
        lines.push(`${indent}${marker}**${head}** ${node.label}${fnSuffix(node.id)}`);
      }
      const inner = '  '.repeat(depth);
      const nLatex = cleanLatexText(node.latex);
      if (nLatex) {
        lines.push(`${inner}$$`, ...nLatex.split('\n').map((ml) => `${inner}${ml}`), `${inner}$$`);
      }
      if (node.note?.trim()) {
        for (const nl of node.note.split('\n')) {
          if (nl.trim()) lines.push(`${inner}> ${nl.trim()}`);
        }
      }
      if (depth === 0) lines.push('');
      for (const child of childrenMap.get(node.id) ?? []) {
        emit(child, depth + 1);
      }
    };
    for (const r of roots) emit(r, 0);
  }

  if (body.trim()) {
    lines.push('## 四、原始思考正文快照', '', body.trim(), '');
  }
  if (footnotes.length > 0) {
    lines.push(`## ${body.trim() ? '五' : '四'}、参考文献与原文证据索引`, '');
    for (const [fid, ftxt] of footnotes) {
      lines.push(`[^${fid}]: ${ftxt}`);
    }
    lines.push('');
  }
  return lines.join('\n');
}
