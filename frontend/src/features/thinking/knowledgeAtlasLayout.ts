import type {
  AtlasBridgeEdge,
  AtlasDocCitation,
  AtlasGraphHub,
  AtlasReferenceDoc,
  WorkspaceKnowledgeAtlas,
} from './api';

export type AtlasLensMode = 'all' | 'co_citation' | 'open_issues' | 'formulas' | 'conclusions';

export type AtlasEmptyMode = 'workspace_empty' | 'filtered_empty';

export type AtlasLabelPlacement = 'above' | 'below';

export type AtlasNodeBoundary =
  | { kind: 'circle'; r: number }
  | { kind: 'rect'; halfW: number; halfH: number };

export const ATLAS_DOC_PILL_CO_CITED = { w: 56, h: 28 } as const;
export const ATLAS_DOC_PILL_SINGLE = { w: 44, h: 24 } as const;

export type AtlasSelection =
  | { kind: 'hub'; id: string }
  | { kind: 'doc'; id: string }
  | null;

export interface PositionedAtlasHub {
  hub: AtlasGraphHub;
  x: number;
  y: number;
  radius: number;
  ring: 'connected' | 'isolated';
  labelPlacement: AtlasLabelPlacement;
}

export interface PositionedAtlasDoc {
  doc: AtlasReferenceDoc;
  x: number;
  y: number;
  radius: number;
  labelPlacement: AtlasLabelPlacement;
}

export interface PositionedAtlasBridge {
  edge: AtlasBridgeEdge;
  pathD: string;
  strokeWidth: number;
}

export interface PositionedDocTether {
  id: string;
  docId: string;
  hubId: string;
  isCoCited: boolean;
  pathD: string;
}

export interface AtlasOrbitGuide {
  rx: number;
  ry: number;
}

export interface KnowledgeAtlasLayoutResult {
  width: number;
  height: number;
  centerX: number;
  centerY: number;
  isDense: boolean;
  orbitGuides: AtlasOrbitGuide[];
  hubs: PositionedAtlasHub[];
  docs: PositionedAtlasDoc[];
  bridges: PositionedAtlasBridge[];
  tethers: PositionedDocTether[];
  hubById: Map<string, PositionedAtlasHub>;
  docById: Map<string, PositionedAtlasDoc>;
}

export interface AtlasVisibleLabelsResult {
  visibleHubIds: Set<string>;
  visibleDocIds: Set<string>;
  totalHubCount: number;
  hiddenHubLabelCount: number;
}

export const ATLAS_STAGE_WIDTH = 920;
export const ATLAS_STAGE_HEIGHT = 600;
export const ATLAS_DENSE_HUB_THRESHOLD = 14;
export const ATLAS_LABEL_DECLUTTER_THRESHOLD = 20;

export function truncateAtlasLabel(raw: string, maxChars: number): string {
  const clean = raw.trim();
  if (clean.length <= maxChars) return clean;
  return `${clean.slice(0, Math.max(1, maxChars - 1))}…`;
}

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function computeHubImportance(hub: AtlasGraphHub): number {
  return (
    hub.cited_doc_count * 5 +
    hub.shared_bridge_count * 3 +
    hub.open_issue_count * 1.6 +
    hub.formula_count * 1.2 +
    Math.log2(Math.max(0, hub.node_count) + 2)
  );
}

function estimateEllipsePerimeter(rx: number, ry: number): number {
  const sum = rx + ry;
  const radicand = Math.max(0, (3 * rx + ry) * (rx + 3 * ry));
  return Math.PI * (3 * sum - Math.sqrt(radicand));
}

interface AllocatedEllipticalRing {
  rx: number;
  ry: number;
  hubs: AtlasGraphHub[];
  ringIndex: number;
}

function allocateEllipticalRings(
  hubs: AtlasGraphHub[],
  startRx: number,
  startRy: number,
  stepRx: number,
  stepRy: number,
  arcPitch: number,
): { rings: AllocatedEllipticalRing[]; maxRx: number; maxRy: number } {
  const rings: AllocatedEllipticalRing[] = [];
  let cursor = 0;
  let ringIndex = 0;
  let maxRx = 0;
  let maxRy = 0;
  while (cursor < hubs.length) {
    const rx = startRx + ringIndex * stepRx;
    const ry = startRy + ringIndex * stepRy;
    const capacity = Math.max(8, Math.floor(estimateEllipsePerimeter(rx, ry) / arcPitch));
    const slice = hubs.slice(cursor, cursor + capacity);
    rings.push({ rx, ry, hubs: slice, ringIndex });
    maxRx = rx;
    maxRy = ry;
    cursor += slice.length;
    ringIndex += 1;
  }
  return { rings, maxRx, maxRy };
}

export function computeHubRadius(nodeCount: number): number {
  const safe = Math.max(0, nodeCount);
  return Math.round(clamp(19 + 4.2 * Math.log2(safe + 2), 22, 39) * 10) / 10;
}

/**
 * 区分「真冷启动空库」与「当前筛选/透镜下暂无匹配结果」，避免空库提示误导用户切换透镜。
 */
export function resolveAtlasEmptyMode(atlas: WorkspaceKnowledgeAtlas | null): AtlasEmptyMode {
  if (
    !atlas ||
    (atlas.summary.total_hubs === 0 &&
      atlas.summary.cited_doc_count === 0 &&
      atlas.hubs.length === 0 &&
      atlas.documents.length === 0)
  ) {
    return 'workspace_empty';
  }
  return 'filtered_empty';
}

/**
 * 按 Unicode 字符宽窄估算 SVG 单行标签像素宽度，用于渲染贴合文字的背景衬底胶囊。
 */
export function measureAtlasLabelWidth(text: string, fontSize: number): number {
  let emWidth = 0;
  for (const ch of text) {
    const code = ch.codePointAt(0) ?? 0;
    if (ch === '…') {
      emWidth += 0.9;
    } else if (code >= 0x2e80) {
      emWidth += 1.02;
    } else if (ch === ' ' || ch === '.' || ch === ':' || ch === '·' || ch === 'i' || ch === 'l') {
      emWidth += 0.4;
    } else if (code >= 0x41 && code <= 0x5a) {
      emWidth += 0.72;
    } else {
      emWidth += 0.62;
    }
  }
  return Math.max(32, Math.round((emWidth * fontSize + 12) * 10) / 10);
}

