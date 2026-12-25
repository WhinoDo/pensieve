import type { CardKind, ThinkingEdge, ThinkingGraphState, ThinkingNode } from '../thinking/types';

export type LiteConflictReason =
  | 'both_modified'
  | 'identity_ambiguous'
  | 'legacy_ownership_conflict';

export type LiteConflictResolution =
  | 'keep_desktop'
  | 'accept_lite'
  | 'merged'
  | 'bind_existing'
  | 'keep_separate';

export interface LiteSyncConflictItem {
  conflict_id: string;
  conflict_revision: string;
  store_key: string;
  source_board_id: string;
  target_board_id: string;
  reason: LiteConflictReason;
  status: 'open' | 'resolved';
  resolution: string | null;
  allowed_resolutions: string[];
  source_title: string;
  source_body: string;
  source_mood: string | null;
  source_energy: string | null;
  source_version: number;
  source_digest: string;
  source_graph_digest: string;
  source_ckpt_id: string | null;
  desktop_ckpt_id: string | null;
  desktop_digest: string;
  desktop_graph_digest: string;
  current_desktop_ckpt_id: string | null;
  current_desktop_digest: string;
  current_desktop_graph_digest: string;
  desktop_state_token: string;
  details: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  resolved_at: string | null;
}

export interface LiteConflictModifiedCard {
  node_id: string;
  changed_fields: string[];
  desktop_node: ThinkingNode;
  lite_node: ThinkingNode;
}

export interface LiteConflictPreviewData {
  conflict: LiteSyncConflictItem;
  desktop: {
    board_exists: boolean;
    title: string;
    body: string;
    mood: string | null;
    energy: string | null;
    ckpt_id: string | null;
    graph: ThinkingGraphState;
  };
  lite: {
    title: string;
    body: string;
    mood: string | null;
    energy: string | null;
    ckpt_id: string | null;
    graph: ThinkingGraphState;
    source_graph_changed: boolean;
    unresolved_lite_doc_ids: string[];
  };
  diff: {
    title_changed: boolean;
    body_changed: boolean;
    mood_changed: boolean;
    energy_changed: boolean;
    shared_unchanged_count: number;
    desktop_only_cards: ThinkingNode[];
    lite_only_cards: ThinkingNode[];
    modified_cards: LiteConflictModifiedCard[];
    desktop_only_paragraphs: string[];
    lite_only_paragraphs: string[];
  };
  suggested_merge: {
    title: string;
    body: string;
    mood: string | null;
    energy: string | null;
    graph: ThinkingGraphState;
  };
}

export interface ResolveLiteConflictPayload {
  resolution: LiteConflictResolution;
  expected_conflict_revision: string;
  expected_desktop_state_token?: string;
  title?: string;
  body?: string;
  mood?: string | null;
  energy?: string | null;
  graph?: ThinkingGraphState;
}

export interface ResolveLiteConflictResult {
  conflict: LiteSyncConflictItem;
  target_board_id: string;
  active_ckpt_id: string | null;
}

export type ModifiedCardChoice = 'desktop' | 'lite';

export interface ConflictMergeSelection {
  includedDesktopOnlyIds: ReadonlySet<string>;
  includedLiteOnlyIds: ReadonlySet<string>;
  modifiedChoices: Readonly<Record<string, ModifiedCardChoice>>;
}

export const CONFLICT_REASON_META: Record<
  LiteConflictReason,
  { badge: string; title: string; summary: string }
> = {
  both_modified: {
    badge: '⚡ 双端并发修改',
    title: '桌面端与离线插件同时修改了同一画板',
    summary: '桌面版本已安全保留，插件离线改动暂存于归档分支；可逐卡对比并执行无损并集合流。',
  },
  identity_ambiguous: {
    badge: '🪪 副库身份待确认',
    title: '旧版离线副库升级后存在归属歧义',
    summary: '为防止不同设备副库误合并覆盖，请确认将该副库绑定至现有桌面画板，或拆分为独立新画板。',
  },
  legacy_ownership_conflict: {
    badge: '🔗 历史归属冲突',
    title: '多个历史离线副库声明了相同画板标识',
    summary: '主库拒绝按画板 ID 盲目覆盖，请选择绑定至现有画板或安全拆分为独立新画板。',
  },
};

export const CARD_KIND_LABELS: Record<CardKind, string> = {
  issue: '核心问题',
  conclusion: '结论判断',
  formula: '数学公式',
  fact: '事实证据',
  action: '行动步骤',
  option: '候选方案',
  pro: '支持论据',
  con: '风险踩坑',
  ghost_question: '追问引导',
  source: '参考文献',
};

const FIELD_DIFF_LABELS: Record<string, string> = {
  label: '卡片标题',
  kind: '卡片类型',
  dev_status: '排障进展',
  note: '详情备注',
  tag: '语义标签',
  icon: '图标',
  parent_id: '父节点归属',
  stage: '确认阶段',
  ai_review: 'AI 审视',
  latex: 'LaTeX 公式',
  insert_skeleton: '追问骨架',
  ref_doc_ids: '挂载文献',
  origin: '来源属性',
  personal_eligible: '个人样本资格',
  evidence: '原文引用区间',
};

