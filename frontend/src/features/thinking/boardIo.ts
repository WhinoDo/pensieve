import {
  CARD_HEIGHT,
  CARD_WIDTH,
  computeAutoForestLayout,
  filterVisibleGraph,
} from './layout.ts';
import {
  cleanCardIcon,
  DEV_STATUS_META,
  getCardDisplayMeta,
  getCardMeta,
  type CardKind,
  type LayoutMode,
  type PinnedPositionMap,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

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

export type SvgExportTheme = 'adaptive' | 'light' | 'dark';

export const BOARD_IMPORT_ACCEPT = '.md,.markdown,.txt,.xmind,.canvas,.opml,.xml,.json';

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

const COMBINING_MARK_RE = /\p{M}/u;

function splitGraphemes(text: string): string[] {
  const codePoints = Array.from(text);
  const clusters: string[] = [];
  const n = codePoints.length;
  let i = 0;
  while (i < n) {
    const start = i;
    const firstCp = codePoints[i]!.codePointAt(0) ?? 0;
    i += 1;
    const nextCp = i < n ? (codePoints[i]!.codePointAt(0) ?? 0) : 0;
    if (firstCp >= 0x1f1e6 && firstCp <= 0x1f1ff && nextCp >= 0x1f1e6 && nextCp <= 0x1f1ff) {
      i += 1;
    } else {
      while (i < n) {
        const ch = codePoints[i]!;
        const cp = ch.codePointAt(0) ?? 0;
        if (
          cp === 0xfe0e ||
          cp === 0xfe0f ||
          cp === 0x20e3 ||
          (cp >= 0x1f3fb && cp <= 0x1f3ff) ||
          (cp >= 0xe0020 && cp <= 0xe007f) ||
          COMBINING_MARK_RE.test(ch)
        ) {
          i += 1;
          continue;
        }
        if (cp === 0x200d && i + 1 < n) {
          i += 2;
          continue;
        }
        break;
      }
    }
    clusters.push(codePoints.slice(start, i).join(''));
  }
  return clusters;
}

function isEmojiGrapheme(cluster: string): boolean {
  if (!cluster) return false;
  if (cluster.includes('\u200d') || cluster.includes('\ufe0f') || cluster.includes('\u20e3')) {
    return true;
  }
  const cps = Array.from(cluster);
  const firstCp = cps[0]!.codePointAt(0) ?? 0;
  if (cps.length >= 2 && firstCp >= 0x1f1e6 && firstCp <= 0x1f1ff) {
    const secondCp = cps[1]!.codePointAt(0) ?? 0;
    if (secondCp >= 0x1f1e6 && secondCp <= 0x1f1ff) return true;
  }
  return (
    (firstCp >= 0x1f000 && firstCp <= 0x1faff) ||
    (firstCp >= 0x2600 && firstCp <= 0x27bf) ||
    (firstCp >= 0x2300 && firstCp <= 0x23ff) ||
    (firstCp >= 0x2b50 && firstCp <= 0x2b55)
  );
}

function isEastAsianWide(cp: number): boolean {
  return (
    (cp >= 0x1100 && cp <= 0x115f) ||
    (cp >= 0x2e80 && cp <= 0x303e) ||
    (cp >= 0x3040 && cp <= 0x33ff) ||
    (cp >= 0x3400 && cp <= 0x4dbf) ||
    (cp >= 0x4e00 && cp <= 0xa4cf) ||
    (cp >= 0xac00 && cp <= 0xd7a3) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xfe10 && cp <= 0xfe19) ||
    (cp >= 0xfe30 && cp <= 0xfe6f) ||
    (cp >= 0xff00 && cp <= 0xff60) ||
    (cp >= 0xffe0 && cp <= 0xffe6) ||
    (cp >= 0x20000 && cp <= 0x2fffd) ||
    (cp >= 0x30000 && cp <= 0x3fffd)
  );
}

function svgBadgeGraphemeUnits(cluster: string): number {
  if (isEmojiGrapheme(cluster)) return 2.45;
  const ch = Array.from(cluster)[0] ?? '';
  const cp = ch.codePointAt(0) ?? 0;
  if (cp <= 0x20) return 0.55;
  if (cp <= 0x7f) {
    if ("il1|.,:;!'\"()[]{}".includes(ch)) return 0.65;
    if ('MWmw'.includes(ch)) return 1.55;
    if (ch >= 'A' && ch <= 'Z') return 1.25;
    return 1.0;
  }
  return isEastAsianWide(cp) ? 1.85 : 1.25;
}