function hubMatchesQuery(hub: AtlasGraphHub, needle: string): boolean {
  if (!needle) return true;
  if (hub.title.toLowerCase().includes(needle)) return true;
  if (hub.preview.toLowerCase().includes(needle)) return true;
  if (hub.concepts.some((c) => c.toLowerCase().includes(needle))) return true;
  if (hub.cited_docs.some((d) => d.title.toLowerCase().includes(needle))) return true;
  if (
    hub.highlights.some(
      (h) =>
        h.label.toLowerCase().includes(needle) ||
        (h.tag ? h.tag.toLowerCase().includes(needle) : false) ||
        (h.latex ? h.latex.toLowerCase().includes(needle) : false),
    )
  ) {
    return true;
  }
  return false;
}

function docMatchesQuery(doc: AtlasReferenceDoc, needle: string): boolean {
  if (!needle) return true;
  if (doc.title.toLowerCase().includes(needle)) return true;
  return doc.citations.some(
    (c) =>
      c.hub_title.toLowerCase().includes(needle) ||
      (c.node_label ? c.node_label.toLowerCase().includes(needle) : false) ||
      (c.anchor_quote ? c.anchor_quote.toLowerCase().includes(needle) : false),
  );
}

/**
 * 按贪心角向亲和度对关联画板排序：共享共引文献与高权重概念桥接的画板相邻排布，显著缩短弦长并减少交叉。
 */
function orderConnectedHubsByAffinity(
  hubs: AtlasGraphHub[],
  bridges: AtlasBridgeEdge[],
): AtlasGraphHub[] {
  if (hubs.length <= 2) {
    return [...hubs].sort((a, b) => a.hub_id.localeCompare(b.hub_id));
  }
  const affinity = new Map<string, Map<string, number>>();
  const ensureRow = (id: string): Map<string, number> => {
    let row = affinity.get(id);
    if (!row) {
      row = new Map<string, number>();
      affinity.set(id, row);
    }
    return row;
  };
  for (const h of hubs) ensureRow(h.hub_id);
  for (const br of bridges) {
    const rowA = affinity.get(br.source_hub_id);
    const rowB = affinity.get(br.target_hub_id);
    if (!rowA || !rowB) continue;
    const bonus = br.bridge_kind === 'co_citation' || br.bridge_kind === 'hybrid' ? 2.5 : 0;
    const w = br.weight + bonus;
    rowA.set(br.target_hub_id, (rowA.get(br.target_hub_id) ?? 0) + w);
    rowB.set(br.source_hub_id, (rowB.get(br.source_hub_id) ?? 0) + w);
  }

  const remaining = new Map<string, AtlasGraphHub>(hubs.map((h) => [h.hub_id, h]));
  const ordered: AtlasGraphHub[] = [];

  const pickSeed = (): AtlasGraphHub => {
    let best: AtlasGraphHub | null = null;
    let bestScore = -1;
    for (const h of remaining.values()) {
      const deg = h.shared_bridge_count * 2 + h.cited_doc_count * 3 + Math.min(h.node_count, 50) * 0.01;
      if (
        deg > bestScore ||
        (deg === bestScore && best !== null && h.hub_id.localeCompare(best.hub_id) < 0)
      ) {
        best = h;
        bestScore = deg;
      }
    }
    return best ?? Array.from(remaining.values())[0]!;
  };

  let current = pickSeed();
  remaining.delete(current.hub_id);
  ordered.push(current);

  while (remaining.size > 0) {
    const row = affinity.get(current.hub_id);
    let nextHub: AtlasGraphHub | null = null;
    let bestAffinity = 0;
    if (row) {
      for (const cand of remaining.values()) {
        const w = row.get(cand.hub_id) ?? 0;
        if (
          w > bestAffinity ||
          (w > 0 && w === bestAffinity && nextHub && cand.hub_id.localeCompare(nextHub.hub_id) < 0)
        ) {
          bestAffinity = w;
          nextHub = cand;
        }
      }
    }
    if (!nextHub) {
      nextHub = pickSeed();
    }
    remaining.delete(nextHub.hub_id);
    ordered.push(nextHub);
    current = nextHub;
  }
  return ordered;
}

function evalQuadBezier(
  x0: number,
  y0: number,
  cx: number,
  cy: number,
  x1: number,
  y1: number,
  t: number,
): [number, number] {
  const mt = 1 - t;
  return [
    mt * mt * x0 + 2 * mt * t * cx + t * t * x1,
    mt * mt * y0 + 2 * mt * t * cy + t * t * y1,
  ];
}

function isInsideNodeBoundary(
  px: number,
  py: number,
  ox: number,
  oy: number,
  boundary: AtlasNodeBoundary,
  gap: number,
): boolean {
  if (boundary.kind === 'circle') {
    return Math.hypot(px - ox, py - oy) < boundary.r + gap;
  }
  return Math.abs(px - ox) < boundary.halfW + gap && Math.abs(py - oy) < boundary.halfH + gap;
}

/**
 * 利用 de Casteljau 细分将二次贝塞尔连线精确裁剪到起止节点外边界 + gap 处，防止曲线穿刺圆盘或胶囊。
 */
