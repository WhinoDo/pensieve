import {
  CARD_HEIGHT,
  CARD_WIDTH,
  computeAutoForestLayout,
  filterVisibleGraph,
} from './layout.ts';
import {
  getCardMeta,
  type CardKind,
  type LayoutMode,
  type PinnedPositionMap,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export type BoardExportFormat =
  | 'md'
  | 'xmind'
  | 'canvas'
  | 'opml'
  | 'mermaid'
  | 'json'
  | 'svg'
  | 'png';

export const BOARD_IMPORT_ACCEPT = '.md,.markdown,.txt,.xmind,.canvas,.opml,.xml,.json';

export const BOARD_EXPORT_OPTIONS: ReadonlyArray<{
  format: BoardExportFormat;
  label: string;
  desc: string;
  group: 'data' | 'visual';
}> = [
  { format: 'md', label: 'Markdown (.md)', desc: 'PR / 文档层级大纲', group: 'data' },
  { format: 'xmind', label: 'XMind (.xmind)', desc: 'XMind / MindNode 可编辑', group: 'data' },
  { format: 'canvas', label: 'Obsidian (.canvas)', desc: '保留 2D 坐标与关联边', group: 'data' },
  { format: 'opml', label: 'OPML (.opml)', desc: '通用思维大纲交换', group: 'data' },
  { format: 'mermaid', label: 'Mermaid (.mmd)', desc: 'Git / 技术文档流程图', group: 'data' },
  { format: 'json', label: '原生无损包 (.json)', desc: '跨机/插件完整迁移', group: 'data' },
  { format: 'svg', label: '矢量图 (.svg)', desc: '无损缩放汇报插图', group: 'visual' },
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

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function triggerBase64Download(base64: string, mimeType: string, filename: string): void {
  const raw = atob(base64);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    bytes[i] = raw.charCodeAt(i);
  }
  triggerBlobDownload(new Blob([bytes], { type: mimeType }), filename);
}

function escapeXml(raw: string): string {
  return raw
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&apos;');
}

function wrapTextLines(text: string, maxUnits: number, maxLines: number): string[] {
  const cleaned = text.replace(/\s+/g, ' ').trim();
  if (!cleaned) return [''];
  const lines: string[] = [];
  let current = '';
  let units = 0;
  for (const ch of cleaned) {
    const step = ch.charCodeAt(0) > 127 ? 1.85 : 1;
    if (units + step > maxUnits && current.length > 0) {
      lines.push(current);
      if (lines.length === maxLines - 1) {
        const rest = cleaned.slice(lines.join('').length).trim();
        let last = '';
        let lastUnits = 0;
        for (const rch of rest) {
          const rstep = rch.charCodeAt(0) > 127 ? 1.85 : 1;
          if (lastUnits + rstep > maxUnits - 1.5) {
            last += '…';
            break;
          }
          last += rch;
          lastUnits += rstep;
        }
        if (last) lines.push(last);
        return lines;
      }
      current = ch;
      units = step;
    } else {
      current += ch;
      units += step;
    }
  }
  if (current) lines.push(current);
  return lines;
}

const SVG_KIND_COLORS: Record<CardKind, { accent: string; lightFill: string; darkFill: string }> = {
  issue: { accent: '#4f46e5', lightFill: '#eef2ff', darkFill: '#1e1b4b' },
  conclusion: { accent: '#059669', lightFill: '#ecfdf5', darkFill: '#064e3b' },
  formula: { accent: '#0f766e', lightFill: '#f0fdfa', darkFill: '#134e4a' },
  fact: { accent: '#64748b', lightFill: '#f8fafc', darkFill: '#1e293b' },
  action: { accent: '#7c3aed', lightFill: '#f5f3ff', darkFill: '#2e1065' },
  option: { accent: '#0891b2', lightFill: '#ecfeff', darkFill: '#164e63' },
  pro: { accent: '#16a34a', lightFill: '#f0fdf4', darkFill: '#14532d' },
  con: { accent: '#d97706', lightFill: '#fffbeb', darkFill: '#451a03' },
  source: { accent: '#0284c7', lightFill: '#f0f9ff', darkFill: '#0c4a6e' },
  ghost_question: { accent: '#94a3b8', lightFill: '#f8fafc', darkFill: '#1e293b' },
};

export interface RenderSvgOptions {
  graph: ThinkingGraphState;
  title: string;
  pinnedPositions?: PinnedPositionMap;
  layoutMode?: LayoutMode;
  includeCandidates?: boolean;
  dark?: boolean;
}

/**
 * 纯函数生成自包含 SVG（零外部字体、不触发 Canvas 污染，可在沙箱 iframe 内直接导出 SVG/PNG）。
 */
export function buildGraphSvgMarkup({
  graph,
  title,
  pinnedPositions = {},
  layoutMode = 'vertical',
  includeCandidates = false,
  dark = false,
}: RenderSvgOptions): { svg: string; width: number; height: number } {
  const filteredGraph: ThinkingGraphState = includeCandidates
    ? graph
    : {
        nodes: graph.nodes.filter((n) => n.stage !== 'candidate' && n.kind !== 'ghost_question'),
        edges: graph.edges,
      };
  const projection = filterVisibleGraph(filteredGraph, new Set<string>());
  const visible = projection.graph;
  const allowedIds = new Set(visible.nodes.map((n) => n.id));
  const layout = computeAutoForestLayout(visible, layoutMode);

  const positions = new Map<string, { x: number; y: number }>();
  for (const node of visible.nodes) {
    const pinned = pinnedPositions[node.id];
    if (pinned) {
      positions.set(node.id, { x: pinned.x, y: pinned.y });
    } else if (typeof node.x === 'number' && typeof node.y === 'number') {
      positions.set(node.id, { x: node.x, y: node.y });
    } else {
      const auto = layout.autoCoords.get(node.id);
      positions.set(node.id, auto ? { x: auto.x, y: auto.y } : { x: 0, y: 0 });
    }
  }

  let minX = 0;
  let minY = 0;
  let maxX = CARD_WIDTH;
  let maxY = CARD_HEIGHT;
  if (visible.nodes.length > 0) {
    minX = Number.POSITIVE_INFINITY;
    minY = Number.POSITIVE_INFINITY;
    maxX = Number.NEGATIVE_INFINITY;
    maxY = Number.NEGATIVE_INFINITY;
    for (const node of visible.nodes) {
      const pos = positions.get(node.id) ?? { x: 0, y: 0 };
      minX = Math.min(minX, pos.x);
      minY = Math.min(minY, pos.y);
      maxX = Math.max(maxX, pos.x + CARD_WIDTH);
      maxY = Math.max(maxY, pos.y + CARD_HEIGHT);
    }
  }

  const pad = 48;
  const headerH = 44;
  const width = Math.max(420, Math.ceil(maxX - minX + pad * 2));
  const height = Math.max(240, Math.ceil(maxY - minY + pad * 2 + headerH));
  const offsetX = pad - minX;
  const offsetY = pad + headerH - minY;

  const bg = dark ? '#0f172a' : '#f8fafc';
  const cardBg = dark ? '#1e293b' : '#ffffff';
  const border = dark ? '#334155' : '#e2e8f0';
  const textMain = dark ? '#f1f5f9' : '#0f172a';
  const textSub = dark ? '#94a3b8' : '#475569';
  const edgeStroke = dark ? '#64748b' : '#94a3b8';

  const edgeMarkup: string[] = [];
  for (const edge of visible.edges) {
    if (!allowedIds.has(edge.from) || !allowedIds.has(edge.to)) continue;
    const fromPos = positions.get(edge.from);
    const toPos = positions.get(edge.to);
    if (!fromPos || !toPos) continue;
    const isRef = edge.edge_kind === 'reference_link';
    const x1 =
      layoutMode === 'horizontal'
        ? fromPos.x + CARD_WIDTH + offsetX
        : fromPos.x + CARD_WIDTH / 2 + offsetX;
    const y1 =
      layoutMode === 'horizontal'
        ? fromPos.y + CARD_HEIGHT / 2 + offsetY
        : fromPos.y + CARD_HEIGHT + offsetY;
    const x2 =
      layoutMode === 'horizontal' ? toPos.x + offsetX : toPos.x + CARD_WIDTH / 2 + offsetX;
    const y2 =
      layoutMode === 'horizontal' ? toPos.y + CARD_HEIGHT / 2 + offsetY : toPos.y + offsetY;
    const cx1 = layoutMode === 'horizontal' ? (x1 + x2) / 2 : x1;
    const cy1 = layoutMode === 'horizontal' ? y1 : (y1 + y2) / 2;
    const cx2 = layoutMode === 'horizontal' ? (x1 + x2) / 2 : x2;
    const cy2 = layoutMode === 'horizontal' ? y2 : (y1 + y2) / 2;
    edgeMarkup.push(
      `<path d="M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${cx1.toFixed(1)} ${cy1.toFixed(1)}, ${cx2.toFixed(1)} ${cy2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}" fill="none" stroke="${isRef ? '#0284c7' : edgeStroke}" stroke-width="${isRef ? 1.5 : 1.75}"${isRef ? ' stroke-dasharray="5 4"' : ''} stroke-linecap="round" />`,
    );
  }

  const nodeMarkup: string[] = [];
  for (const node of visible.nodes) {
    const pos = positions.get(node.id) ?? { x: 0, y: 0 };
    const x = pos.x + offsetX;
    const y = pos.y + offsetY;
    const palette = Object.hasOwn(SVG_KIND_COLORS, node.kind)
      ? SVG_KIND_COLORS[node.kind]
      : SVG_KIND_COLORS.fact;
    const meta = getCardMeta(node.kind);
    const badgeFill = dark ? palette.darkFill : palette.lightFill;
    const rawLatex = node.kind === 'formula' ? (node.latex ?? '').replace(/\s+/g, ' ').trim() : '';
    const dashAttr = node.stage === 'candidate' || node.kind === 'ghost_question' ? ' stroke-dasharray="5 4"' : '';

    const textLines = rawLatex
      ? `<text x="${(x + 16).toFixed(1)}" y="${(y + 44).toFixed(1)}" font-size="13" font-weight="500" fill="${textMain}">${escapeXml(wrapTextLines(node.label, 26, 1)[0] ?? '')}</text>` +
        `<text x="${(x + 16).toFixed(1)}" y="${(y + 68).toFixed(1)}" font-size="11.5" font-family="ui-monospace, Menlo, monospace" fill="${palette.accent}">${escapeXml(wrapTextLines(rawLatex, 28, 1)[0] ?? '')}</text>`
      : wrapTextLines(node.label, 26, 2)
          .map(
            (line, idx) =>
              `<text x="${(x + 16).toFixed(1)}" y="${(y + 46 + idx * 18).toFixed(1)}" font-size="13" font-weight="500" fill="${textMain}">${escapeXml(line)}</text>`,
          )
          .join('');

    nodeMarkup.push(
      `<g>` +
        `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${CARD_WIDTH}" height="${CARD_HEIGHT}" rx="12" fill="${cardBg}" stroke="${border}" stroke-width="1"${dashAttr} />` +
        `<rect x="${x.toFixed(1)}" y="${(y + 10).toFixed(1)}" width="4" height="${CARD_HEIGHT - 20}" rx="2" fill="${palette.accent}" />` +
        `<rect x="${(x + 14).toFixed(1)}" y="${(y + 10).toFixed(1)}" width="56" height="18" rx="9" fill="${badgeFill}" />` +
        `<text x="${(x + 42).toFixed(1)}" y="${(y + 23).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="600" fill="${palette.accent}">${escapeXml(meta.badge)}</text>` +
        textLines +
        `</g>`,
    );
  }

  const cleanTitle = (title || '思考画板').trim();
  const svg =
    `<?xml version="1.0" encoding="UTF-8"?>` +
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" font-family="-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif">` +
    `<rect width="${width}" height="${height}" fill="${bg}" />` +
    `<text x="${pad}" y="${pad + 10}" font-size="18" font-weight="600" fill="${textMain}">${escapeXml(cleanTitle)}</text>` +
    `<text x="${width - pad}" y="${pad + 10}" text-anchor="end" font-size="11.5" fill="${textSub}">Pensieve · ${visible.nodes.length} 张语义卡片</text>` +
    edgeMarkup.join('') +
    nodeMarkup.join('') +
    `</svg>`;
  return { svg, width, height };
}

export function sanitizeFileStem(title: string): string {
  const cleaned = (title || 'pensieve-board')
    .replace(/[\\/:*?"<>|\r\n\t]+/g, '_')
    .replace(/\s+/g, ' ')
    .trim();
  return (cleaned || 'pensieve-board').slice(0, 64);
}

export async function exportGraphAsSvgOrPng(
  format: 'svg' | 'png',
  options: RenderSvgOptions,
): Promise<void> {
  const { svg, width, height } = buildGraphSvgMarkup(options);
  const stem = sanitizeFileStem(options.title);
  if (format === 'svg') {
    triggerBlobDownload(new Blob([svg], { type: 'image/svg+xml;charset=utf-8' }), `${stem}.svg`);
    return;
  }

  const svgBlob = new Blob([svg], { type: 'image/svg+xml;charset=utf-8' });
  const svgUrl = URL.createObjectURL(svgBlob);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error('SVG 栅格化失败'));
      el.src = svgUrl;
    });
    const dpr = 2;
    const canvas = document.createElement('canvas');
    canvas.width = Math.min(4096, width * dpr);
    canvas.height = Math.min(4096, height * dpr);
    const ctx = canvas.getContext('2d');
    if (!ctx) throw new Error('浏览器不支持 Canvas 2D');
    const scale = Math.min(canvas.width / width, canvas.height / height);
    ctx.scale(scale, scale);
    ctx.drawImage(img, 0, 0, width, height);
    const pngBlob = await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((blob) => {
        if (blob) resolve(blob);
        else reject(new Error('PNG 编码失败'));
      }, 'image/png');
    });
    triggerBlobDownload(pngBlob, `${stem}.png`);
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}

export function buildSelectedNodesContextText(
  nodes: ThinkingNode[],
  boardTitle?: string,
): string {
  const lines: string[] = [];
  if (boardTitle) lines.push(`# 来自 Pensieve 思考画板：${boardTitle}`);
  for (const node of nodes) {
    const meta = getCardMeta(node.kind);
    lines.push(`- [${meta.badge}] ${node.label}`);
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
