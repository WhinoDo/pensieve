import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  computeCellSpans,
  createThinkingCell,
  serializeCells,
  shiftGraphEvidenceForCellEdit,
} from '../writing/thinkingCells.ts';
import { verifyCodePointEvidence, type ThinkingGraphState } from './types.ts';
import {
  shouldClearHoveredNode,
  shouldIgnoreCardMouseLeave,
} from './cardHover.ts';

test('BUG-36f765-R4-4: shouldClearHoveredNode ignores stale sibling mouseleave after hover moves to n4', () => {
  assert.equal(shouldClearHoveredNode('n4', 'n3'), false);
  assert.equal(shouldClearHoveredNode('n4', 'n2'), false);
  assert.equal(shouldClearHoveredNode(null, 'n3'), false);
  assert.equal(shouldClearHoveredNode('n4', 'n4'), true);
});

test('BUG-36f765-R4-4: shouldIgnoreCardMouseLeave suppresses spurious leave while shell still matches :hover or contains relatedTarget', () => {
  const child = { kind: 'child' };
  const outside = { kind: 'outside' };

  const stillHoveredEl = {
    contains: () => false,
    matches: (sel: string) => sel === ':hover',
  };
  assert.equal(shouldIgnoreCardMouseLeave(stillHoveredEl, outside), true);
  assert.equal(shouldIgnoreCardMouseLeave(stillHoveredEl, null), true);

  const containedTargetEl = {
    contains: (node: unknown) => node === child,
    matches: () => false,
  };
  assert.equal(shouldIgnoreCardMouseLeave(containedTargetEl, child), true);
  assert.equal(shouldIgnoreCardMouseLeave(containedTargetEl, outside), false);
  assert.equal(shouldIgnoreCardMouseLeave(containedTargetEl, null), false);

  // Non-Node relatedTarget that causes native contains() to throw must not crash
  const throwingContainsEl = {
    contains: () => {
      throw new TypeError('Failed to execute contains');
    },
    matches: () => false,
  };
  assert.equal(shouldIgnoreCardMouseLeave(throwingContainsEl, outside), false);

  // Environments where matches(':hover') throws or is absent fall back cleanly
  const noMatchesEl = {
    contains: () => false,
    matches: () => {
      throw new SyntaxError('unsupported selector');
    },
  };
  assert.equal(shouldIgnoreCardMouseLeave(noMatchesEl, outside), false);
  assert.equal(shouldIgnoreCardMouseLeave(null, outside), false);
});

test('BUG-36f765-R4-4: ThinkingCardNode and ThinkingGraphPane guard mouseleave so hover spotlight cannot be wiped by sibling or spurious leaves', () => {
  const cardTsx = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  const paneTsx = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');

  // ThinkingCardNode must not call onHoverNode(null) unconditionally on mouseleave
  assert.doesNotMatch(
    cardTsx,
    /onMouseLeave=\{\(\)\s*=>\s*onHoverNode\(null\)\}/,
    'ThinkingCardNode must not unconditionally clear hoveredNodeId on mouseleave',
  );
  assert.match(
    cardTsx,
    /shouldIgnoreCardMouseLeave\(event\.currentTarget,\s*event\.relatedTarget\)/,
    'ThinkingCardNode must ignore spurious mouseleave while card shell remains hovered or contains relatedTarget',
  );
  assert.match(
    cardTsx,
    /if\s*\(\s*onHoverLeaveNode\s*\)\s*\{\s*onHoverLeaveNode\(node\.id\);/,
    'ThinkingCardNode must clear hover through owner-aware onHoverLeaveNode when provided',
  );

  // ThinkingGraphPane must track hoverOwnerRef synchronously and gate clearing through shouldClearHoveredNode
  assert.match(
    paneTsx,
    /const\s+hoverOwnerRef\s*=\s*useRef<string\s*\|\s*null>\(hoveredNodeId\);/,
    'ThinkingGraphPane must track active hover owner synchronously in a ref',
  );
  assert.match(
    paneTsx,
    /shouldClearHoveredNode\(hoverOwnerRef\.current,\s*nodeId\)/,
    'ThinkingGraphPane must ignore stale mouseleave events from non-owner cards',
  );
  assert.match(
    paneTsx,
    /onHoverNode:\s*handleHoverEnter/,
    'ThinkingGraphPane must route card hover enters through handleHoverEnter',
  );
  assert.match(
    paneTsx,
    /onHoverLeaveNode:\s*handleHoverLeave/,
    'ThinkingGraphPane must route card hover leaves through handleHoverLeave',
  );
  assert.equal(
    (paneTsx.match(/\bonHoverNode\(/g) ?? []).length,
    2,
    'ThinkingGraphPane must only invoke raw onHoverNode inside handleHoverEnter and handleHoverLeave',
  );
});

test('BUG-36f765-R4-4: ZWJ emoji prepend in cell 0 keeps n2/n3/n4 code-point evidence verified alongside hover transitions', () => {
  const c0 = createThinkingCell('🚀👨‍💻🛠️✨👨‍👩‍👧‍👦', 'cell-0');
  const c1 = createThinkingCell('🏳️‍🌈👩‍🚀🧑‍🔬', 'cell-1');
  const c2 = createThinkingCell('   \n\n\n\n   \n\n', 'cell-2');
  const q2 = '必须把首屏延迟压到 40ms 以下';
  const q3 = '状态机只允许从 0 单调递增到 1';
  const q4 = '路线图保留多端离线同步接口';
  const c3 = createThinkingCell(
    `🚀👨‍💻 [P0] 核心约束：${q2}。\n👨‍👩‍👧‍👦 [0, 1] ${q3}。\n✨ [2027] ${q4}。`,
    'cell-3',
  );
  const prevCells = [c0, c1, c2, c3];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '系统设计', parent_id: null },
      { id: 'n2', kind: 'conclusion', label: '延迟约束', parent_id: 'n1', evidence: makeEv(prevBody, q2) },
      { id: 'n3', kind: 'fact', label: '状态机约束', parent_id: 'n1', evidence: makeEv(prevBody, q3) },
      { id: 'n4', kind: 'fact', label: '路线图保留', parent_id: 'n1', evidence: makeEv(prevBody, q4) },
    ],
    edges: [],
  };
  const c0MutA = createThinkingCell(`👨‍👩‍👧‍👦👨‍👩‍👧‍👦🇨🇳🇺🇸👩🏽‍💻1️⃣❤️\n\n\n${c0.text}`, 'cell-0');
  const nextCells = [c0MutA, c1, c2, c3];
  const nextBody = serializeCells(nextCells);
  const nextSpans = computeCellSpans(nextCells);
  const shifted = shiftGraphEvidenceForCellEdit({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    cellOwnerMap: new Map(),
  });
  assert.equal(shifted.changed, true);
  for (const id of ['n2', 'n3', 'n4']) {
    const node = shifted.graph.nodes.find((n) => n.id === id);
    assert.ok(node?.evidence, `${id} must retain evidence after cell 0 ZWJ prepend`);
    assert.ok(
      verifyCodePointEvidence(nextBody, node.evidence),
      `${id} evidence must verify against shifted body`,
    );
  }
});
