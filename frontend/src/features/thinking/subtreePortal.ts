import type {
  NodeReferenceItem,
  ThinkingGraphState,
  ThinkingNode,
} from './types.ts';

export interface SubtreeInspectionStats {
  rootNodeId: string;
  nodeCount: number;
  descendantCount: number;
  edgeCount: number;
  formulaCount: number;
  refDocCount: number;
  openIssueCount: number;
  subtreeIds: string[];
  previewLabels: string[];
}

export interface BoardPortalLink {
  direction: 'to_child' | 'to_parent';
  targetBoardId: string | null;
  targetDiaryDate: string | null;
  focusNodeId: string | null;
  route: string;
  label: string;
}

const CHILD_BOARD_PORTAL_RE = /\[↗\s*子画板\s+board:(board-[A-Za-z0-9_-]{4,64})\]/g;
const PARENT_PORTAL_RE =
  /\[portal:source=([A-Za-z0-9_:-]{4,80})(?:&focus=([A-Za-z0-9_:-]{1,64}))?\]/g;

/**
 * 统计以 rootNodeId 为根的可达树分支规模（节点数、子孙数、内部推演边、公式数、文献数、未闭环议题数）。
 * 父子归属优先级与 layout.ts buildForestTrees 及后端 split_subtree_to_board 严格同构。
 */
export function inspectSubtreeStats(
  graph: ThinkingGraphState,
  rootNodeId: string,
  nodeReferences: readonly NodeReferenceItem[] = [],
): SubtreeInspectionStats {
  const byId = new Map<string, ThinkingNode>();
  for (const nd of graph.nodes) {
    if (nd.id) byId.set(nd.id, nd);
  }
  if (!byId.has(rootNodeId)) {
    return {
      rootNodeId,
      nodeCount: 0,
      descendantCount: 0,
      edgeCount: 0,
      formulaCount: 0,
      refDocCount: 0,
      openIssueCount: 0,
      subtreeIds: [],
      previewLabels: [],
    };
  }

  const parentById = new Map<string, string | null>();
  for (const nd of graph.nodes) {
    const pid = nd.parent_id && nd.parent_id !== nd.id && byId.has(nd.parent_id) ? nd.parent_id : null;
    parentById.set(nd.id, pid);
  }
  for (const edge of graph.edges) {
    if (edge.edge_kind === 'reference_link') continue;
    const target = byId.get(edge.to);
    if (
      edge.from !== edge.to &&
      byId.has(edge.from) &&
      target &&
      target.kind !== 'issue' &&
      target.kind !== 'source' &&
      parentById.get(edge.to) === null
    ) {
      parentById.set(edge.to, edge.from);
    }
  }

  const childrenMap = new Map<string, string[]>();
  for (const [nid, pid] of parentById.entries()) {
    if (pid !== null) {
      const bucket = childrenMap.get(pid);
      if (bucket) bucket.push(nid);
      else childrenMap.set(pid, [nid]);
    }
  }

  const subtreeIds: string[] = [];
  const subtreeSet = new Set<string>();
  const queue: string[] = [rootNodeId];
  while (queue.length > 0) {
    const curr = queue.shift()!;
    if (subtreeSet.has(curr)) continue;
    subtreeSet.add(curr);
    subtreeIds.push(curr);
    const kids = childrenMap.get(curr);
    if (kids && kids.length > 0) {
      queue.unshift(...kids);
    }
  }

  let formulaCount = 0;
  let openIssueCount = 0;
  const docIds = new Set<string>();
  const previewLabels: string[] = [];

  for (const nid of subtreeIds) {
    const nd = byId.get(nid);
    if (!nd) continue;
    if (previewLabels.length < 4 && nd.label.trim()) {
      previewLabels.push(nd.label.trim());
    }
    if (nd.kind === 'formula' || Boolean(nd.latex && nd.latex.trim())) {
      formulaCount += 1;
    }
    if (nd.kind === 'issue' && nd.stage !== 'candidate') {
      const kids = childrenMap.get(nid) ?? [];
      const hasResolution = kids.some((kidId) => {
        const kNode = byId.get(kidId);
        return kNode && kNode.stage !== 'candidate' && (kNode.kind === 'conclusion' || kNode.kind === 'action');
      });
      if (!hasResolution) openIssueCount += 1;
    }
    for (const rdoc of nd.ref_doc_ids ?? []) {
      if (rdoc && rdoc.trim()) docIds.add(rdoc.trim());
    }
    if (nd.evidence?.source_type === 'inbox_doc' && nd.evidence.source_id) {
      docIds.add(nd.evidence.source_id);
    }
  }

  for (const ref of nodeReferences) {
    if (subtreeSet.has(ref.node_id) && ref.doc_id) {
      docIds.add(ref.doc_id);
    }
  }

  let edgeCount = 0;
  for (const edge of graph.edges) {
    if (subtreeSet.has(edge.from) && subtreeSet.has(edge.to)) {
      edgeCount += 1;
    }
  }

  return {
    rootNodeId,
    nodeCount: subtreeIds.length,
    descendantCount: Math.max(0, subtreeIds.length - 1),
    edgeCount,
    formulaCount,
    refDocCount: docIds.size,
    openIssueCount,
    subtreeIds,
    previewLabels,
  };
}

