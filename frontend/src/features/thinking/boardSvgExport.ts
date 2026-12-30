import {
  buildEdgeGeometry,
  buildHorizontalObstacleBands,
  buildObstacleBands,
  resolveVerticalOverlaps,
  type ComputedEdgeGeom,
  type ObstacleBox,
} from './boardSvgEdges.ts';
import {
  planSvgMathBlock,
  renderSvgMathBlock,
  type SvgMathPlan,
} from './boardSvgMath.ts';
import {
  escapeXml,
  formatSvgBadge,
  measureTextUnits,
  normalizeForQuoteDedup,
  sanitizeFileStem,
  svgTextGraphemeUnits,
  truncateGraphemesWithEllipsis,
  wrapMultilineText,
} from './boardSvgText.ts';
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  computeAutoForestLayout,
  filterVisibleGraph,
} from './layout.ts';
import { stripPortalMarkersFromNote } from './subtreePortal.ts';
import {
  DEV_STATUS_META,
  getCardDisplayMeta,
  type CardKind,
  type LayoutMode,
  type NodeReferenceItem,
  type NodeSize,
  type PinnedPositionMap,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export { formatSvgBadge, sanitizeFileStem };

export type SvgExportTheme = 'adaptive' | 'light' | 'dark';

export interface ExportSvgOrPngResult {
  filename: string;
  width: number;
  height: number;
  pixelWidth: number;
  pixelHeight: number;
  scale: number;
  downscaled: boolean;
}

export interface RenderSvgOptions {
  graph: ThinkingGraphState;
  title: string;
  pinnedPositions?: PinnedPositionMap;
  layoutMode?: LayoutMode;
  includeCandidates?: boolean;
  dark?: boolean;
  svgTheme?: SvgExportTheme;
  nodeReferences?: readonly NodeReferenceItem[];
}

interface SvgKindPalette {
  accent: string;
  lightFill: string;
  darkFill: string;
  lightText: string;
  darkText: string;
}

const SVG_KIND_COLORS: Record<CardKind, SvgKindPalette> = {
  issue: { accent: '#5d50a5', lightFill: '#eef0fa', darkFill: '#242048', lightText: '#4338ca', darkText: '#c4b5fd' },
  conclusion: { accent: '#a16207', lightFill: '#fef9e7', darkFill: '#3b2c0a', lightText: '#854d0e', darkText: '#fde047' },
  formula: { accent: '#0f766e', lightFill: '#effcf9', darkFill: '#133e3b', lightText: '#115e59', darkText: '#5eead4' },
  fact: { accent: '#3b7a8c', lightFill: '#f1f6f8', darkFill: '#1a2f36', lightText: '#234e5c', darkText: '#7fd3ea' },
  action: { accent: '#2563eb', lightFill: '#eff5ff', darkFill: '#17294d', lightText: '#1d4ed8', darkText: '#93c5fd' },
  option: { accent: '#0d9488', lightFill: '#eefbf9', darkFill: '#123b38', lightText: '#0f6a61', darkText: '#5eead4' },
  pro: { accent: '#16a34a', lightFill: '#eefcf3', darkFill: '#143d24', lightText: '#166534', darkText: '#86efac' },
  con: { accent: '#d97706', lightFill: '#fff8eb', darkFill: '#422006', lightText: '#92400e', darkText: '#fcd34d' },
  source: { accent: '#b45309', lightFill: '#fef6ec', darkFill: '#40220b', lightText: '#92400e', darkText: '#fcd34d' },
  ghost_question: { accent: '#7c6ec9', lightFill: '#f3f1fb', darkFill: '#262344', lightText: '#4c3f91', darkText: '#d8b4fe' },
};

const HEADER_HEIGHT = 32;
const BODY_PAD_TOP = 9;
const BODY_PAD_BOTTOM = 10;
const LABEL_LINE_H = 18;
const NOTE_LINE_H = 16;
const NOTE_GAP = 6;
const TRAY_PAD_TOP = 8;
const TRAY_PAD_BOTTOM = 9;
const TRAY_SECTION_GAP = 7;
const QUOTE_LINE_H = 15;
const AI_REVIEW_LINE_H = 15;
const REF_LINE_H = 16;
/** 与 layout.ts clampMeasuredHeight 上限（760px）对齐，超过时需触发重叠消解 */
const AUTO_LAYOUT_MEASURED_HEIGHT_CAP = 760;
const MAX_PNG_EDGE = 16384;
const MAX_PNG_PIXELS = 67_108_864;
const BLOB_DOWNLOAD_REVOKE_DELAY_MS = 60_000;

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // 留足 60s 窗口，防止 Electron 原生「另存为」系统对话框尚未确认时提前回收 blob URL
  window.setTimeout(() => URL.revokeObjectURL(url), BLOB_DOWNLOAD_REVOKE_DELAY_MS);
}

