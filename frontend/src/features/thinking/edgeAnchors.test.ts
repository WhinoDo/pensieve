import assert from 'node:assert/strict';
import test from 'node:test';
import {
  BORDER_CORNER_MARGIN_X,
  BORDER_CORNER_MARGIN_Y,
  computeDistributedEdgeAnchors,
  computeThinkingBezierCurve,
  enforceMinSpacing1D,
  MIN_PORT_SPACING_X,
  MIN_PORT_SPACING_Y,
} from './edgeAnchors.ts';
import { CARD_HEIGHT, CARD_WIDTH } from './layout.ts';
import type { Point2D, ThinkingEdge, ThinkingNode } from './types.ts';

function node(id: string, parentId: string | null, kind: ThinkingNode['kind'] = 'option'): ThinkingNode {
  return { id, kind, label: id, parent_id: parentId };
}

function edge(id: string, from: string, to: string): ThinkingEdge {
  return { id, from, to, relation: '分支' };
}

test('enforceMinSpacing1D 严格满足边界与最小间距约束并保持顺序零交叉', () => {
  const crowded = [120, 121, 123, 124];
  const spaced = enforceMinSpacing1D(crowded, 20, 228, 36);
  assert.equal(spaced.length, 4);
  assert.ok(spaced[0]! >= 20);
  assert.ok(spaced[3]! <= 228);
  for (let i = 0; i < spaced.length - 1; i += 1) {
    assert.ok(
      spaced[i + 1]! - spaced[i]! >= 36 - 0.11,
      `gap too small: ${spaced[i + 1]! - spaced[i]!}`,
    );
  }
});

test('放射布局：同侧两条近角度向上连线（实线+虚线）不再重叠，强制宽裕拉开且满足最小像素间隔', () => {
  const nodes: ThinkingNode[] = [
    node('root', null, 'issue'),
    node('up_ghost', 'root', 'ghost_question'),
    node('up_solid', 'root', 'fact'),
  ];
  const edges: ThinkingEdge[] = [
    edge('e_ghost', 'root', 'up_ghost'),
    edge('e_solid', 'root', 'up_solid'),
  ];
  // 复现截图场景：两个上方子节点几乎正对中心上方，仅水平错开 12px
  const positions: Record<string, Point2D> = {
    root: { x: 0, y: 0 },
    up_ghost: { x: -6, y: -260 },
    up_solid: { x: 6, y: -260 },
  };

  const map = computeDistributedEdgeAnchors(nodes, edges, positions, undefined, 'radial');
  const aGhost = map.get('e_ghost')!.source;
  const aSolid = map.get('e_solid')!.source;
  assert.equal(aGhost.side, 'top');
  assert.equal(aSolid.side, 'top');
  // 保序：左子卡端口在左、右子卡端口在右
  assert.ok(aGhost.point.x < aSolid.point.x);
  // 远大于最小间距 36px（2 条边宽裕拉开至 ~92px）
  const gap = aSolid.point.x - aGhost.point.x;
  assert.ok(gap >= MIN_PORT_SPACING_X, `expected >= ${MIN_PORT_SPACING_X}, got ${gap}`);
  assert.ok(gap >= 75, `expected generous spread for 2 edges, got ${gap}`);
  // 严格远离四角圆角退让区
  assert.ok(aGhost.point.x >= BORDER_CORNER_MARGIN_X);
  assert.ok(aSolid.point.x <= CARD_WIDTH - BORDER_CORNER_MARGIN_X);
});

test('纵向布局：多条子连线在父卡底边按子节点横坐标保序拉开且全部满足最小间距 36px', () => {
  const childIds = ['c1', 'c2', 'c3', 'c4', 'c5', 'c6'];
  const nodes: ThinkingNode[] = [
    node('root', null, 'issue'),
    ...childIds.map((id) => node(id, 'root', 'option')),
  ];
  const edges: ThinkingEdge[] = childIds.map((id, i) => edge(`e_${i}`, 'root', id));
  const positions: Record<string, Point2D> = {
    root: { x: 0, y: 0 },
  };
  childIds.forEach((id, i) => {
    positions[id] = { x: (i - 2.5) * 280, y: 160 };
  });

  const map = computeDistributedEdgeAnchors(nodes, edges, positions, undefined, 'vertical');
  const xs = edges.map((e) => {
    const src = map.get(e.id)!.source;
    assert.equal(src.side, 'bottom');
    assert.equal(src.point.y, CARD_HEIGHT);
    return src.point.x;
  });

  for (let i = 0; i < xs.length - 1; i += 1) {
    assert.ok(xs[i + 1]! - xs[i]! >= MIN_PORT_SPACING_X - 0.11);
  }
  assert.ok(xs[0]! >= BORDER_CORNER_MARGIN_X);
  assert.ok(xs[xs.length - 1]! <= CARD_WIDTH - BORDER_CORNER_MARGIN_X);
});

