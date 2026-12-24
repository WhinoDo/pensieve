import assert from 'node:assert/strict';
import test from 'node:test';
import { computeDistributedEdgeAnchors } from './edgeAnchors.ts';
import {
  collectNodeAncestorChain,
  computeCardVisibleRatio,
  computeOffscreenEdgePortals,
  computePortalFocusViewport,
  computePortalPopoverPosition,
  intersectCubicBezierWithRect,
  intersectRayWithRect,
  PORTAL_MIN_GAP_X,
  resolvePortalSafeRect,
} from './edgePortal.ts';
import type { Point2D, ThinkingEdge, ThinkingGraphState, ThinkingNode } from './types.ts';

function makeNode(
  id: string,
  parentId: string | null,
  kind: ThinkingNode['kind'] = 'issue',
  label = `卡片-${id}`,
): ThinkingNode {
  return { id, kind, label, parent_id: parentId };
}

function makeEdge(
  id: string,
  from: string,
  to: string,
  relation = '拆解子问题',
  edgeKind: ThinkingEdge['edge_kind'] = 'tree',
): ThinkingEdge {
  return { id, from, to, relation, edge_kind: edgeKind };
}

test('纵向布局：父卡片位于视野上方之外时，传送门吸附在安全视口顶边并保留 relation 与完整祖先链', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('root', null, 'issue', '核心架构决策'),
      makeNode('mid', 'root', 'option', '采用双模型分流'),
      makeNode('leaf', 'mid', 'pro', '降低首字节延迟'),
    ],
    edges: [
      makeEdge('e_r_m', 'root', 'mid', '备选方案'),
      makeEdge('e_m_l', 'mid', 'leaf', '支持论据'),
    ],
  };
  const positions: Record<string, Point2D> = {
    root: { x: 480, y: -520 },
    mid: { x: 480, y: -240 },
    leaf: { x: 480, y: 260 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'vertical');

  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'leaf',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
    safeInsets: { top: 64, right: 24, bottom: 32, left: 320 },
  });

  assert.equal(portals.length, 1);
  const p = portals[0]!;
  assert.equal(p.sourceNode.id, 'mid');
  assert.equal(p.side, 'top');
  assert.equal(p.relation, '支持论据');
  assert.equal(p.isReferenceLink, false);
  assert.equal(p.ancestorDepth, 2);
  assert.deepEqual(
    p.ancestors.map((n) => n.id),
    ['root', 'mid'],
  );
  // 必须严格避开左侧写作舱（safeInsets.left=320 -> safe.left=330）与顶栏（safe.top=74）
  assert.ok(p.anchorY === 74);
  assert.ok(p.anchorX >= 330 && p.anchorX <= 960 - 34);
  // 箭头应大致指向上方（-90° 左右）
  assert.ok(p.arrowAngleDeg < -35 && p.arrowAngleDeg > -145);
});

test('纵向布局：子卡左缘被左侧写作舱局部遮挡时，正上方出屏父卡仍吸附在顶边而非误贴左边', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('mid', null, 'option', '父方案'),
      makeNode('leaf', 'mid', 'pro', '子论据'),
    ],
    edges: [makeEdge('e_m_l', 'mid', 'leaf', '支持论据')],
  };
  const positions: Record<string, Point2D> = {
    mid: { x: 200, y: -240 },
    leaf: { x: 200, y: 260 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'vertical');
  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'leaf',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
    safeInsets: { top: 64, right: 24, bottom: 32, left: 320 },
  });
  assert.equal(portals.length, 1);
  assert.equal(portals[0]!.side, 'top');
  assert.equal(portals[0]!.anchorY, 74);
});

test('父卡片已在安全视口内可见时，不显示多余传送门', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('p', null, 'issue', '父议题'),
      makeNode('c', 'p', 'option', '子方案'),
    ],
    edges: [makeEdge('e_p_c', 'p', 'c', '备选方案')],
  };
  const positions: Record<string, Point2D> = {
    p: { x: 300, y: 80 },
    c: { x: 300, y: 280 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'vertical');

  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
  });

  assert.equal(portals.length, 0);
});

test('横向布局：父卡片在左侧出屏时，传送门自动吸附在安全视口左边且不压兄弟卡', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('p', null, 'issue', '左父议题'),
      makeNode('c', 'p', 'fact', '右子事实'),
    ],
    edges: [makeEdge('e_p_c', 'p', 'c', '前提约束')],
  };
  const positions: Record<string, Point2D> = {
    p: { x: -320, y: 240 },
    c: { x: 460, y: 240 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'horizontal');

  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'horizontal',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
    safeInsets: { top: 60, right: 20, bottom: 20, left: 260 },
  });

  assert.equal(portals.length, 1);
  assert.equal(portals[0]!.side, 'left');
  assert.equal(portals[0]!.anchorX, 270);
  // 箭头大致指向左侧（±180°）
  assert.ok(Math.abs(portals[0]!.arrowAngleDeg) > 135);
});

test('放射布局：父卡片位于右下方出屏时，传送门指向真实来向并落在右/底边', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('p', null, 'issue', '中心议题'),
      makeNode('c', 'p', 'option', '左上分支'),
    ],
    edges: [makeEdge('e_p_c', 'p', 'c', '展开')],
  };
  const positions: Record<string, Point2D> = {
    p: { x: 1180, y: 920 },
    c: { x: 320, y: 220 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'radial');

  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'radial',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
  });

  assert.equal(portals.length, 1);
  assert.ok(portals[0]!.side === 'right' || portals[0]!.side === 'bottom');
  assert.ok(portals[0]!.arrowAngleDeg >= 0 && portals[0]!.arrowAngleDeg <= 90);
});