function svgTextGraphemeUnits(cluster: string): number {
  if (isEmojiGrapheme(cluster)) return 1.85;
  const cp = cluster.codePointAt(0) ?? 0;
  return cp > 127 ? 1.85 : 1.0;
}

function truncateGraphemesWithEllipsis(
  text: string,
  maxUnits: number,
  unitFn: (cluster: string) => number,
  ellipsisUnits = 1.5,
): string {
  const clusters = splitGraphemes(text);
  if (clusters.length === 0) return '';
  let total = 0;
  for (const g of clusters) total += unitFn(g);
  if (total <= maxUnits) return text;
  const budget = maxUnits - ellipsisUnits;
  let out = '';
  let used = 0;
  for (const g of clusters) {
    const step = unitFn(g);
    if (used + step > budget) {
      return (out ? out.trimEnd() : g) + '…';
    }
    out += g;
    used += step;
  }
  return out.trimEnd() + '…';
}

export function formatSvgBadge(badge: string, devLabel = ''): { text: string; width: number } {
  const pxPerUnit = 6;
  const hPadPx = 20;
  const innerW = CARD_WIDTH - 14 - 12;
  let devEstPx = 0;
  if (devLabel) {
    for (const g of splitGraphemes(devLabel)) {
      devEstPx += svgBadgeGraphemeUnits(g) * pxPerUnit * (10 / 10.5);
    }
  }
  const maxBadgeW = innerW - (devLabel ? Math.round((devEstPx + 10) * 10) / 10 : 0);
  const maxTextUnits = Math.max(4, (maxBadgeW - hPadPx) / pxPerUnit);

  const cleaned = badge.replace(/\s+/g, ' ').trim();
  const display = truncateGraphemesWithEllipsis(cleaned, maxTextUnits, svgBadgeGraphemeUnits, 1.85);
  let estPx = 0;
  for (const g of splitGraphemes(display)) {
    estPx += svgBadgeGraphemeUnits(g) * pxPerUnit;
  }
  const width = Math.max(56, Math.min(maxBadgeW, Math.round((estPx + hPadPx) * 10) / 10));
  return { text: display, width };
}