export function formatChangedFieldLabel(field: string): string {
  return FIELD_DIFF_LABELS[field] ?? field;
}

export function createDefaultConflictSelection(
  preview: LiteConflictPreviewData,
): ConflictMergeSelection {
  const includedDesktopOnlyIds = new Set(preview.diff.desktop_only_cards.map((n) => n.id));
  const includedLiteOnlyIds = new Set(preview.diff.lite_only_cards.map((n) => n.id));
  const modifiedChoices: Record<string, ModifiedCardChoice> = {};
  for (const item of preview.diff.modified_cards) {
    modifiedChoices[item.node_id] = 'desktop';
  }
  return {
    includedDesktopOnlyIds,
    includedLiteOnlyIds,
    modifiedChoices,
  };
}

function preserveDesktopNodeUi(target: ThinkingNode, desktopNode: ThinkingNode | undefined): ThinkingNode {
  if (!desktopNode) return { ...target };
  const next: ThinkingNode = { ...target };
  if (desktopNode.pinned !== undefined) next.pinned = desktopNode.pinned;
  if (desktopNode.x !== undefined) next.x = desktopNode.x;
  if (desktopNode.y !== undefined) next.y = desktopNode.y;
  if (desktopNode.collapsed !== undefined) next.collapsed = desktopNode.collapsed;
  return next;
}

function mergeNodeRefDocIds(a?: string[], b?: string[]): string[] | undefined {
  const combined: string[] = [];
  const seen = new Set<string>();
  for (const item of [...(a ?? []), ...(b ?? [])]) {
    const clean = item.trim();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      combined.push(clean);
    }
  }
  return combined.length > 0 ? combined : undefined;
}

function findCodePointSubsequence(bodyCodePoints: readonly string[], quoteCodePoints: readonly string[]): number {
  if (quoteCodePoints.length === 0 || quoteCodePoints.length > bodyCodePoints.length) {
    return -1;
  }
  const limit = bodyCodePoints.length - quoteCodePoints.length;
  const first = quoteCodePoints[0];
  outer: for (let i = 0; i <= limit; i += 1) {
    if (bodyCodePoints[i] !== first) continue;
    for (let j = 1; j < quoteCodePoints.length; j += 1) {
      if (bodyCodePoints[i + j] !== quoteCodePoints[j]) {
        continue outer;
      }
    }
    return i;
  }
  return -1;
}

/**
 * 依据用户逐卡勾选与桌面/插件版本切换，在前端确定性组装无损并集图谱：
 * 1. 保留桌面端排布坐标（x/y/pinned/collapsed）与两侧挂载文献并集（ref_doc_ids）；
 * 2. 自动清理被取消勾选父节点的悬空引用，并打破跨端并发重挂可能引入的父子环；
 * 3. 严格重建单树连线（每节点至多一条入向 tree 边）与有效跨分支引用边（reference_link）；
 * 4. 按 Unicode code point 核验或重锚定正文证据区间，确保后端与画布高亮 100% 对齐。
 */