/**
 * 从卡片备注中解析双向跨画板传送门链接（父画板 -> 专题子画板 / 专题子画板 -> 父画板或源日记）。
 */
export function extractBoardPortalLinks(note: string | null | undefined): BoardPortalLink[] {
  if (!note || (!note.includes('子画板 board:') && !note.includes('[portal:source='))) {
    return [];
  }
  const out: BoardPortalLink[] = [];
  const seenRoutes = new Set<string>();

  CHILD_BOARD_PORTAL_RE.lastIndex = 0;
  let mChild = CHILD_BOARD_PORTAL_RE.exec(note);
  while (mChild !== null) {
    const bid = mChild[1] ?? '';
    if (bid) {
      const route = `/write?board=${encodeURIComponent(bid)}`;
      if (!seenRoutes.has(route)) {
        seenRoutes.add(route);
        out.push({
          direction: 'to_child',
          targetBoardId: bid,
          targetDiaryDate: null,
          focusNodeId: null,
          route,
          label: '进入专题子画板 ↗',
        });
      }
    }
    mChild = CHILD_BOARD_PORTAL_RE.exec(note);
  }

  PARENT_PORTAL_RE.lastIndex = 0;
  let mParent = PARENT_PORTAL_RE.exec(note);
  while (mParent !== null) {
    const rawSource = mParent[1] ?? '';
    const focusId = mParent[2] ?? null;
    let route = '';
    let targetBoardId: string | null = null;
    let targetDiaryDate: string | null = null;
    if (rawSource.startsWith('board-')) {
      targetBoardId = rawSource;
      route = `/write?board=${encodeURIComponent(rawSource)}${
        focusId ? `&focus_node=${encodeURIComponent(focusId)}` : ''
      }`;
    } else if (/^diary-\d{4}-\d{2}-\d{2}$/.test(rawSource)) {
      targetDiaryDate = rawSource.slice(6);
      route = `/write?date=${encodeURIComponent(targetDiaryDate)}${
        focusId ? `&focus_node=${encodeURIComponent(focusId)}` : ''
      }`;
    }
    if (route && !seenRoutes.has(route)) {
      seenRoutes.add(route);
      out.push({
        direction: 'to_parent',
        targetBoardId,
        targetDiaryDate,
        focusNodeId: focusId,
        route,
        label: targetDiaryDate ? `↖ 返回 ${targetDiaryDate} 日记图谱` : '↖ 返回父画板',
      });
    }
    mParent = PARENT_PORTAL_RE.exec(note);
  }

  return out;
}

/**
 * 去除备注中的机器可读传送门标记（避免卡片正文与可视化传送门胶囊重复显示原始协议串）。
 */
export function stripPortalMarkersFromNote(note: string | null | undefined): string {
  if (!note) return '';
  return note
    .replace(CHILD_BOARD_PORTAL_RE, '')
    .replace(PARENT_PORTAL_RE, '')
    .replace(/^[ \t]+|[ \t]+$/gm, '')
    .trim();
}