function wrapTextLines(text: string, maxUnits: number, maxLines: number): string[] {
  const cleaned = text.replace(/\s+/g, ' ').trim();
  if (!cleaned) return [''];
  if (maxLines <= 1) {
    return [truncateGraphemesWithEllipsis(cleaned, maxUnits, svgTextGraphemeUnits)];
  }
  const clusters = splitGraphemes(cleaned);
  const lines: string[] = [];
  let current = '';
  let units = 0;
  for (let idx = 0; idx < clusters.length; idx += 1) {
    const cluster = clusters[idx]!;
    const step = svgTextGraphemeUnits(cluster);
    if (units + step > maxUnits && current.length > 0) {
      lines.push(current);
      if (lines.length === maxLines - 1) {
        const rest = clusters.slice(idx).join('').trim();
        if (rest) {
          lines.push(truncateGraphemesWithEllipsis(rest, maxUnits, svgTextGraphemeUnits));
        }
        return lines;
      }
      current = cluster;
      units = step;
    } else {
      current += cluster;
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
  svgTheme?: SvgExportTheme;
}

function lowerBoundByX(
  bucket: ReadonlyArray<{ x: number; y: number; id: string }>,
  targetX: number,
): number {
  let lo = 0;
  let hi = bucket.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if ((bucket[mid]?.x ?? 0) < targetX) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

/**
 * 纯函数生成自包含 SVG（支持 CSS 变量明暗自适应主题、O(V log V) 分带避障走线与零外部字体，可在沙箱 iframe 内直接导出 SVG/PNG）。
 */
export function buildGraphSvgMarkup({
  graph,
  title,
  pinnedPositions = {},
  layoutMode = 'vertical',
  includeCandidates = false,
  dark = false,
  svgTheme,
}: RenderSvgOptions): { svg: string; width: number; height: number } {
  const resolvedTheme: SvgExportTheme = svgTheme ?? (dark ? 'dark' : 'light');
  const isDarkDefault = resolvedTheme === 'dark';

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

  const bg = isDarkDefault ? '#0f172a' : '#f8fafc';
  const cardBg = isDarkDefault ? '#1e293b' : '#ffffff';
  const border = isDarkDefault ? '#334155' : '#e2e8f0';
  const textMain = isDarkDefault ? '#f1f5f9' : '#0f172a';
  const textSub = isDarkDefault ? '#94a3b8' : '#475569';
  const edgeStroke = isDarkDefault ? '#64748b' : '#94a3b8';

  const hasRefEdges = visible.edges.some((e) => e.edge_kind === 'reference_link');
  const yBands = new Map<number, Array<{ x: number; y: number; id: string }>>();
  if (hasRefEdges && layoutMode === 'vertical') {
    for (const node of visible.nodes) {
      const pos = positions.get(node.id);
      if (!pos) continue;
      const b0 = Math.floor(pos.y / CARD_HEIGHT);
      const b1 = Math.floor((pos.y + CARD_HEIGHT) / CARD_HEIGHT);
      const entry = { x: pos.x, y: pos.y, id: node.id };
      const list0 = yBands.get(b0) ?? [];
      list0.push(entry);
      yBands.set(b0, list0);
      if (b1 !== b0) {
        const list1 = yBands.get(b1) ?? [];
        list1.push(entry);
        yBands.set(b1, list1);
      }
    }
    for (const bucket of yBands.values()) {
      bucket.sort((a, b) => a.x - b.x);
    }
  }

  const edgeMarkup: string[] = [];
  for (const edge of visible.edges) {
    if (!allowedIds.has(edge.from) || !allowedIds.has(edge.to)) continue;
    const fromPos = positions.get(edge.from);
    const toPos = positions.get(edge.to);
    if (!fromPos || !toPos) continue;
    const isRef = edge.edge_kind === 'reference_link';

    let x1: number;
    let y1: number;
    let x2: number;
    let y2: number;
    let cx1: number;
    let cy1: number;
    let cx2: number;
    let cy2: number;

    if (isRef && layoutMode === 'vertical') {
      const dxCenter = toPos.x - fromPos.x;
      if (toPos.y >= fromPos.y + CARD_HEIGHT + 12) {
        x1 = fromPos.x + CARD_WIDTH / 2 + offsetX;
        y1 = fromPos.y + CARD_HEIGHT + offsetY;
        x2 = toPos.x + CARD_WIDTH / 2 + offsetX;
        y2 = toPos.y + offsetY;
        cx1 = x1;
        cy1 = (y1 + y2) / 2;
        cx2 = x2;
        cy2 = (y1 + y2) / 2;
      } else if (fromPos.y >= toPos.y + CARD_HEIGHT + 12) {
        x1 = fromPos.x + CARD_WIDTH / 2 + offsetX;
        y1 = fromPos.y + offsetY;
        x2 = toPos.x + CARD_WIDTH / 2 + offsetX;
        y2 = toPos.y + CARD_HEIGHT + offsetY;
        cx1 = x1;
        cy1 = (y1 + y2) / 2;
        cx2 = x2;
        cy2 = (y1 + y2) / 2;
      } else {
        const cLeft = dxCenter >= 0 ? fromPos.x + CARD_WIDTH : toPos.x + CARD_WIDTH;
        const cRight = dxCenter >= 0 ? toPos.x : fromPos.x;
        const bTop = Math.min(fromPos.y, toPos.y);
        const bBot = Math.max(fromPos.y + CARD_HEIGHT, toPos.y + CARD_HEIGHT);
        let blocked = false;
        let maxObsBot = bBot;
        if (cRight > cLeft + 4) {
          const bandStart = Math.floor((bTop + 4) / CARD_HEIGHT);
          const bandEnd = Math.floor((bBot - 4) / CARD_HEIGHT);
          const minOx = cLeft + 2 - CARD_WIDTH;
          const maxOx = cRight - 2;
          for (let bIdx = bandStart; bIdx <= bandEnd; bIdx++) {
            const bucket = yBands.get(bIdx);
            if (!bucket) continue;
            for (let idx = lowerBoundByX(bucket, minOx); idx < bucket.length; idx++) {
              const cand = bucket[idx]!;
              if (cand.x >= maxOx) break;
              if (
                cand.id !== edge.from &&
                cand.id !== edge.to &&
                cand.x + CARD_WIDTH > cLeft + 2 &&
                cand.y + CARD_HEIGHT > bTop + 4 &&
                cand.y < bBot - 4
              ) {
                blocked = true;
                maxObsBot = Math.max(maxObsBot, cand.y + CARD_HEIGHT);
              }
            }
          }
        }
        if (!blocked) {
          x1 = (dxCenter >= 0 ? fromPos.x + CARD_WIDTH : fromPos.x) + offsetX;
          y1 = fromPos.y + CARD_HEIGHT / 2 + offsetY;
          x2 = (dxCenter >= 0 ? toPos.x : toPos.x + CARD_WIDTH) + offsetX;
          y2 = toPos.y + CARD_HEIGHT / 2 + offsetY;
          cx1 = (x1 + x2) / 2;
          cy1 = y1;
          cx2 = (x1 + x2) / 2;
          cy2 = y2;
        } else {
          x1 = fromPos.x + CARD_WIDTH / 2 + offsetX;
          y1 = fromPos.y + CARD_HEIGHT + offsetY;
          x2 = toPos.x + CARD_WIDTH / 2 + offsetX;
          y2 = toPos.y + CARD_HEIGHT + offsetY;
          const clearance = Math.min(48, Math.max(24, 18 + Math.abs(dxCenter) * 0.025));
          const apexY = maxObsBot + offsetY + clearance;
          const avgY = 0.5 * (y1 + y2);
          const ctrlY = (4 * apexY - avgY) / 3;
          cx1 = x1;
          cy1 = ctrlY;
          cx2 = x2;
          cy2 = ctrlY;
        }
      }
    } else {
      x1 =
        layoutMode === 'horizontal'
          ? fromPos.x + CARD_WIDTH + offsetX
          : fromPos.x + CARD_WIDTH / 2 + offsetX;
      y1 =
        layoutMode === 'horizontal'
          ? fromPos.y + CARD_HEIGHT / 2 + offsetY
          : fromPos.y + CARD_HEIGHT + offsetY;
      x2 =
        layoutMode === 'horizontal' ? toPos.x + offsetX : toPos.x + CARD_WIDTH / 2 + offsetX;
      y2 =
        layoutMode === 'horizontal' ? toPos.y + CARD_HEIGHT / 2 + offsetY : toPos.y + offsetY;
      cx1 = layoutMode === 'horizontal' ? (x1 + x2) / 2 : x1;
      cy1 = layoutMode === 'horizontal' ? y1 : (y1 + y2) / 2;
      cx2 = layoutMode === 'horizontal' ? (x1 + x2) / 2 : x2;
      cy2 = layoutMode === 'horizontal' ? y2 : (y1 + y2) / 2;
    }

    const strokeAttr = isRef ? '#0284c7' : `var(--ps-edge, ${edgeStroke})`;
    edgeMarkup.push(
      `<path d="M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${cx1.toFixed(1)} ${cy1.toFixed(1)}, ${cx2.toFixed(1)} ${cy2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}" fill="none" stroke="${strokeAttr}" stroke-width="${isRef ? 1.45 : 1.75}"${isRef ? ' stroke-dasharray="5 4"' : ''} stroke-linecap="round" />`,
    );
  }

  const nodeMarkup: string[] = [];
  for (const node of visible.nodes) {
    const pos = positions.get(node.id) ?? { x: 0, y: 0 };
    const x = pos.x + offsetX;
    const y = pos.y + offsetY;
    const safeKind: CardKind = Object.hasOwn(SVG_KIND_COLORS, node.kind) ? node.kind : 'fact';
    const palette = SVG_KIND_COLORS[safeKind];
    const meta = getCardDisplayMeta(node);
    const badgeFallback = isDarkDefault ? palette.darkFill : palette.lightFill;
    const badgeFill = `var(--ps-fill-${safeKind}, ${badgeFallback})`;
    const rawBadgeText = meta.icon ? `${meta.icon} ${meta.badge}`.trim() : meta.badge;
    const devMeta = node.dev_status ? DEV_STATUS_META[node.dev_status] : undefined;
    const devLabel = devMeta ? `${devMeta.icon} ${devMeta.label}` : '';
    const { text: badgeText, width: badgeW } = formatSvgBadge(rawBadgeText, devLabel);
    const devMarkup = devLabel
      ? `<text x="${(x + CARD_WIDTH - 12).toFixed(1)}" y="${(y + 23).toFixed(1)}" text-anchor="end" font-size="10" font-weight="600" fill="var(--ps-sub, ${textSub})">${escapeXml(devLabel)}</text>`
      : '';

    const rawLatex = (node.latex ?? '').replace(/\s+/g, ' ').trim();
    const dashAttr = node.stage === 'candidate' || node.kind === 'ghost_question' ? ' stroke-dasharray="5 4"' : '';

    let latexPreview = rawLatex ? (wrapTextLines(rawLatex, 28, 1)[0] ?? '') : '';
    if (latexPreview.endsWith('…')) {
      latexPreview = latexPreview.slice(0, -1).replace(/[\s\\]+$/, '') + '…';
    }
    const textLines = rawLatex
      ? `<text x="${(x + 16).toFixed(1)}" y="${(y + 44).toFixed(1)}" font-size="13" font-weight="500" fill="var(--ps-ink, ${textMain})">${escapeXml(wrapTextLines(node.label, 26, 1)[0] ?? '')}</text>` +
        `<text x="${(x + 16).toFixed(1)}" y="${(y + 68).toFixed(1)}" font-size="11.5" font-family="ui-monospace, Menlo, monospace" fill="${palette.accent}">${escapeXml(latexPreview)}</text>`
      : wrapTextLines(node.label, 26, 2)
          .map(
            (line, idx) =>
              `<text x="${(x + 16).toFixed(1)}" y="${(y + 46 + idx * 18).toFixed(1)}" font-size="13" font-weight="500" fill="var(--ps-ink, ${textMain})">${escapeXml(line)}</text>`,
          )
          .join('');

    nodeMarkup.push(
      `<g>` +
        `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${CARD_WIDTH}" height="${CARD_HEIGHT}" rx="12" fill="var(--ps-card, ${cardBg})" stroke="var(--ps-border, ${border})" stroke-width="1"${dashAttr} />` +
        `<rect x="${x.toFixed(1)}" y="${(y + 10).toFixed(1)}" width="4" height="${CARD_HEIGHT - 20}" rx="2" fill="${palette.accent}" />` +
        `<rect x="${(x + 14).toFixed(1)}" y="${(y + 10).toFixed(1)}" width="${badgeW.toFixed(1)}" height="18" rx="9" fill="${badgeFill}" />` +
        `<text x="${(x + 14 + badgeW / 2).toFixed(1)}" y="${(y + 23).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="600" fill="${palette.accent}">${escapeXml(badgeText)}</text>` +
        devMarkup +
        textLines +
        `</g>`,
    );
  }

  const kindEntries = Object.entries(SVG_KIND_COLORS) as Array<
    [CardKind, { accent: string; lightFill: string; darkFill: string }]
  >;
  const lightVars =
    '--ps-bg:#f8fafc;--ps-card:#ffffff;--ps-border:#e2e8f0;--ps-ink:#0f172a;--ps-sub:#475569;--ps-edge:#94a3b8;' +
    kindEntries.map(([k, v]) => `--ps-fill-${k}:${v.lightFill};`).join('');
  const darkVars =
    '--ps-bg:#0f172a;--ps-card:#1e293b;--ps-border:#334155;--ps-ink:#f1f5f9;--ps-sub:#94a3b8;--ps-edge:#64748b;' +
    kindEntries.map(([k, v]) => `--ps-fill-${k}:${v.darkFill};`).join('');

  const styleBlock =
    resolvedTheme === 'adaptive'
      ? `<style>:root{${lightVars}}@media(prefers-color-scheme:dark){:root{${darkVars}}}</style>`
      : resolvedTheme === 'dark'
        ? `<style>:root{${darkVars}}</style>`
        : `<style>:root{${lightVars}}</style>`;

  const cleanTitle = (title || '思考画板').trim();
  const svg =
    `<?xml version="1.0" encoding="UTF-8"?>` +
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" data-ps-theme="${resolvedTheme}" font-family="-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif">` +
    styleBlock +
    `<rect width="${width}" height="${height}" fill="var(--ps-bg, ${bg})" />` +
    `<text x="${pad}" y="${pad + 10}" font-size="18" font-weight="600" fill="var(--ps-ink, ${textMain})">${escapeXml(cleanTitle)}</text>` +
    `<text x="${width - pad}" y="${pad + 10}" text-anchor="end" font-size="11.5" fill="var(--ps-sub, ${textSub})">Pensieve · ${visible.nodes.length} 张语义卡片</text>` +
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
  const effectiveSvgOptions: RenderSvgOptions =
    format === 'png'
      ? {
          ...options,
          svgTheme:
            options.svgTheme && options.svgTheme !== 'adaptive'
              ? options.svgTheme
              : options.dark
                ? 'dark'
                : 'light',
        }
      : {
          ...options,
          svgTheme: options.svgTheme ?? 'adaptive',
        };
  const { svg, width, height } = buildGraphSvgMarkup(effectiveSvgOptions);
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