test('横向布局：多条子连线在父卡右边按纵坐标保序拉开并满足最小间距 28px', () => {
  const nodes: ThinkingNode[] = [
    node('root', null, 'issue'),
    node('top_c', 'root', 'pro'),
    node('mid_c', 'root', 'option'),
    node('bot_c', 'root', 'con'),
  ];
  const edges: ThinkingEdge[] = [
    edge('e_t', 'root', 'top_c'),
    edge('e_m', 'root', 'mid_c'),
    edge('e_b', 'root', 'bot_c'),
  ];
  const positions: Record<string, Point2D> = {
    root: { x: 0, y: 0 },
    top_c: { x: 320, y: -140 },
    mid_c: { x: 320, y: 0 },
    bot_c: { x: 320, y: 140 },
  };

  const map = computeDistributedEdgeAnchors(nodes, edges, positions, undefined, 'horizontal');
  const ys = ['e_t', 'e_m', 'e_b'].map((id) => {
    const src = map.get(id)!.source;
    assert.equal(src.side, 'right');
    assert.equal(src.point.x, CARD_WIDTH);
    return src.point.y;
  });

  assert.ok(ys[0]! >= BORDER_CORNER_MARGIN_Y);
  assert.ok(ys[2]! <= CARD_HEIGHT - BORDER_CORNER_MARGIN_Y);
  assert.ok(ys[1]! - ys[0]! >= MIN_PORT_SPACING_Y - 0.11);
  assert.ok(ys[2]! - ys[1]! >= MIN_PORT_SPACING_Y - 0.11);
});

test('放射布局短边超载保护：右侧射出 5 条连线时自动向顶/底边保序分流，每条边均守住最小间隔', () => {
  const ids = ['r1', 'r2', 'r3', 'r4', 'r5'];
  const nodes: ThinkingNode[] = [
    node('center', null, 'issue'),
    ...ids.map((id) => node(id, 'center', 'fact')),
  ];
  const edges: ThinkingEdge[] = ids.map((id) => edge(`e_${id}`, 'center', id));
  const positions: Record<string, Point2D> = {
    center: { x: 0, y: 0 },
    r1: { x: 420, y: -110 },
    r2: { x: 420, y: -55 },
    r3: { x: 420, y: 0 },
    r4: { x: 420, y: 55 },
    r5: { x: 420, y: 110 },
  };

  const map = computeDistributedEdgeAnchors(nodes, edges, positions, undefined, 'radial');
  const bySide = { top: [] as number[], bottom: [] as number[], left: [] as number[], right: [] as number[] };
  for (const e of edges) {
    const src = map.get(e.id)!.source;
    bySide[src.side].push(src.side === 'top' || src.side === 'bottom' ? src.point.x : src.point.y);
  }

  // 右侧 96px 卡片容量上限为 3 条，其余 2 条已分流至 top / bottom
  assert.ok(bySide.right.length <= 3);
  assert.ok(bySide.top.length + bySide.bottom.length >= 2);
  bySide.right.sort((a, b) => a - b);
  for (let i = 0; i < bySide.right.length - 1; i += 1) {
    assert.ok(bySide.right[i + 1]! - bySide.right[i]! >= MIN_PORT_SPACING_Y - 0.11);
  }
});

test('纵向布局跨分支 reference_link：相邻同层走侧边短连，跨中间卡同层走底部外拱绕开所有中间卡片', () => {
  const nodes: ThinkingNode[] = [
    node('root', null, 'issue'),
    node('src1', 'root', 'source'),
    node('src2', 'root', 'source'),
    node('opt1', 'root', 'option'),
    node('opt2', 'root', 'option'),
  ];
  const edges: ThinkingEdge[] = [
    { id: 'ref_adj', from: 'src2', to: 'opt1', relation: '基线对照', edge_kind: 'reference_link' },
    { id: 'ref_span', from: 'src1', to: 'opt2', relation: '架构依据', edge_kind: 'reference_link' },
  ];
  const positions: Record<string, Point2D> = {
    root: { x: 420, y: 0 },
    src1: { x: 0, y: 160 },
    src2: { x: 280, y: 160 },
    opt1: { x: 560, y: 160 },
    opt2: { x: 840, y: 160 },
  };
  const sizes = {
    opt1: { width: CARD_WIDTH, height: 140 },
  };

  const map = computeDistributedEdgeAnchors(nodes, edges, positions, sizes, 'vertical');

  // 相邻同层卡片无阻挡：直接 right -> left 侧边短连
  const adj = map.get('ref_adj')!;
  assert.equal(adj.source.side, 'right');
  assert.equal(adj.target.side, 'left');
  assert.equal(adj.bowApex, undefined);

  // 跨中间卡片同层引用：改为 bottom -> bottom，且中点严格低于中间最高卡（160 + 140 = 300）
  const span = map.get('ref_span')!;
  assert.equal(span.source.side, 'bottom');
  assert.equal(span.target.side, 'bottom');
  assert.ok(typeof span.bowApex === 'number' && span.bowApex >= 300 + 24);

  const curve = computeThinkingBezierCurve({
    sourceX: span.source.point.x,
    sourceY: span.source.point.y,
    sourceSide: span.source.side,
    targetX: span.target.point.x,
    targetY: span.target.point.y,
    targetSide: span.target.side,
    curvature: 0.36,
    bowApex: span.bowApex,
  });
  assert.equal(curve.labelY, span.bowApex);
});
