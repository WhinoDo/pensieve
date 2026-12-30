import assert from 'node:assert/strict';
import test from 'node:test';
import type { ThinkingNode } from '../features/thinking/types.ts';
import {
  applyFoldAllOutlineToggle,
  buildOutlineTreeRows,
  computeFoldAllOutlineState,
  toggleOutlineCardFold,
} from './outlineFolding.ts';

function makeNode(
  id: string,
  parentId: string | null,
  label: string,
  extra?: Partial<ThinkingNode>,
): ThinkingNode {
  return {
    id,
    kind: parentId === null ? 'issue' : 'fact',
    label,
    parent_id: parentId,
    origin: 'node_input',
    stage: 'committed',
    ...extra,
  };
}

const SAMPLE_TREE: ThinkingNode[] = [
  makeNode('p_root', null, '核心议题'),
  makeNode('b1', 'p_root', '分支一', { note: '多行备注内容' }),
  makeNode('b1_c1', 'b1', '子卡 1-1', { note: '子卡详细说明' }),
  makeNode('b1_c2', 'b1', '子卡 1-2'),
  makeNode('b1_c2_g1', 'b1_c2', '孙卡 1-2-1'),
  makeNode('b2', 'p_root', '叶子分支二', { kind: 'conclusion', note: '结论要点' }),
];

test('buildOutlineTreeRows computes direct childCount, total descendantCount, and respects ignoreBranchCollapse', () => {
  const full = buildOutlineTreeRows({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(),
  });
  assert.deepEqual(
    full.map((r) => [r.node.id, r.depth, r.childCount, r.descendantCount]),
    [
      ['p_root', 0, 2, 5],
      ['b1', 1, 2, 3],
      ['b1_c1', 2, 0, 0],
      ['b1_c2', 2, 1, 1],
      ['b1_c2_g1', 3, 0, 0],
      ['b2', 1, 0, 0],
    ],
  );

  // Collapsing b1 hides b1_c1, b1_c2, b1_c2_g1 in normal mode
  const collapsed = buildOutlineTreeRows({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(['b1']),
  });
  assert.deepEqual(
    collapsed.map((r) => r.node.id),
    ['p_root', 'b1', 'b2'],
  );

  // When filtering/searching, ignoreBranchCollapse exposes descendants even under collapsed root/branch
  const filtered = buildOutlineTreeRows({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(['p_root', 'b1']),
    ignoreBranchCollapse: true,
  });
  assert.equal(filtered.length, SAMPLE_TREE.length);
});

test('toggleOutlineCardFold folds leaf body independently and syncs parent body + subtree collapse', () => {
  // 1. Leaf card b2 folds only into foldedCardIds
  const foldLeaf = toggleOutlineCardFold({
    nodeId: 'b2',
    hasChildren: false,
    collapsedNodeIds: new Set(),
    foldedCardIds: new Set(),
  });
  assert.equal(foldLeaf.nowCompact, true);
  assert.equal(foldLeaf.nextFoldedCardIds.has('b2'), true);
  assert.equal(foldLeaf.nextCollapsedNodeIds.has('b2'), false);

  const unfoldLeaf = toggleOutlineCardFold({
    nodeId: 'b2',
    hasChildren: false,
    collapsedNodeIds: foldLeaf.nextCollapsedNodeIds,
    foldedCardIds: foldLeaf.nextFoldedCardIds,
  });
  assert.equal(unfoldLeaf.nowCompact, false);
  assert.equal(unfoldLeaf.nextFoldedCardIds.has('b2'), false);

  // 2. Parent card b1 folds both its body and its child subtree in one click
  const foldBranch = toggleOutlineCardFold({
    nodeId: 'b1',
    hasChildren: true,
    collapsedNodeIds: new Set(),
    foldedCardIds: new Set(),
  });
  assert.equal(foldBranch.nowCompact, true);
  assert.equal(foldBranch.nextCollapsedNodeIds.has('b1'), true);
  assert.equal(foldBranch.nextFoldedCardIds.has('b1'), true);

  // 3. Clicking again expands both body and subtree
  const unfoldBranch = toggleOutlineCardFold({
    nodeId: 'b1',
    hasChildren: true,
    collapsedNodeIds: foldBranch.nextCollapsedNodeIds,
    foldedCardIds: foldBranch.nextFoldedCardIds,
  });
  assert.equal(unfoldBranch.nowCompact, false);
  assert.equal(unfoldBranch.nextCollapsedNodeIds.has('b1'), false);
  assert.equal(unfoldBranch.nextFoldedCardIds.has('b1'), false);
});

