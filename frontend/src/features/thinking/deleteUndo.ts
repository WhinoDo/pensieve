import type { ThinkingEdge, ThinkingGraphState, ThinkingNode } from './types.ts';

/**
 * 一次删卡对图谱造成的差异，用于「撤销删除」。
 * 只记录差异而不是整图快照：撤销时把差异反向套到「当前」图谱上，
 * 删除后才流式长出的新卡片与连线不会被撤销操作误伤。
 */
export interface GraphDeletionPatch {
  /** 被删除的节点及其在删除前 nodes 数组中的位置（撤销时尽量放回原位，保持布局稳定）。 */
  removedNodes: Array<{ node: ThinkingNode; index: number }>;
  /** 随节点一起消失的连线。 */
  removedEdges: ThinkingEdge[];
  /** 非级联删除时为「子卡上移」补建的连线 id。 */
  addedEdgeIds: string[];
  /** 非级联删除时被改挂到祖先的子卡：before 为原父节点，after 为删除后的父节点。 */
  reparented: Array<{ id: string; before: string | null; after: string | null }>;
}

export function diffGraphDeletion(prev: ThinkingGraphState, next: ThinkingGraphState): GraphDeletionPatch {
  const nextById = new Map(next.nodes.map((n) => [n.id, n]));
  const removedNodes: GraphDeletionPatch['removedNodes'] = [];
  const reparented: GraphDeletionPatch['reparented'] = [];
  prev.nodes.forEach((node, index) => {
    const after = nextById.get(node.id);
    if (!after) {
      removedNodes.push({ node, index });
      return;
    }
    const beforeParent = node.parent_id ?? null;
    const afterParent = after.parent_id ?? null;
    if (beforeParent !== afterParent) {
      reparented.push({ id: node.id, before: beforeParent, after: afterParent });
    }
  });
  const nextEdgeIds = new Set(next.edges.map((e) => e.id));
  const prevEdgeIds = new Set(prev.edges.map((e) => e.id));
  return {
    removedNodes,
    removedEdges: prev.edges.filter((e) => !nextEdgeIds.has(e.id)),
    addedEdgeIds: next.edges.filter((e) => !prevEdgeIds.has(e.id)).map((e) => e.id),
    reparented,
  };
}

/** 把删除差异反向套到当前图谱：恢复节点与连线、撤回子卡改挂；已被其他操作改动过的父子关系保持不动。 */
export function applyGraphDeletionUndo(current: ThinkingGraphState, patch: GraphDeletionPatch): ThinkingGraphState {
  const reparentById = new Map(patch.reparented.map((r) => [r.id, r]));
  const nodes: ThinkingNode[] = current.nodes.map((node) => {
    const entry = reparentById.get(node.id);
    if (entry && (node.parent_id ?? null) === entry.after) {
      return { ...node, parent_id: entry.before };
    }
    return node;
  });
  const presentIds = new Set(nodes.map((n) => n.id));
  const toRestore = patch.removedNodes
    .filter((item) => !presentIds.has(item.node.id))
    .sort((a, b) => a.index - b.index);
  for (const item of toRestore) {
    nodes.splice(Math.min(item.index, nodes.length), 0, item.node);
    presentIds.add(item.node.id);
  }

  const addedEdgeIds = new Set(patch.addedEdgeIds);
  const edges = current.edges.filter((e) => !addedEdgeIds.has(e.id));
  const edgeIds = new Set(edges.map((e) => e.id));
  for (const edge of patch.removedEdges) {
    if (edgeIds.has(edge.id)) continue;
    if (!presentIds.has(edge.from) || !presentIds.has(edge.to)) continue;
    edges.push(edge);
    edgeIds.add(edge.id);
  }
  return { nodes, edges };
}