export function trimQuadraticCurveToBoundaries(
  x0: number,
  y0: number,
  x1: number,
  y1: number,
  ctrlX: number,
  ctrlY: number,
  startBoundary: AtlasNodeBoundary,
  endBoundary: AtlasNodeBoundary,
  gap = 3,
): string {
  const sampleStep = 0.02;

  let tStart = 0;
  if (isInsideNodeBoundary(x0, y0, x0, y0, startBoundary, gap)) {
    let foundOutside = false;
    let hi = sampleStep;
    while (hi <= 1) {
      const [sx, sy] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, hi);
      if (!isInsideNodeBoundary(sx, sy, x0, y0, startBoundary, gap)) {
        foundOutside = true;
        break;
      }
      hi += sampleStep;
    }
    if (foundOutside) {
      let lo = Math.max(0, hi - sampleStep);
      let upper = Math.min(1, hi);
      for (let i = 0; i < 12; i++) {
        const mid = (lo + upper) * 0.5;
        const [mx, my] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, mid);
        if (isInsideNodeBoundary(mx, my, x0, y0, startBoundary, gap)) lo = mid;
        else upper = mid;
      }
      tStart = upper;
    }
  }

  let tEnd = 1;
  if (isInsideNodeBoundary(x1, y1, x1, y1, endBoundary, gap)) {
    let foundOutside = false;
    let lo = 1 - sampleStep;
    while (lo >= tStart) {
      const [ex, ey] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, lo);
      if (!isInsideNodeBoundary(ex, ey, x1, y1, endBoundary, gap)) {
        foundOutside = true;
        break;
      }
      lo -= sampleStep;
    }
    if (foundOutside) {
      let lower = Math.max(tStart, lo);
      let hi = Math.min(1, lo + sampleStep);
      for (let i = 0; i < 12; i++) {
        const mid = (lower + hi) * 0.5;
        const [mx, my] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, mid);
        if (isInsideNodeBoundary(mx, my, x1, y1, endBoundary, gap)) hi = mid;
        else lower = mid;
      }
      tEnd = lower;
    }
  }

  if (tStart >= tEnd - 0.02) {
    return `M ${x0.toFixed(1)} ${y0.toFixed(1)} Q ${ctrlX.toFixed(1)} ${ctrlY.toFixed(1)} ${x1.toFixed(1)} ${y1.toFixed(1)}`;
  }

  // 先在 tStart 分割得到右半段 [tStart, 1]
  const [a0x, a0y] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, tStart);
  const a1x = (1 - tStart) * ctrlX + tStart * x1;
  const a1y = (1 - tStart) * ctrlY + tStart * y1;

  // 再在 u = (tEnd - tStart) / (1 - tStart) 分割得到目标段 [tStart, tEnd]
  const u = (tEnd - tStart) / (1 - tStart);
  const q1x = (1 - u) * a0x + u * a1x;
  const q1y = (1 - u) * a0y + u * a1y;
  const [q2x, q2y] = evalQuadBezier(x0, y0, ctrlX, ctrlY, x1, y1, tEnd);

  return `M ${a0x.toFixed(1)} ${a0y.toFixed(1)} Q ${q1x.toFixed(1)} ${q1y.toFixed(1)} ${q2x.toFixed(1)} ${q2y.toFixed(1)}`;
}

function buildTrimmedQuadraticCurve(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  cx: number,
  cy: number,
  pullFactor: number,
  startBoundary: AtlasNodeBoundary,
  endBoundary: AtlasNodeBoundary,
  gap = 3,
): string {
  const midX = (x1 + x2) * 0.5;
  const midY = (y1 + y2) * 0.5;
  const ctrlX = midX + (cx - midX) * pullFactor;
  const ctrlY = midY + (cy - midY) * pullFactor;
  return trimQuadraticCurveToBoundaries(x1, y1, x2, y2, ctrlX, ctrlY, startBoundary, endBoundary, gap);
}

/**
 * 确定性无抖动同心认知星图布局：
 * - 核心内环：跨画板共引文献锚点（位于引用它的多张画板的加权质心处）；
 * - 主环：存在跨画板共引或概念桥接的活跃思考画板/日记图谱（按角向亲和度排布）；
 * - 外环：独立画板与单画板独引文献；
 * - 固定迭代解析式斥力消碰，保证零重叠、零随机种子抖动。
 */