test('applyFoldAllOutlineToggle collapses all non-root cards & branches while keeping root children scannable, then expands all', () => {
  const initialState = computeFoldAllOutlineState({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(),
    foldedCardIds: new Set(),
  });
  assert.equal(initialState.allCompact, false);

  const foldedAll = applyFoldAllOutlineToggle({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(),
    foldedCardIds: new Set(),
  });
  assert.equal(foldedAll.nowCompact, true);
  // Root p_root stays un-collapsed in collapsedNodeIds so top-level branches stay visible!
  assert.equal(foldedAll.nextCollapsedNodeIds.has('p_root'), false);
  assert.equal(foldedAll.nextCollapsedNodeIds.has('b1'), true);
  assert.equal(foldedAll.nextFoldedCardIds.has('b1'), true);
  assert.equal(foldedAll.nextFoldedCardIds.has('b2'), true);

  const visibleAfterFoldAll = buildOutlineTreeRows({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: foldedAll.nextCollapsedNodeIds,
  });
  assert.deepEqual(
    visibleAfterFoldAll.map((r) => r.node.id),
    ['p_root', 'b1', 'b2'],
  );

  // Next click expands everything cleanly
  const expandedAll = applyFoldAllOutlineToggle({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: foldedAll.nextCollapsedNodeIds,
    foldedCardIds: foldedAll.nextFoldedCardIds,
  });
  assert.equal(expandedAll.nowCompact, false);
  assert.equal(expandedAll.nextCollapsedNodeIds.size, 0);
  assert.equal(expandedAll.nextFoldedCardIds.size, 0);
});

test('applyFoldAllOutlineToggle falls back to folding root cards when board only has root-level nodes', () => {
  const flatRoots = [
    makeNode('r1', null, '独立卡一', { note: '详细说明一' }),
    makeNode('r2', null, '独立卡二', { note: '详细说明二' }),
  ];
  const folded = applyFoldAllOutlineToggle({
    nodes: flatRoots,
    collapsedNodeIds: new Set(),
    foldedCardIds: new Set(),
  });
  assert.equal(folded.nowCompact, true);
  assert.deepEqual(Array.from(folded.nextFoldedCardIds).sort(), ['r1', 'r2']);
});

test('buildOutlineTreeRows hides all descendants when collapsing root without leaking them as orphans, and still recovers cyclic nodes', () => {
  // Collapsing root p_root must show ONLY p_root (regression test for orphan-loop bug)
  const rootCollapsed = buildOutlineTreeRows({
    nodes: SAMPLE_TREE,
    collapsedNodeIds: new Set(['p_root']),
  });
  assert.deepEqual(
    rootCollapsed.map((r) => r.node.id),
    ['p_root'],
  );

  // Disconnected cycle nodes remain visible when not collapsed, with accurate descendantCount on every node
  const cyclicNodes: ThinkingNode[] = [
    makeNode('c1', 'c2', '环路节点 A'),
    makeNode('c2', 'c1', '环路节点 B'),
  ];
  const cyclicRows = buildOutlineTreeRows({
    nodes: cyclicNodes,
    collapsedNodeIds: new Set(),
  });
  assert.deepEqual(
    cyclicRows.map((r) => [r.node.id, r.descendantCount]),
    [
      ['c1', 1],
      ['c2', 1],
    ],
  );
});
