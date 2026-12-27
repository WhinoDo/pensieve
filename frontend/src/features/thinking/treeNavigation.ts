import { CARD_HEIGHT, CARD_WIDTH } from './layout.ts';
import {
  computeDeleteNodeImpact,
  type LayoutMode,
  type NodeSize,
  type Point2D,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

export type ArrowDirectionKey = 'ArrowUp' | 'ArrowDown' | 'ArrowLeft' | 'ArrowRight';

function getNodeCenter(
  nodeId: string,
  positions: Record<string, Point2D>,
  measuredSizes?: Record<string, NodeSize>,
): Point2D {
  const pos = positions[nodeId] ?? { x: 0, y: 0 };
  const size = measuredSizes?.[nodeId];
  const w = size && size.width > 0 ? size.width : CARD_WIDTH;
  const h = size && size.height > 0 ? size.height : CARD_HEIGHT;
  return { x: pos.x + w / 2, y: pos.y + h / 2 };
}

/**
 * 空间流向感知键盘拓扑导航解析器：
 * - horizontal（自左向右思维导图）：← 回父节点，→ 进最邻近子节点，↑/↓ 在同级兄弟或相邻主题树间移动；
 * - vertical（自上而下推演流）：↑ 回父节点，↓ 进最邻近子节点，←/→ 在同级兄弟或相邻主题树间移动；
 * - radial（放射星图）及跨树边界回退：按方向锥体投影寻找欧氏距离最近的可见卡片。
 */
export function resolveSpatialNeighbor(
  visibleGraph: ThinkingGraphState,
  positions: Record<string, Point2D>,
  currentId: string,
  key: ArrowDirectionKey,
  layoutMode: LayoutMode,
  measuredSizes?: Record<string, NodeSize>,
): string | null {
  const nodes = visibleGraph.nodes;
  if (nodes.length <= 1) return null;
  const byId = new Map<string, ThinkingNode>(nodes.map((n) => [n.id, n]));
  const current = byId.get(currentId);
  if (!current) return nodes[0]?.id ?? null;

  const curCenter = getNodeCenter(currentId, positions, measuredSizes);
  const children = nodes.filter((n) => n.parent_id === currentId);
  const siblings = nodes.filter((n) => n.parent_id === current.parent_id);

  const pickNearestAlongAxis = (candidates: ThinkingNode[], axis: 'x' | 'y'): string | null => {
    if (candidates.length === 0) return null;
    let bestId: string | null = null;
    let bestDist = Number.POSITIVE_INFINITY;
    const refVal = axis === 'x' ? curCenter.x : curCenter.y;
    for (const item of candidates) {
      const c = getNodeCenter(item.id, positions, measuredSizes);
      const dist = Math.abs((axis === 'x' ? c.x : c.y) - refVal);
      if (dist < bestDist) {
        bestDist = dist;
        bestId = item.id;
      }
    }
    return bestId;
  };

  const stepSiblingAlongAxis = (axis: 'x' | 'y', delta: -1 | 1): string | null => {
    if (siblings.length <= 1) return null;
    const sorted = [...siblings].sort((a, b) => {
      const ca = getNodeCenter(a.id, positions, measuredSizes);
      const cb = getNodeCenter(b.id, positions, measuredSizes);
      const diff = axis === 'x' ? ca.x - cb.x : ca.y - cb.y;
      return Math.abs(diff) > 0.5 ? diff : a.id.localeCompare(b.id);
    });
    const idx = sorted.findIndex((n) => n.id === currentId);
    const next = sorted[idx + delta];
    return next?.id ?? null;
  };

  if (layoutMode === 'horizontal') {
    if (key === 'ArrowLeft') {
      if (current.parent_id && byId.has(current.parent_id)) {
        return current.parent_id;
      }
      // 横向思维导图中各主题树自上而下纵向堆叠，根节点左侧无父卡，保持原地防止误跳入相邻树子节点
      return null;
    }
    if (key === 'ArrowRight' && children.length > 0) {
      return pickNearestAlongAxis(children, 'y');
    }
    if (key === 'ArrowUp' || key === 'ArrowDown') {
      const sib = stepSiblingAlongAxis('y', key === 'ArrowUp' ? -1 : 1);
      if (sib) return sib;
    }
  } else if (layoutMode === 'vertical') {
    if (key === 'ArrowUp') {
      if (current.parent_id && byId.has(current.parent_id)) {
        return current.parent_id;
      }
      return null;
    }
    if (key === 'ArrowDown' && children.length > 0) {
      return pickNearestAlongAxis(children, 'x');
    }
    if (key === 'ArrowLeft' || key === 'ArrowRight') {
      const sib = stepSiblingAlongAxis('x', key === 'ArrowLeft' ? -1 : 1);
      if (sib) return sib;
    }
  }

  // 放射模式或树边界（如跨堂兄弟/跨主题树跳转）：按方向向量锥体匹配最近卡片
  const dirVec: Point2D =
    key === 'ArrowUp'
      ? { x: 0, y: -1 }
      : key === 'ArrowDown'
        ? { x: 0, y: 1 }
        : key === 'ArrowLeft'
          ? { x: -1, y: 0 }
          : { x: 1, y: 0 };

  let bestScore = Number.POSITIVE_INFINITY;
  let bestId: string | null = null;
  for (const candidate of nodes) {
    if (candidate.id === currentId) continue;
    const c = getNodeCenter(candidate.id, positions, measuredSizes);
    const dx = c.x - curCenter.x;
    const dy = c.y - curCenter.y;
    const dist = Math.hypot(dx, dy);
    if (dist < 1) continue;
    const cos = (dx * dirVec.x + dy * dirVec.y) / dist;
    if (cos < 0.34) continue;
    // 方向越正对权重越优
    const score = dist / (cos * cos);
    if (score < bestScore) {
      bestScore = score;
      bestId = candidate.id;
    }
  }

  return bestId;
}

/**
 * 键盘删卡后的连续焦点承接解析器：
 * 优先移交相邻同级兄弟节点 → 无同级兄弟则回退父节点 → 若无父节点则承接上移实线子节点或剩余根节点。
 */
export function resolveSelectionAfterDelete(
  graph: ThinkingGraphState,
  positions: Record<string, Point2D>,
  targetNodeId: string,
  layoutMode: LayoutMode,
  cascade = false,
  measuredSizes?: Record<string, NodeSize>,
): string | null {
  const target = graph.nodes.find((n) => n.id === targetNodeId);
  if (!target) return null;
  const impact = computeDeleteNodeImpact(graph, targetNodeId, cascade);
  const axis: 'x' | 'y' = layoutMode === 'horizontal' ? 'y' : 'x';

  const siblingPool = graph.nodes.filter(
    (n) =>
      n.parent_id === target.parent_id &&
      n.kind !== 'ghost_question' &&
      (n.id === targetNodeId || !impact.removedIds.has(n.id)),
  );
  if (siblingPool.length > 1) {
    const sorted = [...siblingPool].sort((a, b) => {
      const ca = getNodeCenter(a.id, positions, measuredSizes);
      const cb = getNodeCenter(b.id, positions, measuredSizes);
      const diff = axis === 'x' ? ca.x - cb.x : ca.y - cb.y;
      return Math.abs(diff) > 0.5 ? diff : a.id.localeCompare(b.id);
    });
    const idx = sorted.findIndex((n) => n.id === targetNodeId);
    const next = sorted[idx + 1] ?? sorted[idx - 1];
    if (next && !impact.removedIds.has(next.id)) {
      return next.id;
    }
  }

  if (target.parent_id && !impact.removedIds.has(target.parent_id)) {
    const parent = graph.nodes.find((n) => n.id === target.parent_id);
    if (parent && parent.kind !== 'ghost_question') {
      return parent.id;
    }
  }

  for (const pid of impact.promotedIds) {
    const promoted = graph.nodes.find((n) => n.id === pid);
    if (promoted && promoted.kind !== 'ghost_question') {
      return promoted.id;
    }
  }

  const remainingRoot =
    graph.nodes.find(
      (n) =>
        !impact.removedIds.has(n.id) &&
        n.parent_id === null &&
        n.kind !== 'ghost_question',
    ) ??
    graph.nodes.find(
      (n) => !impact.removedIds.has(n.id) && n.kind !== 'ghost_question',
    );
  return remainingRoot?.id ?? null;
}