export function assembleMergedConflictGraph(
  desktopGraph: ThinkingGraphState,
  liteGraph: ThinkingGraphState,
  selection: ConflictMergeSelection,
  mergedBody: string,
): ThinkingGraphState {
  const desktopById = new Map<string, ThinkingNode>();
  for (const n of desktopGraph.nodes) {
    desktopById.set(n.id, n);
  }
  const liteById = new Map<string, ThinkingNode>();
  for (const n of liteGraph.nodes) {
    liteById.set(n.id, n);
  }

  const incomingPriorityIds = new Set<string>();
  const mergedNodes: ThinkingNode[] = [];

  for (const dNode of desktopGraph.nodes) {
    const lNode = liteById.get(dNode.id);
    if (!lNode) {
      if (selection.includedDesktopOnlyIds.has(dNode.id)) {
        mergedNodes.push({ ...dNode });
      }
      continue;
    }
    const choice = selection.modifiedChoices[dNode.id] ?? 'desktop';
    if (choice === 'lite') {
      incomingPriorityIds.add(dNode.id);
    }
    const base = choice === 'lite' ? preserveDesktopNodeUi(lNode, dNode) : { ...dNode };
    const combinedRefs = mergeNodeRefDocIds(dNode.ref_doc_ids, lNode.ref_doc_ids);
    if (combinedRefs) {
      base.ref_doc_ids = combinedRefs;
    }
    mergedNodes.push(base);
  }

  for (const lNode of liteGraph.nodes) {
    if (!desktopById.has(lNode.id) && selection.includedLiteOnlyIds.has(lNode.id)) {
      incomingPriorityIds.add(lNode.id);
      mergedNodes.push({ ...lNode });
    }
  }

  const mergedById = new Map<string, ThinkingNode>();
  for (const node of mergedNodes) {
    mergedById.set(node.id, node);
  }

  // 1. 清理悬空 parent_id 与自环
  for (const node of mergedNodes) {
    if (!node.parent_id || node.parent_id === node.id || !mergedById.has(node.parent_id)) {
      node.parent_id = null;
    }
  }

  // 2. 消除跨端并发重挂产生的父子环（优先断开插件新增或切换为插件版的节点）
  for (const node of mergedNodes) {
    const chain: string[] = [];
    const visited = new Set<string>();
    let curId: string | null = node.id;
    while (curId && mergedById.has(curId)) {
      if (visited.has(curId)) {
        const cycleStart = chain.indexOf(curId);
        const cycleIds = chain.slice(cycleStart);
        let victimId: string | undefined = cycleIds[cycleIds.length - 1];
        for (let idx = cycleIds.length - 1; idx >= 0; idx -= 1) {
          const cand = cycleIds[idx];
          if (cand !== undefined && incomingPriorityIds.has(cand)) {
            victimId = cand;
            break;
          }
        }
        const victim = victimId !== undefined ? mergedById.get(victimId) : undefined;
        if (victim) {
          victim.parent_id = null;
        }
        break;
      }
      visited.add(curId);
      chain.push(curId);
      curId = mergedById.get(curId)?.parent_id ?? null;
    }
  }

  // 3. 重建唯一树边并去重合并 reference_link 边
  const existingTreeEdges = new Map<string, ThinkingEdge>();
  for (const edge of [...desktopGraph.edges, ...liteGraph.edges]) {
    if ((edge.edge_kind ?? 'tree') !== 'reference_link') {
      const key = `${edge.from}::${edge.to}`;
      if (!existingTreeEdges.has(key)) {
        existingTreeEdges.set(key, edge);
      }
    }
  }

  const mergedEdges: ThinkingEdge[] = [];
  const usedEdgeIds = new Set<string>();

  for (const node of mergedNodes) {
    if (node.parent_id && mergedById.has(node.parent_id)) {
      const key = `${node.parent_id}::${node.id}`;
      const tpl = existingTreeEdges.get(key);
      const rawId = (tpl?.id || `e_${node.parent_id}_${node.id}`).slice(0, 80);
      const eid = usedEdgeIds.has(rawId)
        ? `e_${node.parent_id}_${node.id}_${usedEdgeIds.size}`.slice(0, 80)
        : rawId;
      usedEdgeIds.add(eid);
      mergedEdges.push({
        id: eid,
        from: node.parent_id,
        to: node.id,
        relation: tpl?.relation ?? '',
        edge_kind: 'tree',
      });
    }
  }

  const seenRefTriples = new Set<string>();
  for (const edge of [...desktopGraph.edges, ...liteGraph.edges]) {
    if (edge.edge_kind !== 'reference_link') continue;
    if (!edge.from || !edge.to || edge.from === edge.to) continue;
    if (!mergedById.has(edge.from) || !mergedById.has(edge.to)) continue;
    const triple = `${edge.from}::${edge.to}::${edge.relation ?? ''}`;
    if (seenRefTriples.has(triple)) continue;
    seenRefTriples.add(triple);
    const rawId = (edge.id || `eref_${edge.from}_${edge.to}`).slice(0, 80);
    const eid = usedEdgeIds.has(rawId)
      ? `eref_${edge.from}_${edge.to}_${usedEdgeIds.size}`.slice(0, 80)
      : rawId;
    usedEdgeIds.add(eid);
    mergedEdges.push({
      id: eid,
      from: edge.from,
      to: edge.to,
      relation: edge.relation ?? '',
      edge_kind: 'reference_link',
    });
  }

  // 4. Unicode code point 半开区间核验与重锚定
  const bodyCps = Array.from(mergedBody);
  for (const node of mergedNodes) {
    const ev = node.evidence;
    if (!ev) continue;
    if (ev.source_type && ev.source_type !== 'diary_body') {
      continue;
    }
    const quoteCps = Array.from(ev.quote ?? '');
    if (quoteCps.length === 0) {
      delete node.evidence;
      continue;
    }
    if (
      Number.isInteger(ev.start) &&
      Number.isInteger(ev.end) &&
      ev.start >= 0 &&
      ev.end <= bodyCps.length &&
      ev.end - ev.start === quoteCps.length &&
      bodyCps.slice(ev.start, ev.end).join('') === ev.quote
    ) {
      continue;
    }
    const foundIdx = findCodePointSubsequence(bodyCps, quoteCps);
    if (foundIdx >= 0) {
      node.evidence = {
        ...ev,
        start: foundIdx,
        end: foundIdx + quoteCps.length,
      };
    } else {
      delete node.evidence;
    }
  }

  return { nodes: mergedNodes, edges: mergedEdges };
}
