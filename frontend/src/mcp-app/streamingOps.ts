import {
  cleanCardTag,
  EMPTY_GRAPH,
  normalizeLatexInput,
  stripEmojiText,
  type CardKind,
  type DevStatus,
  type EdgeKind,
  type ThinkingEdge,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../features/thinking/types.ts';
import { isRecord, type BoardSummaryItem } from './snapshot.ts';

const VALID_CARD_KINDS = new Set<CardKind>([
  'issue',
  'conclusion',
  'formula',
  'fact',
  'action',
  'option',
  'pro',
  'con',
  'ghost_question',
  'source',
]);

const VALID_DEV_STATUSES = new Set<DevStatus>([
  'open',
  'investigating',
  'located',
  'verified',
  'pitfall',
]);

function isValidCardKind(raw: unknown): raw is CardKind {
  return typeof raw === 'string' && VALID_CARD_KINDS.has(raw as CardKind);
}

function isValidDevStatus(raw: unknown): raw is DevStatus {
  return typeof raw === 'string' && VALID_DEV_STATUSES.has(raw as DevStatus);
}

export interface StreamingGraphProjection {
  graph: ThinkingGraphState;
  title: string;
  targetBoardId: string | null;
  streamedOpCount: number;
  activeStreamingNodeId: string | null;
}

interface DeferredEdgeDraft {
  id: string;
  from: string;
  to: string;
  relation: string;
  edgeKind: EdgeKind;
}

/**
 * 将宿主 `ui/notifications/tool-input-partial` 或 `tool-input` 推送的半成品 JSON 参数
 * 纯函数投影为可实时上屏的思考图谱预览（严禁落库，待 `tool-result` 权威快照覆盖）。
 */
export function projectPartialStreamingGraph(params: {
  baseGraph: ThinkingGraphState;
  baseBoardId: string | null;
  baseTitle: string;
  rawArgs: unknown;
}): StreamingGraphProjection | null {
  const { baseGraph, baseBoardId, baseTitle, rawArgs } = params;
  if (!isRecord(rawArgs)) return null;

  const rawOps = Array.isArray(rawArgs.ops) ? rawArgs.ops : null;
  const cleanedRawTitle =
    typeof rawArgs.title === 'string' ? stripEmojiText(rawArgs.title) : '';
  const rawTitle = cleanedRawTitle ? cleanedRawTitle : null;
  const replaceGraph = rawArgs.replace_graph === true;

  if (!rawOps && !rawTitle && !replaceGraph) {
    return null;
  }

  const incomingBoardId =
    typeof rawArgs.board_id === 'string' && rawArgs.board_id.trim()
      ? rawArgs.board_id.trim()
      : null;

  const extendCurrentBoard =
    !replaceGraph && incomingBoardId !== null && incomingBoardId === baseBoardId;
  const seedGraph = extendCurrentBoard ? baseGraph : EMPTY_GRAPH;

  const resolvedTitle =
    rawTitle ?? (extendCurrentBoard ? baseTitle : '思考画板（实时生成中…）');

  const nodeMap = new Map<string, ThinkingNode>();
  for (const node of seedGraph.nodes) {
    nodeMap.set(node.id, { ...node });
  }

  const customEdges = new Map<string, ThinkingEdge>();
  for (const edge of seedGraph.edges) {
    if (edge.edge_kind === 'reference_link') {
      customEdges.set(edge.id, { ...edge });
    }
  }

  const deferredEdges: DeferredEdgeDraft[] = [];
  let streamedOpCount = 0;
  let activeStreamingNodeId: string | null = null;

  for (const item of rawOps ?? []) {
    if (!isRecord(item)) continue;
    const rawOp = typeof item.op === 'string' ? item.op.trim() : '';

    if (rawOp === 'remove_node') {
      const removeId = typeof item.id === 'string' ? item.id.trim() : '';
      const target = removeId ? nodeMap.get(removeId) : undefined;
      if (!target) continue;
      const promotedParent = target.parent_id ?? null;
      nodeMap.delete(removeId);
      for (const [nid, existing] of nodeMap.entries()) {
        if (existing.parent_id === removeId) {
          nodeMap.set(nid, { ...existing, parent_id: promotedParent });
        }
      }
      for (const [eid, edge] of customEdges.entries()) {
        if (edge.from === removeId || edge.to === removeId) {
          customEdges.delete(eid);
        }
      }
      streamedOpCount += 1;
      continue;
    }

    const looksLikeEdge =
      rawOp === 'upsert_edge' ||
      (!rawOp && typeof item.from === 'string' && typeof item.to === 'string');
    if (looksLikeEdge) {
      const fromId = typeof item.from === 'string' ? item.from.trim() : '';
      const toId = typeof item.to === 'string' ? item.to.trim() : '';
      if (!fromId || !toId || fromId === toId) continue;
      const edgeId =
        typeof item.id === 'string' && item.id.trim()
          ? item.id.trim()
          : `e_${fromId}_${toId}`;
      const relation =
        typeof item.relation === 'string' && item.relation.trim()
          ? item.relation.trim().slice(0, 40)
          : '关联';
      const edgeKind: EdgeKind =
        item.edge_kind === 'reference_link' ? 'reference_link' : 'tree';
      deferredEdges.push({ id: edgeId, from: fromId, to: toId, relation, edgeKind });
      streamedOpCount += 1;
      continue;
    }

    const isPartialNodeOp =
      !rawOp ||
      rawOp === 'upsert_node' ||
      ('upsert_node'.startsWith(rawOp) &&
        !'upsert_edge'.startsWith(rawOp) &&
        item.from === undefined);
    if (!isPartialNodeOp) continue;

    const id = typeof item.id === 'string' ? item.id.trim() : '';
    if (!id) continue;

    const prev = nodeMap.get(id);
    const rawLabel = typeof item.label === 'string' ? stripEmojiText(item.label) : '';
    const rawLatex =
      typeof item.latex === 'string' ? normalizeLatexInput(item.latex) : '';

    // 尚未流式吐出哪怕 1 个字符的标题或公式的新卡片暂不上屏，避免空白闪烁卡
    if (!prev && !rawLabel && !rawLatex) continue;

    const kind: CardKind = isValidCardKind(item.kind)
      ? item.kind
      : (prev?.kind ?? (rawLatex ? 'formula' : 'fact'));
    const label = rawLabel || prev?.label || (rawLatex ? '公式推导' : '');
    if (!label) continue;

    let parentId: string | null = prev?.parent_id ?? null;
    if (item.parent_id === null) {
      parentId = null;
    } else if (typeof item.parent_id === 'string' && item.parent_id.trim()) {
      const candidateParent = item.parent_id.trim();
      parentId = candidateParent === id ? null : candidateParent;
    }

    const cleanTag =
      typeof item.tag === 'string' ? cleanCardTag(item.tag) : (prev?.tag ?? '');
    const devStatus = isValidDevStatus(item.dev_status)
      ? item.dev_status
      : prev?.dev_status;
    const stage =
      item.stage === 'candidate' || item.stage === 'committed'
        ? item.stage
        : (prev?.stage ?? 'committed');
    const note =
      typeof item.note === 'string' && stripEmojiText(item.note)
        ? stripEmojiText(item.note)
        : prev?.note;
    const aiReview =
      typeof item.ai_review === 'string' && stripEmojiText(item.ai_review)
        ? stripEmojiText(item.ai_review)
        : prev?.ai_review;
    const latex = rawLatex || prev?.latex;
    const refDocIds = Array.isArray(item.ref_doc_ids)
      ? item.ref_doc_ids
          .filter((d): d is string => typeof d === 'string' && Boolean(d.trim()))
          .map((d) => d.trim())
      : prev?.ref_doc_ids;

    const nextNode: ThinkingNode = {
      ...(prev ?? {}),
      id,
      kind,
      label,
      parent_id: parentId,
      origin: prev?.origin ?? 'node_input',
      stage,
      ...(cleanTag ? { tag: cleanTag } : {}),
      ...(devStatus ? { dev_status: devStatus } : {}),
      ...(note ? { note } : {}),
      ...(aiReview ? { ai_review: aiReview } : {}),
      ...(latex ? { latex } : {}),
      ...(refDocIds && refDocIds.length > 0 ? { ref_doc_ids: refDocIds } : {}),
    };

    nodeMap.set(id, nextNode);
    streamedOpCount += 1;
    activeStreamingNodeId = id;
  }

  const finalNodes = Array.from(nodeMap.values());
  const finalEdges: ThinkingEdge[] = [];
  const treePairs = new Set<string>();

  for (const node of finalNodes) {
    if (node.parent_id && nodeMap.has(node.parent_id)) {
      const pairKey = `${node.parent_id}->${node.id}`;
      treePairs.add(pairKey);
      const seedTreeEdge = seedGraph.edges.find(
        (e) =>
          e.edge_kind !== 'reference_link' &&
          e.from === node.parent_id &&
          e.to === node.id,
      );
      finalEdges.push(
        seedTreeEdge
          ? { ...seedTreeEdge }
          : {
              id: `e_${node.parent_id}_${node.id}`,
              from: node.parent_id,
              to: node.id,
              relation: '展开',
              edge_kind: 'tree',
            },
      );
    }
  }

  for (const edge of customEdges.values()) {
    if (nodeMap.has(edge.from) && nodeMap.has(edge.to)) {
      finalEdges.push(edge);
    }
  }

  for (const draft of deferredEdges) {
    if (!nodeMap.has(draft.from) || !nodeMap.has(draft.to)) continue;
    const pairKey = `${draft.from}->${draft.to}`;
    if (draft.edgeKind === 'tree' && treePairs.has(pairKey)) {
      const idx = finalEdges.findIndex(
        (e) => e.edge_kind !== 'reference_link' && e.from === draft.from && e.to === draft.to,
      );
      if (idx >= 0) {
        finalEdges[idx] = {
          id: draft.id,
          from: draft.from,
          to: draft.to,
          relation: draft.relation,
          edge_kind: 'tree',
        };
      }
      continue;
    }
    const existingIdx = finalEdges.findIndex((e) => e.id === draft.id);
    const nextEdge: ThinkingEdge = {
      id: draft.id,
      from: draft.from,
      to: draft.to,
      relation: draft.relation,
      edge_kind: draft.edgeKind,
    };
    if (existingIdx >= 0) {
      finalEdges[existingIdx] = nextEdge;
    } else {
      finalEdges.push(nextEdge);
      if (draft.edgeKind === 'tree') treePairs.add(pairKey);
    }
  }

  return {
    graph: { nodes: finalNodes, edges: finalEdges },
    title: resolvedTitle,
    targetBoardId: incomingBoardId,
    streamedOpCount,
    activeStreamingNodeId,
  };
}

export function computeBoardSummarySignature(item: BoardSummaryItem): string {
  if (typeof item.revision_token === 'string' && item.revision_token.trim()) {
    return item.revision_token.trim();
  }
  return `${item.updated_at ?? ''}:${item.node_count}:${item.title}`;
}

export type ExternalBoardSyncDecision =
  | { action: 'none' }
  | { action: 'reload_active_board'; boardId: string }
  | { action: 'switch_to_board'; boardId: string };

/**
 * 对比 `pensieve_app_list_boards` 返回的轻量指纹水位，检测外部工具（如 `pensieve_push_cards`、
 * `pensieve_triage_diagnostic` 或桌面端）是否写入了新卡片，实现零二次 `open_board` 自动同步。
 */
export function detectExternalBoardUpdate(params: {
  activeBoardId: string | null;
  pinnedSessionBoardId?: string | null;
  knownSignatures: ReadonlyMap<string, string>;
  knownTopBoardId: string | null;
  isBaselineInitialized: boolean;
  boards: readonly BoardSummaryItem[];
}): ExternalBoardSyncDecision {
  const {
    activeBoardId,
    pinnedSessionBoardId = null,
    knownSignatures,
    knownTopBoardId,
    isBaselineInitialized,
    boards,
  } = params;

  if (!isBaselineInitialized || boards.length === 0) {
    return { action: 'none' };
  }

  const isPinnedToCurrentSession = Boolean(
    pinnedSessionBoardId && activeBoardId && pinnedSessionBoardId === activeBoardId,
  );

  // 1. 仅在未钉选当前会话画板时，允许外部新建或跃升的榜首画板自动切换（避免多对话并行串板）
  const top = boards[0]!;
  const topSig = computeBoardSummarySignature(top);
  const prevTopSig = knownSignatures.get(top.board_id);

  if (!isPinnedToCurrentSession && top.board_id !== activeBoardId) {
    const isBrandNewTop = !knownSignatures.has(top.board_id) && top.board_id !== knownTopBoardId;
    const isPromotedUpdatedTop =
      top.board_id !== knownTopBoardId && prevTopSig !== undefined && prevTopSig !== topSig;
    if (isBrandNewTop || isPromotedUpdatedTop) {
      return { action: 'switch_to_board', boardId: top.board_id };
    }
  }

  // 2. 当前活跃画板自身内容发生了外部变更
  if (activeBoardId) {
    const activeItem = boards.find((b) => b.board_id === activeBoardId);
    if (activeItem) {
      const nextSig = computeBoardSummarySignature(activeItem);
      const prevSig = knownSignatures.get(activeBoardId);
      if (prevSig !== undefined && prevSig !== nextSig) {
        return { action: 'reload_active_board', boardId: activeBoardId };
      }
    }
  }

  return { action: 'none' };
}