export function computeKnowledgeAtlasLayout(
  atlas: WorkspaceKnowledgeAtlas,
  options: {
    lens?: AtlasLensMode;
    query?: string;
    hideIsolated?: boolean;
    width?: number;
    height?: number;
  } = {},
): KnowledgeAtlasLayoutResult {
  const lens: AtlasLensMode = options.lens ?? 'all';
  const needle = (options.query ?? '').trim().toLowerCase();
  const hideIsolated = Boolean(options.hideIsolated);
  const baseWidth = options.width ?? ATLAS_STAGE_WIDTH;
  const baseHeight = options.height ?? ATLAS_STAGE_HEIGHT;

  // 1. 按视角（Lens）与搜索词过滤画板与文献
  const matchedDocIds = new Set<string>();
  const docCitingHubIds = new Map<string, Set<string>>();
  for (const doc of atlas.documents) {
    const hset = new Set<string>();
    for (const c of doc.citations) hset.add(c.hub_id);
    docCitingHubIds.set(doc.doc_id, hset);
    if (needle && docMatchesQuery(doc, needle)) {
      matchedDocIds.add(doc.doc_id);
    }
  }

  const hasCoCitedDocs = atlas.documents.some((d) => d.is_co_cited);

  const keptHubIds = new Set<string>();
  for (const hub of atlas.hubs) {
    let passLens = true;
    if (lens === 'co_citation') {
      const citesRelevantDoc = hub.cited_docs.some((d) => {
        const fullDoc = atlas.documents.find((ad) => ad.doc_id === d.doc_id);
        return hasCoCitedDocs ? Boolean(fullDoc?.is_co_cited) : Boolean(fullDoc);
      });
      passLens = citesRelevantDoc;
    } else if (lens === 'open_issues') {
      passLens = hub.open_issue_count > 0;
    } else if (lens === 'formulas') {
      passLens = hub.formula_count > 0;
    } else if (lens === 'conclusions') {
      passLens = hub.conclusion_count > 0;
    }
    if (!passLens) continue;

    if (!needle) {
      keptHubIds.add(hub.hub_id);
    } else if (
      hubMatchesQuery(hub, needle) ||
      hub.cited_docs.some((d) => matchedDocIds.has(d.doc_id))
    ) {
      keptHubIds.add(hub.hub_id);
    }
  }

  // 若搜索命中某篇共引文献，保留其关联且符合当前 lens 的全部画板
  if (needle && matchedDocIds.size > 0) {
    for (const docId of matchedDocIds) {
      const hset = docCitingHubIds.get(docId);
      if (!hset) continue;
      for (const hid of hset) {
        const hub = atlas.hubs.find((h) => h.hub_id === hid);
        if (!hub) continue;
        if (lens === 'open_issues' && hub.open_issue_count === 0) continue;
        if (lens === 'formulas' && hub.formula_count === 0) continue;
        if (lens === 'conclusions' && hub.conclusion_count === 0) continue;
        keptHubIds.add(hid);
      }
    }
  }

  const filteredHubs = atlas.hubs.filter((h) => keptHubIds.has(h.hub_id));
  const filteredBridges = atlas.bridges.filter((b) => {
    if (!keptHubIds.has(b.source_hub_id) || !keptHubIds.has(b.target_hub_id)) return false;
    if (lens === 'co_citation') {
      return b.bridge_kind === 'co_citation' || b.bridge_kind === 'hybrid';
    }
    return true;
  });

  const filteredDocs = atlas.documents.filter((doc) => {
    if (lens === 'co_citation' && hasCoCitedDocs && !doc.is_co_cited) {
      return false;
    }
    const activeCitations = doc.citations.filter((c) => keptHubIds.has(c.hub_id));
    if (activeCitations.length === 0) return false;
    if (lens === 'all' && atlas.documents.length > 14 && !doc.is_co_cited && !needle) {
      // 文档极多时，全景默认聚焦共引文献，避免单画板私有附件挤占外圈
      return false;
    }
    return true;
  });

  const activeDocIds = new Set(filteredDocs.map((d) => d.doc_id));
  const bridgeHubSet = new Set<string>();
  for (const br of filteredBridges) {
    bridgeHubSet.add(br.source_hub_id);
    bridgeHubSet.add(br.target_hub_id);
  }
  for (const doc of filteredDocs) {
    for (const c of doc.citations) {
      if (keptHubIds.has(c.hub_id)) bridgeHubSet.add(c.hub_id);
    }
  }

  const connectedHubsRaw = filteredHubs.filter((h) => bridgeHubSet.has(h.hub_id));
  const isolatedHubsRaw = filteredHubs.filter((h) => !bridgeHubSet.has(h.hub_id));
  const isolatedHubs =
    hideIsolated && connectedHubsRaw.length > 0
      ? []
      : [...isolatedHubsRaw].sort((a, b) => {
          if (b.node_count !== a.node_count) return b.node_count - a.node_count;
          if (b.open_issue_count !== a.open_issue_count) return b.open_issue_count - a.open_issue_count;
          return a.hub_id.localeCompare(b.hub_id);
        });

  const coCitedDocs = filteredDocs.filter((d) => d.is_co_cited);
  const singleDocs = filteredDocs.filter((d) => !d.is_co_cited);

  const visibleHubCount = connectedHubsRaw.length + isolatedHubs.length;
  const isDense = visibleHubCount > ATLAS_DENSE_HUB_THRESHOLD || coCitedDocs.length > 6;

  let width = baseWidth;
  let height = baseHeight;
  let cx = width * 0.5;
  let cy = height * 0.5;

  const positionedHubs: PositionedAtlasHub[] = [];
  const hubById = new Map<string, PositionedAtlasHub>();
  const orbitGuides: AtlasOrbitGuide[] = [];
  let coCitedCoreMaxRx = 112;
  let coCitedCoreMaxRy = 86;

  // 2. 排布主环（Connected Hubs）与外环（Isolated Hubs）
  if (!isDense) {
    const connectedHubs = orderConnectedHubsByAffinity(connectedHubsRaw, filteredBridges);
    if (connectedHubs.length === 1 && isolatedHubs.length === 0 && filteredDocs.length === 0) {
      const only = connectedHubs[0]!;
      const item: PositionedAtlasHub = {
        hub: only,
        x: cx,
        y: cy,
        radius: computeHubRadius(only.node_count),
        ring: 'connected',
        labelPlacement: 'below',
      };
      positionedHubs.push(item);
      hubById.set(only.hub_id, item);
    } else {
      const connCount = connectedHubs.length;
      const baseRx = connCount <= 6 ? 196 : 218;
      const baseRy = connCount <= 6 ? 156 : 174;
      for (let i = 0; i < connCount; i++) {
        const hub = connectedHubs[i]!;
        const angle = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(1, connCount);
        const stagger = connCount > 9 ? (i % 2 === 0 ? 1 : 0.88) : 1;
        const item: PositionedAtlasHub = {
          hub,
          x: cx + Math.cos(angle) * baseRx * stagger,
          y: cy + Math.sin(angle) * baseRy * stagger,
          radius: computeHubRadius(hub.node_count),
          ring: 'connected',
          labelPlacement: 'below',
        };
        positionedHubs.push(item);
        hubById.set(hub.hub_id, item);
      }

      const isoCount = isolatedHubs.length;
      if (isoCount > 0) {
        const outerRx = connCount > 0 ? Math.min(width * 0.42, baseRx + 106) : 204;
        const outerRy = connCount > 0 ? Math.min(height * 0.4, baseRy + 72) : 162;
        for (let i = 0; i < isoCount; i++) {
          const hub = isolatedHubs[i]!;
          const angle = -Math.PI / 2 + Math.PI / Math.max(4, isoCount) + (2 * Math.PI * i) / isoCount;
          const item: PositionedAtlasHub = {
            hub,
            x: cx + Math.cos(angle) * outerRx,
            y: cy + Math.sin(angle) * outerRy,
            radius: computeHubRadius(hub.node_count),
            ring: 'isolated',
            labelPlacement: 'below',
          };
          positionedHubs.push(item);
          hubById.set(hub.hub_id, item);
        }
      }

      if (visibleHubCount > 2) {
        orbitGuides.push({ rx: 216, ry: 172 });
        if (coCitedDocs.length > 0) {
          orbitGuides.push({ rx: 96, ry: 76 });
        }
      }
    }
  } else {
    // 高密度多同心椭圆层布局：动态扩展世界画布尺寸，确保 36~240+ 画板零挤爆、零重叠
    const connectedByImportance = [...connectedHubsRaw].sort((a, b) => {
      const diff = computeHubImportance(b) - computeHubImportance(a);
      if (Math.abs(diff) > 1e-6) return diff;
      return a.hub_id.localeCompare(b.hub_id);
    });

    const coreRx = coCitedDocs.length > 0 ? Math.max(96, 68 + Math.sqrt(coCitedDocs.length) * 34) : 0;
    const coreRy = Math.round(coreRx * 0.76);
    coCitedCoreMaxRx = Math.max(92, coreRx + 18);
    coCitedCoreMaxRy = Math.max(72, coreRy + 14);

    const connStartRx = Math.max(210, coreRx + 126);
    const connStartRy = Math.round(connStartRx * 0.76);
    const connPlan = allocateEllipticalRings(
      connectedByImportance,
      connStartRx,
      connStartRy,
      114,
      88,
      104,
    );

    const isoStartRx = connectedByImportance.length > 0 ? connPlan.maxRx + 128 : 144;
    const isoStartRy = connectedByImportance.length > 0 ? connPlan.maxRy + 98 : 110;
    const isoPlan = allocateEllipticalRings(isolatedHubs, isoStartRx, isoStartRy, 108, 84, 96);

    const outerRx = Math.max(connPlan.maxRx, isoPlan.maxRx, 240) + (singleDocs.length > 0 ? 96 : 0);
    const outerRy = Math.max(connPlan.maxRy, isoPlan.maxRy, 180) + (singleDocs.length > 0 ? 76 : 0);

    width = Math.max(baseWidth, Math.ceil((outerRx + 116) * 2));
    height = Math.max(baseHeight, Math.ceil((outerRy + 88) * 2));
    cx = width * 0.5;
    cy = height * 0.5;

    if (coCitedDocs.length > 0) {
      orbitGuides.push({ rx: Math.round(coreRx), ry: Math.round(coreRy) });
    }

    for (const ring of connPlan.rings) {
      const orderedRingHubs = orderConnectedHubsByAffinity(ring.hubs, filteredBridges);
      const count = orderedRingHubs.length;
      const phase = ring.ringIndex % 2 === 1 ? Math.PI / Math.max(1, count) : 0;
      orbitGuides.push({ rx: Math.round(ring.rx), ry: Math.round(ring.ry) });
      for (let i = 0; i < count; i++) {
        const hub = orderedRingHubs[i]!;
        const angle = -Math.PI / 2 + phase + (2 * Math.PI * i) / Math.max(1, count);
        const item: PositionedAtlasHub = {
          hub,
          x: cx + Math.cos(angle) * ring.rx,
          y: cy + Math.sin(angle) * ring.ry,
          radius: computeHubRadius(hub.node_count),
          ring: 'connected',
          labelPlacement: 'below',
        };
        positionedHubs.push(item);
        hubById.set(hub.hub_id, item);
      }
    }

    for (const ring of isoPlan.rings) {
      const count = ring.hubs.length;
      const phase = ((ring.ringIndex + connPlan.rings.length) % 2 === 1 ? Math.PI / Math.max(1, count) : 0);
      orbitGuides.push({ rx: Math.round(ring.rx), ry: Math.round(ring.ry) });
      for (let i = 0; i < count; i++) {
        const hub = ring.hubs[i]!;
        const angle = -Math.PI / 2 + phase + (2 * Math.PI * i) / Math.max(1, count);
        const item: PositionedAtlasHub = {
          hub,
          x: cx + Math.cos(angle) * ring.rx,
          y: cy + Math.sin(angle) * ring.ry,
          radius: computeHubRadius(hub.node_count),
          ring: 'isolated',
          labelPlacement: 'below',
        };
        positionedHubs.push(item);
        hubById.set(hub.hub_id, item);
      }
    }
  }

  // 3. 排布共引文献核心锚点（位于引用画板的向心加权质心）与单引文献卫星节点
  const positionedDocs: PositionedAtlasDoc[] = [];
  const docById = new Map<string, PositionedAtlasDoc>();

  for (let idx = 0; idx < coCitedDocs.length; idx++) {
    const doc = coCitedDocs[idx]!;
    const citingPositions: PositionedAtlasHub[] = [];
    const seen = new Set<string>();
    for (const c of doc.citations) {
      if (seen.has(c.hub_id)) continue;
      const ph = hubById.get(c.hub_id);
      if (ph) {
        seen.add(c.hub_id);
        citingPositions.push(ph);
      }
    }
    let x = cx;
    let y = cy;
    if (citingPositions.length >= 2) {
      const avgX = citingPositions.reduce((acc, p) => acc + p.x, 0) / citingPositions.length;
      const avgY = citingPositions.reduce((acc, p) => acc + p.y, 0) / citingPositions.length;
      const pullRatio = isDense ? 0.34 : 0.46;
      x = cx + (avgX - cx) * pullRatio;
      y = cy + (avgY - cy) * pullRatio;
      if (isDense) {
        const nx = (x - cx) / Math.max(1, coCitedCoreMaxRx);
        const ny = (y - cy) / Math.max(1, coCitedCoreMaxRy);
        const norm = Math.hypot(nx, ny);
        if (norm > 1) {
          x = cx + (x - cx) / norm;
          y = cy + (y - cy) / norm;
        }
      }
    } else if (coCitedDocs.length > 1) {
      const angle = (2 * Math.PI * idx) / coCitedDocs.length;
      const spread = isDense ? Math.min(coCitedCoreMaxRx * 0.72, 56 + idx * 6) : 58;
      x = cx + Math.cos(angle) * spread;
      y = cy + Math.sin(angle) * spread * 0.78;
    }
    // 防止多个完全同质心的共引文献退化到同一点
    if (coCitedDocs.length > 1) {
      const tinyAngle = (2 * Math.PI * idx) / coCitedDocs.length;
      const jitter = isDense ? 22 : 14;
      x += Math.cos(tinyAngle) * jitter;
      y += Math.sin(tinyAngle) * jitter;
    }
    const item: PositionedAtlasDoc = {
      doc,
      x,
      y,
      radius: clamp(16 + doc.cited_hub_count * 2, 18, 26),
      labelPlacement: 'below',
    };
    positionedDocs.push(item);
    docById.set(doc.doc_id, item);
  }

  for (let idx = 0; idx < singleDocs.length; idx++) {
    const doc = singleDocs[idx]!;
    const firstCitation = doc.citations.find((c) => hubById.has(c.hub_id));
    const host = firstCitation ? hubById.get(firstCitation.hub_id) : undefined;
    let x = cx;
    let y = cy;
    if (host) {
      const dx = host.x - cx;
      const dy = host.y - cy;
      const norm = Math.hypot(dx, dy) || 1;
      const ux = dx / norm;
      const uy = dy / norm;
      const tangentOffset = ((idx % 3) - 1) * 28;
      x = host.x + ux * (host.radius + 64) - uy * tangentOffset;
      y = host.y + uy * (host.radius + 64) + ux * tangentOffset;
    }
    const item: PositionedAtlasDoc = {
      doc,
      x,
      y,
      radius: 16,
      labelPlacement: 'below',
    };
    positionedDocs.push(item);
    docById.set(doc.doc_id, item);
  }

  // 4. 确定性碰撞消解（常规 5 轮、高密度最多 16 轮解析推开并早停，保证 140+ 画板零重叠零越界）
  interface DiscBody {
    x: number;
    y: number;
    r: number;
    apply: (nx: number, ny: number) => void;
  }
  const hubCollisionPad = isDense ? 14 : 16;
  const bodies: DiscBody[] = [
    ...positionedHubs.map((h) => ({
      x: h.x,
      y: h.y,
      r: h.radius + hubCollisionPad,
      apply: (nx: number, ny: number) => {
        h.x = nx;
        h.y = ny;
      },
    })),
    ...positionedDocs.map((d) => ({
      x: d.x,
      y: d.y,
      r: Math.max(d.radius + 20, 38),
      apply: (nx: number, ny: number) => {
        d.x = nx;
        d.y = ny;
      },
    })),
  ];

  const padX = 82;
  const padY = 56;
  const maxPasses = isDense ? 16 : 5;
  for (let pass = 0; pass < maxPasses; pass++) {
    let maxOverlap = 0;
    for (let i = 0; i < bodies.length; i++) {
      const bi = bodies[i]!;
      for (let j = i + 1; j < bodies.length; j++) {
        const bj = bodies[j]!;
        let dx = bj.x - bi.x;
        let dy = bj.y - bi.y;
        let dist = Math.hypot(dx, dy);
        const minDist = bi.r + bj.r;
        if (dist < minDist) {
          const overlap = minDist - dist;
          if (overlap > maxOverlap) maxOverlap = overlap;
          if (dist < 0.01) {
            dx = 1;
            dy = 0.25;
            dist = Math.hypot(dx, dy);
          }
          const push = overlap * 0.5;
          const ux = dx / dist;
          const uy = dy / dist;
          bi.x -= ux * push;
          bi.y -= uy * push;
          bj.x += ux * push;
          bj.y += uy * push;
        }
      }
    }
    for (const b of bodies) {
      b.x = clamp(b.x, padX, width - padX);
      b.y = clamp(b.y, padY, height - padY);
    }
    if (isDense && maxOverlap < 0.25) {
      break;
    }
  }
  for (const b of bodies) {
    b.apply(Math.round(b.x * 10) / 10, Math.round(b.y * 10) / 10);
  }

  for (const h of positionedHubs) {
    h.labelPlacement = h.y < cy - 28 ? 'above' : 'below';
  }
  for (const d of positionedDocs) {
    d.labelPlacement = d.doc.is_co_cited && d.y < cy - 18 ? 'above' : 'below';
  }
  // 文献宽标题胶囊专项防叠：若两个相邻文献节点在水平方向存在标题宽度交叠且 y 接近，自动交错上下标签朝向
  const docsSortedByX = [...positionedDocs].sort((a, b) => a.x - b.x);
  for (let i = 1; i < docsSortedByX.length; i++) {
    const prev = docsSortedByX[i - 1]!;
    const curr = docsSortedByX[i]!;
    if (
      curr.labelPlacement === prev.labelPlacement &&
      Math.abs(curr.x - prev.x) < 176 &&
      Math.abs(curr.y - prev.y) < 42
    ) {
      curr.labelPlacement = prev.labelPlacement === 'below' ? 'above' : 'below';
    }
  }

  // 5. 生成裁剪至节点外边界的平滑二次贝塞尔桥接曲线与文献系留线
  const positionedBridges: PositionedAtlasBridge[] = [];
  for (const edge of filteredBridges) {
    const src = hubById.get(edge.source_hub_id);
    const dst = hubById.get(edge.target_hub_id);
    if (!src || !dst) continue;
    const pull = edge.bridge_kind === 'concept' ? 0.22 : 0.34;
    positionedBridges.push({
      edge,
      pathD: buildTrimmedQuadraticCurve(
        src.x,
        src.y,
        dst.x,
        dst.y,
        cx,
        cy,
        pull,
        { kind: 'circle', r: src.radius },
        { kind: 'circle', r: dst.radius },
        2.5,
      ),
      strokeWidth: clamp(1.25 + edge.weight * 0.36, 1.35, 3.8),
    });
  }

  const tethers: PositionedDocTether[] = [];
  for (const doc of filteredDocs) {
    if (!activeDocIds.has(doc.doc_id)) continue;
    const pDoc = docById.get(doc.doc_id);
    if (!pDoc) continue;
    const pill = doc.is_co_cited ? ATLAS_DOC_PILL_CO_CITED : ATLAS_DOC_PILL_SINGLE;
    const linkedHubs = new Set<string>();
    for (const c of doc.citations) {
      if (linkedHubs.has(c.hub_id)) continue;
      const pHub = hubById.get(c.hub_id);
      if (!pHub) continue;
      linkedHubs.add(c.hub_id);
      tethers.push({
        id: `tether:${doc.doc_id}:${c.hub_id}`,
        docId: doc.doc_id,
        hubId: c.hub_id,
        isCoCited: doc.is_co_cited,
        pathD: buildTrimmedQuadraticCurve(
          pDoc.x,
          pDoc.y,
          pHub.x,
          pHub.y,
          cx,
          cy,
          0.14,
          { kind: 'rect', halfW: pill.w / 2, halfH: pill.h / 2 },
          { kind: 'circle', r: pHub.radius },
          2.5,
        ),
      });
    }
  }

  return {
    width,
    height,
    centerX: cx,
    centerY: cy,
    isDense,
    orbitGuides,
    hubs: positionedHubs,
    docs: positionedDocs,
    bridges: positionedBridges,
    tethers,
    hubById,
    docById,
  };
}

