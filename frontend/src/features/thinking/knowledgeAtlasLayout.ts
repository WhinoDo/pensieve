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

export interface KnowledgeAtlasLayoutResult {
  width: number;
  height: number;
  centerX: number;
  centerY: number;
  hubs: PositionedAtlasHub[];
  docs: PositionedAtlasDoc[];
  bridges: PositionedAtlasBridge[];
  tethers: PositionedDocTether[];
  hubById: Map<string, PositionedAtlasHub>;
  docById: Map<string, PositionedAtlasDoc>;
}

export const ATLAS_STAGE_WIDTH = 920;
export const ATLAS_STAGE_HEIGHT = 600;

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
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
    width?: number;
    height?: number;
  } = {},
): KnowledgeAtlasLayoutResult {
  const lens: AtlasLensMode = options.lens ?? 'all';
  const needle = (options.query ?? '').trim().toLowerCase();
  const width = options.width ?? ATLAS_STAGE_WIDTH;
  const height = options.height ?? ATLAS_STAGE_HEIGHT;
  const cx = width * 0.5;
  const cy = height * 0.5;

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
  const isolatedHubs = filteredHubs.filter((h) => !bridgeHubSet.has(h.hub_id));
  const connectedHubs = orderConnectedHubsByAffinity(connectedHubsRaw, filteredBridges);

  const positionedHubs: PositionedAtlasHub[] = [];
  const hubById = new Map<string, PositionedAtlasHub>();

  // 2. 排布主环（Connected Hubs）与外环（Isolated Hubs）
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
    const baseRx = connCount <= 6 ? 196 : connCount <= 14 ? 218 : 244;
    const baseRy = connCount <= 6 ? 156 : connCount <= 14 ? 174 : 194;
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
  }

  // 3. 排布共引文献核心锚点（位于引用画板的向心加权质心）与单引文献卫星节点
  const positionedDocs: PositionedAtlasDoc[] = [];
  const docById = new Map<string, PositionedAtlasDoc>();

  const coCitedDocs = filteredDocs.filter((d) => d.is_co_cited);
  const singleDocs = filteredDocs.filter((d) => !d.is_co_cited);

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
      x = cx + (avgX - cx) * 0.46;
      y = cy + (avgY - cy) * 0.46;
    } else if (coCitedDocs.length > 1) {
      const angle = (2 * Math.PI * idx) / coCitedDocs.length;
      x = cx + Math.cos(angle) * 58;
      y = cy + Math.sin(angle) * 46;
    }
    // 防止多个完全同质心的共引文献退化到同一点
    if (coCitedDocs.length > 1) {
      const tinyAngle = (2 * Math.PI * idx) / coCitedDocs.length;
      x += Math.cos(tinyAngle) * 14;
      y += Math.sin(tinyAngle) * 14;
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

  // 4. 确定性碰撞消解（5 轮圆盘解析推开保证高密度 36+ 画板零重叠越界，随后对文献宽标题胶囊做专项防叠交错）
  interface DiscBody {
    x: number;
    y: number;
    r: number;
    apply: (nx: number, ny: number) => void;
  }
  const bodies: DiscBody[] = [
    ...positionedHubs.map((h) => ({
      x: h.x,
      y: h.y,
      r: h.radius + 16,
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
  for (let pass = 0; pass < 5; pass++) {
    for (let i = 0; i < bodies.length; i++) {
      const bi = bodies[i]!;
      for (let j = i + 1; j < bodies.length; j++) {
        const bj = bodies[j]!;
        let dx = bj.x - bi.x;
        let dy = bj.y - bi.y;
        let dist = Math.hypot(dx, dy);
        const minDist = bi.r + bj.r;
        if (dist < minDist) {
          if (dist < 0.01) {
            dx = 1;
            dy = 0.25;
            dist = Math.hypot(dx, dy);
          }
          const push = (minDist - dist) * 0.5;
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
    hubs: positionedHubs,
    docs: positionedDocs,
    bridges: positionedBridges,
    tethers,
    hubById,
    docById,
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