interface SvgCardPlan {
  node: ThinkingNode;
  safeKind: CardKind;
  palette: SvgKindPalette;
  badgeText: string;
  badgeW: number;
  devLabel: string;
  labelLines: string[];
  noteLines: string[];
  mathPlan: SvgMathPlan | null;
  quoteLines: string[];
  aiReviewLines: string[];
  refLines: string[];
  hasTray: boolean;
  trayOffsetY: number;
  height: number;
}

function buildRefsByNodeMap(
  nodeReferences?: readonly NodeReferenceItem[],
): Map<string, string[]> {
  const map = new Map<string, string[]>();
  if (!nodeReferences) return map;
  for (const item of nodeReferences) {
    if (!item || !item.node_id || !item.title) continue;
    const existing = map.get(item.node_id) ?? [];
    if (!existing.includes(item.title)) existing.push(item.title);
    map.set(item.node_id, existing);
  }
  return map;
}

function planSvgCard(
  node: ThinkingNode,
  refsByNode: ReadonlyMap<string, string[]>,
): SvgCardPlan {
  const safeKind: CardKind = Object.hasOwn(SVG_KIND_COLORS, node.kind) ? node.kind : 'fact';
  const palette = SVG_KIND_COLORS[safeKind];
  const meta = getCardDisplayMeta(node);
  const rawBadgeText = meta.icon ? `${meta.icon} ${meta.badge}`.trim() : meta.badge;
  const devMeta = node.dev_status ? DEV_STATUS_META[node.dev_status] : undefined;
  const devLabel = devMeta ? `${devMeta.icon} ${devMeta.label}` : '';
  const { text: badgeText, width: badgeW } = formatSvgBadge(rawBadgeText, devLabel);

  const labelLines = wrapMultilineText(node.label || '', 31, 24);
  if (labelLines.length === 0) labelLines.push('');

  const cleanedNote = stripPortalMarkersFromNote(node.note).trim();
  const noteLines = cleanedNote ? wrapMultilineText(cleanedNote, 33, 20) : [];

  const rawLatex = (node.latex ?? '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  const mathPlan = rawLatex ? planSvgMathBlock(rawLatex, CARD_WIDTH - 24) : null;

  const rawQuote = node.evidence?.quote?.trim() ?? '';
  const isDupQuote =
    Boolean(rawQuote) &&
    (() => {
      const normLabel = normalizeForQuoteDedup(node.label);
      const normQuote = normalizeForQuoteDedup(rawQuote);
      return Boolean(normQuote && normLabel.includes(normQuote));
    })();
  const quoteLines =
    rawQuote && !isDupQuote ? wrapMultilineText(`“${rawQuote}”`, 34, 10) : [];

  const rawAiReview = node.ai_review?.trim() ?? '';
  const aiReviewLines = rawAiReview
    ? wrapMultilineText(`AI 审视：${rawAiReview}`, 34, 10)
    : [];

  const refLines: string[] = [];
  if (node.kind !== 'source') {
    const boundTitles = refsByNode.get(node.id) ?? [];
    if (boundTitles.length > 0) {
      for (const title of boundTitles.slice(0, 6)) {
        refLines.push(
          truncateGraphemesWithEllipsis(`文献：${title.trim()}`, 33, svgTextGraphemeUnits),
        );
      }
      if (boundTitles.length > 6) {
        refLines.push(`… 其余 ${boundTitles.length - 6} 篇文献`);
      }
    } else if (Array.isArray(node.ref_doc_ids) && node.ref_doc_ids.length > 0) {
      refLines.push(`关联文献 · ${node.ref_doc_ids.length} 篇`);
    }
  }

  let bodyHeight = BODY_PAD_TOP + labelLines.length * LABEL_LINE_H;
  if (noteLines.length > 0) {
    bodyHeight += NOTE_GAP + noteLines.length * NOTE_LINE_H;
  }
  bodyHeight += BODY_PAD_BOTTOM;

  const traySections: number[] = [];
  if (mathPlan) traySections.push(mathPlan.height + 2);
  if (quoteLines.length > 0) traySections.push(quoteLines.length * QUOTE_LINE_H);
  if (aiReviewLines.length > 0) traySections.push(aiReviewLines.length * AI_REVIEW_LINE_H);
  if (refLines.length > 0) traySections.push(refLines.length * REF_LINE_H);

  const hasTray = traySections.length > 0;
  const trayHeight = hasTray
    ? TRAY_PAD_TOP +
      traySections.reduce((acc, h) => acc + h, 0) +
      Math.max(0, traySections.length - 1) * TRAY_SECTION_GAP +
      TRAY_PAD_BOTTOM
    : 0;

  const trayOffsetY = HEADER_HEIGHT + bodyHeight;
  const height = Math.max(CARD_HEIGHT, trayOffsetY + trayHeight);

  return {
    node,
    safeKind,
    palette,
    badgeText,
    badgeW,
    devLabel,
    labelLines,
    noteLines,
    mathPlan,
    quoteLines,
    aiReviewLines,
    refLines,
    hasTray,
    trayOffsetY,
    height,
  };
}

interface SvgThemeDefaults {
  cardBg: string;
  headerBg: string;
  trayBg: string;
  ruleStroke: string;
  border: string;
  textMain: string;
  textSub: string;
  isDarkDefault: boolean;
}

function renderSvgTrayMarkup(
  plan: SvgCardPlan,
  x: number,
  y: number,
  kindTextFill: string,
  themeDefaults: SvgThemeDefaults,
): string {
  if (!plan.hasTray) return '';
  const trayX0 = x + 0.5;
  const trayX1 = x + CARD_WIDTH - 0.5;
  const trayY0 = y + plan.trayOffsetY;
  const trayY1 = y + plan.height - 0.5;
  const trayR = 7;
  const parts: string[] = [
    `<path d="M ${trayX0.toFixed(1)} ${trayY0.toFixed(1)} H ${trayX1.toFixed(1)} V ${(trayY1 - trayR).toFixed(1)} Q ${trayX1.toFixed(1)} ${trayY1.toFixed(1)} ${(trayX1 - trayR).toFixed(1)} ${trayY1.toFixed(1)} H ${(trayX0 + trayR).toFixed(1)} Q ${trayX0.toFixed(1)} ${trayY1.toFixed(1)} ${trayX0.toFixed(1)} ${(trayY1 - trayR).toFixed(1)} Z" fill="var(--ps-tray, ${themeDefaults.trayBg})" />`,
    `<line x1="${x.toFixed(1)}" y1="${trayY0.toFixed(1)}" x2="${(x + CARD_WIDTH).toFixed(1)}" y2="${trayY0.toFixed(1)}" stroke="var(--ps-rule, ${themeDefaults.ruleStroke})" stroke-width="1" />`,
  ];

  let ty = trayY0 + TRAY_PAD_TOP;
  let placedSection = false;
  const advanceGap = () => {
    if (placedSection) ty += TRAY_SECTION_GAP;
    placedSection = true;
  };

  if (plan.mathPlan) {
    advanceGap();
    parts.push(renderSvgMathBlock(plan.mathPlan, x + 12, ty + 1, kindTextFill));
    ty += plan.mathPlan.height + 2;
  }

  if (plan.quoteLines.length > 0) {
    advanceGap();
    const qBlockH = plan.quoteLines.length * QUOTE_LINE_H;
    parts.push(
      `<rect x="${(x + 12).toFixed(1)}" y="${(ty + 1.5).toFixed(1)}" width="2" height="${Math.max(10, qBlockH - 3).toFixed(1)}" rx="1" fill="var(--ps-border, ${themeDefaults.border})" />`,
    );
    for (let idx = 0; idx < plan.quoteLines.length; idx += 1) {
      const baseline = ty + idx * QUOTE_LINE_H + 11;
      parts.push(
        `<text x="${(x + 19).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="10.5" fill="var(--ps-sub, ${themeDefaults.textSub})">${escapeXml(plan.quoteLines[idx]!)}</text>`,
      );
    }
    ty += qBlockH;
  }

  if (plan.aiReviewLines.length > 0) {
    advanceGap();
    const aiBlockH = plan.aiReviewLines.length * AI_REVIEW_LINE_H;
    parts.push(
      `<rect x="${(x + 12).toFixed(1)}" y="${(ty + 1.5).toFixed(1)}" width="2" height="${Math.max(10, aiBlockH - 3).toFixed(1)}" rx="1" fill="${plan.palette.accent}" opacity="0.72" />`,
    );
    for (let idx = 0; idx < plan.aiReviewLines.length; idx += 1) {
      const baseline = ty + idx * AI_REVIEW_LINE_H + 11;
      const line = plan.aiReviewLines[idx]!;
      if (idx === 0 && line.startsWith('AI 审视：')) {
        const rest = line.slice('AI 审视：'.length);
        parts.push(
          `<text x="${(x + 19).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="10.5" fill="var(--ps-sub, ${themeDefaults.textSub})"><tspan font-weight="600" fill="${kindTextFill}">AI 审视：</tspan>${escapeXml(rest)}</text>`,
        );
      } else {
        parts.push(
          `<text x="${(x + 19).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="10.5" fill="var(--ps-sub, ${themeDefaults.textSub})">${escapeXml(line)}</text>`,
        );
      }
    }
    ty += aiBlockH;
  }

  if (plan.refLines.length > 0) {
    advanceGap();
    for (let idx = 0; idx < plan.refLines.length; idx += 1) {
      const baseline = ty + idx * REF_LINE_H + 11.5;
      parts.push(
        `<text x="${(x + 12).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="10.5" font-weight="500" fill="${kindTextFill}">${escapeXml(plan.refLines[idx]!)}</text>`,
      );
    }
  }

  return parts.join('');
}

function renderSvgCardMarkup(
  plan: SvgCardPlan,
  x: number,
  y: number,
  themeDefaults: SvgThemeDefaults,
): string {
  const { node, safeKind, palette, badgeText, badgeW, devLabel, height } = plan;
  const badgeFallback = themeDefaults.isDarkDefault ? palette.darkFill : palette.lightFill;
  const badgeFill = `var(--ps-fill-${safeKind}, ${badgeFallback})`;
  const kindTextFallback = themeDefaults.isDarkDefault ? palette.darkText : palette.lightText;
  const kindTextFill = `var(--ps-text-${safeKind}, ${kindTextFallback})`;

  const headerR = 7;
  const hx0 = x + 0.5;
  const hx1 = x + CARD_WIDTH - 0.5;
  const hy0 = y + 0.5;
  const hy1 = y + HEADER_HEIGHT;
  const headerBgPath =
    `<path d="M ${hx0.toFixed(1)} ${(hy0 + headerR).toFixed(1)} ` +
    `Q ${hx0.toFixed(1)} ${hy0.toFixed(1)} ${(hx0 + headerR).toFixed(1)} ${hy0.toFixed(1)} ` +
    `H ${(hx1 - headerR).toFixed(1)} Q ${hx1.toFixed(1)} ${hy0.toFixed(1)} ${hx1.toFixed(1)} ${(hy0 + headerR).toFixed(1)} ` +
    `V ${hy1.toFixed(1)} H ${hx0.toFixed(1)} Z" fill="var(--ps-header, ${themeDefaults.headerBg})" />`;

  const devMarkup = devLabel
    ? `<text x="${(x + CARD_WIDTH - 12).toFixed(1)}" y="${(y + 21).toFixed(1)}" text-anchor="end" font-size="10" font-weight="600" fill="var(--ps-sub, ${themeDefaults.textSub})">${escapeXml(devLabel)}</text>`
    : '';

  const isCornerTickNode = node.stage === 'candidate' || node.kind === 'ghost_question';
  const tickLen = 8;
  const cornerTicksMarkup = isCornerTickNode
    ? `<path d="M ${(x - 0.5).toFixed(1)} ${(y + tickLen).toFixed(1)} V ${(y - 0.5).toFixed(1)} H ${(x + tickLen).toFixed(1)} ` +
      `M ${(x + CARD_WIDTH - tickLen).toFixed(1)} ${(y - 0.5).toFixed(1)} H ${(x + CARD_WIDTH + 0.5).toFixed(1)} V ${(y + tickLen).toFixed(1)} ` +
      `M ${(x - 0.5).toFixed(1)} ${(y + height - tickLen).toFixed(1)} V ${(y + height + 0.5).toFixed(1)} H ${(x + tickLen).toFixed(1)} ` +
      `M ${(x + CARD_WIDTH - tickLen).toFixed(1)} ${(y + height + 0.5).toFixed(1)} H ${(x + CARD_WIDTH + 0.5).toFixed(1)} V ${(y + height - tickLen).toFixed(1)}" ` +
      `fill="none" stroke="${palette.accent}" stroke-width="1.75" stroke-linecap="square" />`
    : '';

  const bodyParts: string[] = [];
  let cursorY = y + HEADER_HEIGHT + BODY_PAD_TOP;
  for (let idx = 0; idx < plan.labelLines.length; idx += 1) {
    const baseline = cursorY + idx * LABEL_LINE_H + 12.5;
    bodyParts.push(
      `<text x="${(x + 12).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="12.5" font-weight="500" fill="var(--ps-ink, ${themeDefaults.textMain})">${escapeXml(plan.labelLines[idx]!)}</text>`,
    );
  }
  cursorY += plan.labelLines.length * LABEL_LINE_H;

  if (plan.noteLines.length > 0) {
    cursorY += NOTE_GAP;
    for (let idx = 0; idx < plan.noteLines.length; idx += 1) {
      const baseline = cursorY + idx * NOTE_LINE_H + 11.5;
      bodyParts.push(
        `<text x="${(x + 12).toFixed(1)}" y="${baseline.toFixed(1)}" font-size="11" fill="var(--ps-sub, ${themeDefaults.textSub})">${escapeXml(plan.noteLines[idx]!)}</text>`,
      );
    }
  }

  const trayMarkup = renderSvgTrayMarkup(plan, x, y, kindTextFill, themeDefaults);

  return (
    `<g>` +
    `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${CARD_WIDTH}" height="${height.toFixed(0)}" rx="8" fill="var(--ps-card, ${themeDefaults.cardBg})" stroke="var(--ps-border, ${themeDefaults.border})" stroke-width="1" />` +
    headerBgPath +
    trayMarkup +
    `<line x1="${x.toFixed(1)}" y1="${(y + HEADER_HEIGHT).toFixed(1)}" x2="${(x + CARD_WIDTH).toFixed(1)}" y2="${(y + HEADER_HEIGHT).toFixed(1)}" stroke="var(--ps-rule, ${themeDefaults.ruleStroke})" stroke-width="1" />` +
    `<rect x="${(x + 7).toFixed(1)}" y="${(y + 10).toFixed(1)}" width="4" height="12" rx="1.2" fill="${palette.accent}" />` +
    `<rect x="${(x + 14).toFixed(1)}" y="${(y + 7).toFixed(1)}" width="${badgeW.toFixed(1)}" height="18" rx="4" fill="${badgeFill}" />` +
    `<text x="${(x + 14 + badgeW / 2).toFixed(1)}" y="${(y + 20).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="700" fill="${kindTextFill}">${escapeXml(badgeText)}</text>` +
    devMarkup +
    bodyParts.join('') +
    cornerTicksMarkup +
    `</g>`
  );
}

/**
 * 纯函数生成自包含完整内容 SVG（动态瑞士分舱卡片高度、完整保留多行正文/备注/多行公式/摘录/AI 审视/文献与连线标签、
 * O(V log V) 分带避障走线与零外部字体，可在桌面端、浏览器与沙箱 iframe 内直接导出 SVG/PNG）。
 */
export function buildGraphSvgMarkup({
  graph,
  title,
  pinnedPositions = {},
  layoutMode = 'vertical',
  includeCandidates = false,
  dark = false,
  svgTheme,
  nodeReferences,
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

  const refsByNode = buildRefsByNodeMap(nodeReferences);
  const plansById = new Map<string, SvgCardPlan>();
  const measuredSizes: Record<string, NodeSize> = {};
  let hasOversizedCard = false;
  for (const node of visible.nodes) {
    const plan = planSvgCard(node, refsByNode);
    plansById.set(node.id, plan);
    measuredSizes[node.id] = { width: CARD_WIDTH, height: plan.height };
    if (plan.height > AUTO_LAYOUT_MEASURED_HEIGHT_CAP) {
      hasOversizedCard = true;
    }
  }

  const layout = computeAutoForestLayout(visible, layoutMode, measuredSizes);
  const positions = new Map<string, { x: number; y: number }>();
  let hasExplicitCoords = false;
  for (const node of visible.nodes) {
    const pinned = pinnedPositions[node.id];
    if (pinned) {
      positions.set(node.id, { x: pinned.x, y: pinned.y });
      hasExplicitCoords = true;
    } else if (typeof node.x === 'number' && typeof node.y === 'number') {
      positions.set(node.id, { x: node.x, y: node.y });
      hasExplicitCoords = true;
    } else {
      const auto = layout.autoCoords.get(node.id);
      positions.set(node.id, auto ? { x: auto.x, y: auto.y } : { x: 0, y: 0 });
    }
  }
  if ((hasExplicitCoords || hasOversizedCard) && visible.nodes.length > 1) {
    resolveVerticalOverlaps(visible.nodes, positions, plansById);
  }

  const hasRefEdges = visible.edges.some((e) => e.edge_kind === 'reference_link');
  const hasLabeledEdges = visible.edges.some((e) => Boolean(e.relation && e.relation.trim()));
  const bandUnit = CARD_HEIGHT;
  const yBands: Map<number, ObstacleBox[]> =
    (hasRefEdges || hasLabeledEdges) && visible.nodes.length > 1
      ? buildObstacleBands(visible.nodes, positions, plansById, bandUnit)
      : new Map<number, ObstacleBox[]>();
  const xBands: Map<number, ObstacleBox[]> | undefined =
    hasRefEdges && layoutMode === 'horizontal' && visible.nodes.length > 1
      ? buildHorizontalObstacleBands(visible.nodes, positions, plansById, CARD_WIDTH)
      : undefined;

  const edgeGeoms: ComputedEdgeGeom[] = [];
  for (const edge of visible.edges) {
    if (!allowedIds.has(edge.from) || !allowedIds.has(edge.to)) continue;
    const fromPos = positions.get(edge.from);
    const toPos = positions.get(edge.to);
    if (!fromPos || !toPos) continue;
    const fromH = plansById.get(edge.from)?.height ?? CARD_HEIGHT;
    const toH = plansById.get(edge.to)?.height ?? CARD_HEIGHT;
    edgeGeoms.push(
      buildEdgeGeometry(edge, fromPos, toPos, fromH, toH, layoutMode, yBands, bandUnit, xBands, CARD_WIDTH),
    );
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
      const h = plansById.get(node.id)?.height ?? CARD_HEIGHT;
      minX = Math.min(minX, pos.x);
      minY = Math.min(minY, pos.y);
      maxX = Math.max(maxX, pos.x + CARD_WIDTH);
      maxY = Math.max(maxY, pos.y + h);
    }
    for (const g of edgeGeoms) {
      minX = Math.min(minX, g.minX);
      minY = Math.min(minY, g.minY);
      maxX = Math.max(maxX, g.maxX);
      maxY = Math.max(maxY, g.maxY);
    }
  }

  const pad = 48;
  const headerH = 44;
  const contentW = maxX - minX;
  const rawTitle = (title || '思考画板').trim();
  const counterText = `Pensieve · ${visible.nodes.length} 张语义卡片`;
  const rightMetaPx = Math.ceil(measureTextUnits(counterText) * 6.4) + 28;
  const desiredHeaderW = Math.min(
    600,
    Math.max(480, Math.ceil(measureTextUnits(rawTitle) * 9.2) + 12 + rightMetaPx + pad * 2),
  );
  const width = Math.max(desiredHeaderW, Math.ceil(contentW + pad * 2));
  const height = Math.max(240, Math.ceil(maxY - minY + pad * 2 + headerH));
  const extraX = Math.max(0, width - (contentW + pad * 2));
  const offsetX = pad + extraX / 2 - minX;
  const offsetY = pad + headerH - minY;

  const bg = isDarkDefault ? '#1d201f' : '#f7f8f6';
  const cardBg = isDarkDefault ? '#252827' : '#ffffff';
  const headerBg = isDarkDefault ? '#262a28' : '#fafaf7';
  const trayBg = isDarkDefault ? '#1c1f1e' : '#f1f2ee';
  const ruleStroke = isDarkDefault ? '#343936' : '#e2e4de';
  const border = isDarkDefault ? '#393e3a' : '#d8dad4';
  const textMain = isDarkDefault ? '#e4e6e3' : '#303432';
  const textSub = isDarkDefault ? '#aeb5af' : '#626963';
  const edgeStroke = isDarkDefault ? '#78807a' : '#8c938d';

  const edgePathMarkup: string[] = [];
  const edgeLabelMarkup: string[] = [];
  for (const g of edgeGeoms) {
    const strokeAttr = g.isRef ? '#0284c7' : `var(--ps-edge, ${edgeStroke})`;
    const x1 = g.x1 + offsetX;
    const y1 = g.y1 + offsetY;
    const cx1 = g.cx1 + offsetX;
    const cy1 = g.cy1 + offsetY;
    const cx2 = g.cx2 + offsetX;
    const cy2 = g.cy2 + offsetY;
    const x2 = g.x2 + offsetX;
    const y2 = g.y2 + offsetY;
    edgePathMarkup.push(
      `<path d="M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${cx1.toFixed(1)} ${cy1.toFixed(1)}, ${cx2.toFixed(1)} ${cy2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}" fill="none" stroke="${strokeAttr}" stroke-width="${g.isRef ? 1.45 : 1.75}"${g.isRef ? ' stroke-dasharray="5 4"' : ''} stroke-linecap="round" />`,
    );
    if (g.relation && g.pillW > 0) {
      const px = g.pillX + offsetX;
      const py = g.pillY + offsetY;
      edgeLabelMarkup.push(
        `<g>` +
          `<rect x="${(px - g.pillW / 2).toFixed(1)}" y="${(py - 9).toFixed(1)}" width="${g.pillW}" height="18" rx="4" fill="var(--ps-card, ${cardBg})" stroke="var(--ps-border, ${border})" stroke-width="0.9" />` +
          `<text x="${px.toFixed(1)}" y="${(py + 3.5).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="500" fill="var(--ps-sub, ${textSub})">${escapeXml(g.relation)}</text>` +
          `</g>`,
      );
    }
  }

  const themeDefaults: SvgThemeDefaults = {
    cardBg,
    headerBg,
    trayBg,
    ruleStroke,
    border,
    textMain,
    textSub,
    isDarkDefault,
  };
  const nodeMarkup = visible.nodes.map((node) => {
    const pos = positions.get(node.id) ?? { x: 0, y: 0 };
    const plan = plansById.get(node.id)!;
    return renderSvgCardMarkup(plan, pos.x + offsetX, pos.y + offsetY, themeDefaults);
  });

  const kindEntries = Object.entries(SVG_KIND_COLORS) as Array<[CardKind, SvgKindPalette]>;
  const lightVars =
    '--ps-bg:#f7f8f6;--ps-card:#ffffff;--ps-header:#fafaf7;--ps-tray:#f1f2ee;--ps-rule:#e2e4de;--ps-border:#d8dad4;--ps-ink:#303432;--ps-sub:#626963;--ps-edge:#8c938d;' +
    kindEntries.map(([k, v]) => `--ps-fill-${k}:${v.lightFill};--ps-text-${k}:${v.lightText};`).join('');
  const darkVars =
    '--ps-bg:#1d201f;--ps-card:#252827;--ps-header:#262a28;--ps-tray:#1c1f1e;--ps-rule:#343936;--ps-border:#393e3a;--ps-ink:#e4e6e3;--ps-sub:#aeb5af;--ps-edge:#78807a;' +
    kindEntries.map(([k, v]) => `--ps-fill-${k}:${v.darkFill};--ps-text-${k}:${v.darkText};`).join('');

  const styleBlock =
    resolvedTheme === 'adaptive'
      ? `<style>:root{${lightVars}}@media(prefers-color-scheme:dark){:root{${darkVars}}}</style>`
      : resolvedTheme === 'dark'
        ? `<style>:root{${darkVars}}</style>`
        : `<style>:root{${lightVars}}</style>`;

  const availTitlePx = Math.max(96, width - pad * 2 - rightMetaPx);
  const maxTitleUnits = Math.max(10, availTitlePx / 9.2);
  const cleanTitle = truncateGraphemesWithEllipsis(rawTitle, maxTitleUnits, svgTextGraphemeUnits);

  const svg =
    `<?xml version="1.0" encoding="UTF-8"?>` +
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" data-ps-theme="${resolvedTheme}" font-family="-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif">` +
    styleBlock +
    `<rect width="${width}" height="${height}" fill="var(--ps-bg, ${bg})" />` +
    `<text x="${pad}" y="${pad + 10}" font-size="18" font-weight="600" fill="var(--ps-ink, ${textMain})">${escapeXml(cleanTitle)}</text>` +
    `<text x="${width - pad}" y="${pad + 10}" text-anchor="end" font-size="11.5" fill="var(--ps-sub, ${textSub})">${escapeXml(counterText)}</text>` +
    edgePathMarkup.join('') +
    nodeMarkup.join('') +
    edgeLabelMarkup.join('') +
    `</svg>`;
  return { svg, width, height };
}

export function buildSvgDataUrl(svg: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

async function rasterizeSvgSourceToPngBlob(
  src: string,
  width: number,
  height: number,
): Promise<{ blob: Blob; pixelWidth: number; pixelHeight: number; scale: number }> {
  const img = await new Promise<HTMLImageElement>((resolve, reject) => {
    const el = new Image();
    el.onload = () => resolve(el);
    el.onerror = () => reject(new Error('SVG 栅格化失败'));
    el.src = src;
  });
  const dpr = 2;
  const areaScale = Math.sqrt(MAX_PNG_PIXELS / Math.max(1, width * height));
  const baseScale = Math.min(dpr, MAX_PNG_EDGE / width, MAX_PNG_EDGE / height, areaScale);

  const attemptFactors = [1, 0.75, 0.5];
  let lastError: unknown = null;
  for (const factor of attemptFactors) {
    const scale = baseScale * factor;
    const pixelWidth = Math.max(1, Math.floor(width * scale));
    const pixelHeight = Math.max(1, Math.floor(height * scale));
    try {
      const canvas = document.createElement('canvas');
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('浏览器不支持 Canvas 2D');
      ctx.drawImage(img, 0, 0, pixelWidth, pixelHeight);
      const blob = await new Promise<Blob>((resolve, reject) => {
        canvas.toBlob((out) => {
          if (out) resolve(out);
          else reject(new Error('PNG 编码失败'));
        }, 'image/png');
      });
      return { blob, pixelWidth, pixelHeight, scale };
    } catch (err) {
      lastError = err;
    }
  }
  throw lastError instanceof Error ? lastError : new Error('PNG 编码失败');
}

export async function exportGraphAsSvgOrPng(
  format: 'svg' | 'png',
  options: RenderSvgOptions,
): Promise<ExportSvgOrPngResult> {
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
    const filename = `${stem}.svg`;
    triggerBlobDownload(new Blob([svg], { type: 'image/svg+xml;charset=utf-8' }), filename);
    return {
      filename,
      width,
      height,
      pixelWidth: width,
      pixelHeight: height,
      scale: 1,
      downscaled: false,
    };
  }

  let rendered: { blob: Blob; pixelWidth: number; pixelHeight: number; scale: number };
  try {
    // 优先走 data:image/svg+xml，避免受限 CSP（仅开放 img-src 'self' data: 的桌面壳或 MCP iframe）拦截 blob: 图像
    rendered = await rasterizeSvgSourceToPngBlob(buildSvgDataUrl(svg), width, height);
  } catch {
    const svgBlob = new Blob([svg], { type: 'image/svg+xml;charset=utf-8' });
    const svgUrl = URL.createObjectURL(svgBlob);
    try {
      rendered = await rasterizeSvgSourceToPngBlob(svgUrl, width, height);
    } finally {
      URL.revokeObjectURL(svgUrl);
    }
  }
  const filename = `${stem}.png`;
  triggerBlobDownload(rendered.blob, filename);
  return {
    filename,
    width,
    height,
    pixelWidth: rendered.pixelWidth,
    pixelHeight: rendered.pixelHeight,
    scale: rendered.scale,
    downscaled: rendered.scale < 0.85,
  };
}