interface LabelBox {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

function boxesOverlap(a: LabelBox, b: LabelBox): boolean {
  return a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;
}

function boxOverlapsCircle(box: LabelBox, cx: number, cy: number, r: number): boolean {
  const nearestX = clamp(cx, box.x1, box.x2);
  const nearestY = clamp(cy, box.y1, box.y2);
  return Math.hypot(cx - nearestX, cy - nearestY) < r;
}

function computeHubCaptionBox(pHub: PositionedAtlasHub, padX: number, padY: number): LabelBox {
  const caption = truncateAtlasLabel(pHub.hub.title, 16);
  const w = measureAtlasLabelWidth(caption, 11.5);
  const h = 18;
  const cy = pHub.labelPlacement === 'above' ? pHub.y - (pHub.radius + 14) : pHub.y + (pHub.radius + 15);
  return {
    x1: pHub.x - w * 0.5 - padX,
    y1: cy - h * 0.5 - padY,
    x2: pHub.x + w * 0.5 + padX,
    y2: cy + h * 0.5 + padY,
  };
}

function computeDocCaptionBox(pDoc: PositionedAtlasDoc, padX: number, padY: number): LabelBox {
  const pill = pDoc.doc.is_co_cited ? ATLAS_DOC_PILL_CO_CITED : ATLAS_DOC_PILL_SINGLE;
  const caption = truncateAtlasLabel(pDoc.doc.title, 15);
  const w = measureAtlasLabelWidth(caption, 11);
  const h = 16;
  const cy =
    pDoc.labelPlacement === 'above'
      ? pDoc.y - (pill.h * 0.5 + 12)
      : pDoc.y + (pill.h * 0.5 + 13);
  return {
    x1: pDoc.x - w * 0.5 - padX,
    y1: cy - h * 0.5 - padY,
    x2: pDoc.x + w * 0.5 + padX,
    y2: cy + h * 0.5 + padY,
  };
}

/**
 * 高密度画布语义标签防叠裁剪：
 * - 画板 <= 20 个时全量展示全部标题；
 * - 画板 > 20 个时优先保证悬停/选中节点、直接邻域与共引文献标题可见，其余按权重贪心占位避免文字互相盖死；
 * - 放大视图后逐步放宽边距约束，显露局部细节标题。
 */
export function computeVisibleAtlasLabelIds(
  layout: KnowledgeAtlasLayoutResult,
  options: {
    zoom?: number;
    selection?: AtlasSelection;
    hoveredSelection?: AtlasSelection;
    activeHubIds?: ReadonlySet<string>;
    activeDocIds?: ReadonlySet<string>;
  } = {},
): AtlasVisibleLabelsResult {
  const totalHubCount = layout.hubs.length;
  if (totalHubCount <= ATLAS_LABEL_DECLUTTER_THRESHOLD) {
    return {
      visibleHubIds: new Set(layout.hubs.map((h) => h.hub.hub_id)),
      visibleDocIds: new Set(layout.docs.map((d) => d.doc.doc_id)),
      totalHubCount,
      hiddenHubLabelCount: 0,
    };
  }

  const zoom = Math.max(0.25, options.zoom ?? 1);
  const effectiveScale = (ATLAS_STAGE_WIDTH / Math.max(ATLAS_STAGE_WIDTH, layout.width)) * zoom;
  const padX = effectiveScale >= 1.25 ? 2 : 5;
  const padY = effectiveScale >= 1.25 ? 1 : 3;
  const checkCircleOcclusion = effectiveScale < 1.25;

  const visibleHubIds = new Set<string>();
  const visibleDocIds = new Set<string>();
  const placedBoxes: LabelBox[] = [];

  const forceSelect = (sel: AtlasSelection | undefined) => {
    if (!sel) return;
    if (sel.kind === 'hub') {
      const ph = layout.hubById.get(sel.id);
      if (ph && !visibleHubIds.has(sel.id)) {
        visibleHubIds.add(sel.id);
        placedBoxes.push(computeHubCaptionBox(ph, padX, padY));
      }
    } else {
      const pd = layout.docById.get(sel.id);
      if (pd && !visibleDocIds.has(sel.id)) {
        visibleDocIds.add(sel.id);
        placedBoxes.push(computeDocCaptionBox(pd, padX, padY));
      }
    }
  };

  // Tier 0: 悬停与当前选中节点始终展示标签并拥有最高占位权
  forceSelect(options.hoveredSelection);
  forceSelect(options.selection);

  const tryPlaceDoc = (pd: PositionedAtlasDoc): void => {
    if (visibleDocIds.has(pd.doc.doc_id)) return;
    const box = computeDocCaptionBox(pd, padX, padY);
    if (placedBoxes.some((existing) => boxesOverlap(existing, box))) return;
    visibleDocIds.add(pd.doc.doc_id);
    placedBoxes.push(box);
  };

  const tryPlaceHub = (ph: PositionedAtlasHub, allowCircleTouch: boolean): void => {
    if (visibleHubIds.has(ph.hub.hub_id)) return;
    const box = computeHubCaptionBox(ph, padX, padY);
    if (placedBoxes.some((existing) => boxesOverlap(existing, box))) return;
    if (checkCircleOcclusion && !allowCircleTouch) {
      for (const other of layout.hubs) {
        if (other.hub.hub_id === ph.hub.hub_id) continue;
        if (boxOverlapsCircle(box, other.x, other.y, other.radius + 2)) {
          return;
        }
      }
    }
    visibleHubIds.add(ph.hub.hub_id);
    placedBoxes.push(box);
  };

  const activeDocIds = options.activeDocIds ?? new Set<string>();
  const activeHubIds = options.activeHubIds ?? new Set<string>();

  // Tier 1: 邻域文献、共引文献与当前邻域画板
  for (const pd of layout.docs) {
    if (activeDocIds.has(pd.doc.doc_id) || pd.doc.is_co_cited) {
      tryPlaceDoc(pd);
    }
  }
  const activeHubs = layout.hubs
    .filter((ph) => activeHubIds.has(ph.hub.hub_id))
    .sort((a, b) => computeHubImportance(b.hub) - computeHubImportance(a.hub));
  for (const ph of activeHubs) {
    tryPlaceHub(ph, true);
  }

  // Tier 2: 其余文献与按重要度降序排布的锚点画板
  for (const pd of layout.docs) {
    tryPlaceDoc(pd);
  }
  const remainingHubs = layout.hubs
    .filter((ph) => !visibleHubIds.has(ph.hub.hub_id))
    .sort((a, b) => {
      const diff = computeHubImportance(b.hub) - computeHubImportance(a.hub);
      if (Math.abs(diff) > 1e-6) return diff;
      return a.hub.hub_id.localeCompare(b.hub.hub_id);
    });
  for (const ph of remainingHubs) {
    tryPlaceHub(ph, false);
  }

  return {
    visibleHubIds,
    visibleDocIds,
    totalHubCount,
    hiddenHubLabelCount: Math.max(0, totalHubCount - visibleHubIds.size),
  };
}

export function resolveAtlasDefaultSelection(
  layout: KnowledgeAtlasLayoutResult,
  preferredHubId?: string | null,
): AtlasSelection {
  if (preferredHubId && layout.hubById.has(preferredHubId)) {
    return { kind: 'hub', id: preferredHubId };
  }
  const topCoCited = layout.docs.find((d) => d.doc.is_co_cited);
  if (topCoCited && layout.hubs.length >= 2) {
    return { kind: 'hub', id: layout.hubs[0]!.hub.hub_id };
  }
  if (layout.hubs.length > 0) {
    return { kind: 'hub', id: layout.hubs[0]!.hub.hub_id };
  }
  if (layout.docs.length > 0) {
    return { kind: 'doc', id: layout.docs[0]!.doc.doc_id };
  }
  return null;
}

export function collectSelectionNeighborhood(
  layout: KnowledgeAtlasLayoutResult,
  selection: AtlasSelection,
): {
  activeHubIds: Set<string>;
  activeDocIds: Set<string>;
  activeBridgeIds: Set<string>;
  activeTetherIds: Set<string>;
} {
  const activeHubIds = new Set<string>();
  const activeDocIds = new Set<string>();
  const activeBridgeIds = new Set<string>();
  const activeTetherIds = new Set<string>();

  if (!selection) {
    return { activeHubIds, activeDocIds, activeBridgeIds, activeTetherIds };
  }

  if (selection.kind === 'hub') {
    activeHubIds.add(selection.id);
    for (const br of layout.bridges) {
      if (br.edge.source_hub_id === selection.id) {
        activeHubIds.add(br.edge.target_hub_id);
        activeBridgeIds.add(br.edge.edge_id);
      } else if (br.edge.target_hub_id === selection.id) {
        activeHubIds.add(br.edge.source_hub_id);
        activeBridgeIds.add(br.edge.edge_id);
      }
    }
    for (const t of layout.tethers) {
      if (t.hubId === selection.id) {
        activeDocIds.add(t.docId);
        activeTetherIds.add(t.id);
      }
    }
  } else {
    activeDocIds.add(selection.id);
    for (const t of layout.tethers) {
      if (t.docId === selection.id) {
        activeHubIds.add(t.hubId);
        activeTetherIds.add(t.id);
      }
    }
    for (const br of layout.bridges) {
      if (
        br.edge.shared_doc_ids.includes(selection.id) &&
        activeHubIds.has(br.edge.source_hub_id) &&
        activeHubIds.has(br.edge.target_hub_id)
      ) {
        activeBridgeIds.add(br.edge.edge_id);
      }
    }
  }

  return { activeHubIds, activeDocIds, activeBridgeIds, activeTetherIds };
}

export interface GroupedAtlasDocCitations {
  hubId: string;
  hubTitle: string;
  hubKind: AtlasDocCitation['hub_kind'];
  citations: Array<{
    citation: AtlasDocCitation;
    originalIndex: number;
  }>;
}

/**
 * 将单篇文献在多画板中的引用锚点按画板 ID 聚合，保留首次出现的画板与锚点顺序及原始扁平索引。
 */
export function groupAtlasDocCitationsByHub(
  citations: ReadonlyArray<AtlasDocCitation>,
): GroupedAtlasDocCitations[] {
  const groups: GroupedAtlasDocCitations[] = [];
  const groupByHubId = new Map<string, GroupedAtlasDocCitations>();
  citations.forEach((citation, originalIndex) => {
    const existing = groupByHubId.get(citation.hub_id);
    if (existing) {
      existing.citations.push({ citation, originalIndex });
      return;
    }
    const created: GroupedAtlasDocCitations = {
      hubId: citation.hub_id,
      hubTitle: citation.hub_title,
      hubKind: citation.hub_kind,
      citations: [{ citation, originalIndex }],
    };
    groupByHubId.set(citation.hub_id, created);
    groups.push(created);
  });
  return groups;
}