test('多入边（父子树边 + 跨分支 reference_link）同侧出屏时自动防重叠并保持父卡优先', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('p', null, 'issue', '直接父议题'),
      makeNode('ref1', null, 'source', '参考文献 A'),
      makeNode('c', 'p', 'conclusion', '综合判断'),
    ],
    edges: [
      makeEdge('e_p_c', 'p', 'c', '推导结论', 'tree'),
      makeEdge('e_ref_c', 'ref1', 'c', '文献依据', 'reference_link'),
    ],
  };
  const positions: Record<string, Point2D> = {
    p: { x: 340, y: -260 },
    ref1: { x: 370, y: -260 },
    c: { x: 350, y: 260 },
  };
  const anchors = computeDistributedEdgeAnchors(graph.nodes, graph.edges, positions, undefined, 'vertical');

  const portals = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    targetPositions: positions,
    edgeAnchorMap: anchors,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
  });

  assert.equal(portals.length, 2);
  assert.equal(portals[0]!.sourceNode.id, 'p');
  assert.equal(portals[0]!.isReferenceLink, false);
  assert.equal(portals[1]!.sourceNode.id, 'ref1');
  assert.equal(portals[1]!.isReferenceLink, true);
  assert.equal(portals[0]!.side, 'top');
  assert.equal(portals[1]!.side, 'top');
  assert.ok(Math.abs(portals[1]!.anchorX - portals[0]!.anchorX) >= PORTAL_MIN_GAP_X - 1);
});

test('当前焦点卡片自身也完全不在视野内且未偷看时，不误弹无关传送门；偷看锁定期间保持挂载', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('p', null, 'issue', '父卡'),
      makeNode('c', 'p', 'fact', '子卡'),
    ],
    edges: [makeEdge('e_p_c', 'p', 'c', '细化')],
  };
  const positions: Record<string, Point2D> = {
    p: { x: 200, y: -800 },
    c: { x: 200, y: -500 },
  };

  const idle = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
  });
  assert.equal(idle.length, 0);

  const pinned = computeOffscreenEdgePortals({
    graph,
    activeNodeId: 'c',
    positions,
    layoutMode: 'vertical',
    viewport: { x: 0, y: 0, zoom: 1 },
    containerSize: { width: 960, height: 640 },
    pinnedPortalId: 'portal_e_p_c',
  });
  assert.equal(pinned.length, 1);
});

test('悬停预览定位始终严格落在安全视口内，绝不越出边界', () => {
  const safe = resolvePortalSafeRect(
    { width: 960, height: 640 },
    { top: 72, right: 24, bottom: 48, left: 320 },
  )!;
  const cases = [
    { side: 'top' as const, anchorX: safe.left + 20, anchorY: safe.top },
    { side: 'bottom' as const, anchorX: safe.right - 20, anchorY: safe.bottom },
    { side: 'left' as const, anchorX: safe.left, anchorY: safe.bottom - 10 },
    { side: 'right' as const, anchorX: safe.right, anchorY: safe.top + 10 },
  ];

  for (const c of cases) {
    const pos = computePortalPopoverPosition(c, safe, { width: 304, height: 220 });
    assert.ok(pos.left >= safe.left, `side=${c.side} left=${pos.left} < ${safe.left}`);
    assert.ok(pos.left + pos.width <= safe.right, `side=${c.side} right overflow`);
    assert.ok(pos.top >= safe.top, `side=${c.side} top=${pos.top} < ${safe.top}`);
    assert.ok(pos.top + 220 <= safe.bottom + 1, `side=${c.side} bottom overflow`);
  }
});

test('跳转与偷看目标视口将父卡居中于安全视口并使父卡完全可见', () => {
  const positions: Record<string, Point2D> = {
    p: { x: 180, y: -420 },
  };
  const safeInsets = { top: 72, right: 24, bottom: 40, left: 320 };
  const containerSize = { width: 1080, height: 700 };
  const vp = computePortalFocusViewport(
    'p',
    positions,
    undefined,
    { x: 0, y: 0, zoom: 0.92 },
    containerSize,
    safeInsets,
  );
  assert.ok(vp !== null);
  const safe = resolvePortalSafeRect(containerSize, safeInsets)!;
  const vis = computeCardVisibleRatio(positions.p!, { width: 248, height: 84 }, vp!, safe);
  assert.equal(vis, 1);
});

test('collectNodeAncestorChain 防环路且按根→父顺序返回', () => {
  const nodes: ThinkingNode[] = [
    makeNode('a', 'b'),
    makeNode('b', 'a'),
  ];
  const chain = collectNodeAncestorChain(nodes, 'b');
  assert.equal(chain.length, 2);
  assert.deepEqual(
    chain.map((n) => n.id),
    ['a', 'b'],
  );
});

test('贝塞尔穿边界求交与射线兜底求交准确命中四壁', () => {
  const safe = resolvePortalSafeRect({ width: 800, height: 600 })!;
  const bezierHit = intersectCubicBezierWithRect(
    {
      p0: { x: 400, y: -120 },
      p1: { x: 400, y: 40 },
      p2: { x: 400, y: 120 },
      p3: { x: 400, y: 280 },
    },
    safe,
  );
  assert.ok(bezierHit !== null);
  assert.equal(bezierHit!.side, 'top');
  assert.equal(bezierHit!.y, safe.top);
  assert.ok(Math.abs(bezierHit!.x - 400) < 1);

  const rayHit = intersectRayWithRect({ x: 400, y: 300 }, { x: 1200, y: 300 }, safe);
  assert.equal(rayHit.side, 'right');
  assert.equal(rayHit.x, safe.right);
  assert.equal(rayHit.y, 300);
});
