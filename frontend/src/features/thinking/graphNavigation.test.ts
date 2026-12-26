import assert from 'node:assert/strict';
import test from 'node:test';
import {
  collectCollapsedAncestorsToUnfold,
  computeCollapsedIdsForMaxDepth,
  computeJudgmentBranchProjection,
  computeLineageSpotlight,
  computeSoloBranchCollapsedIds,
  computeSpineFocusProjection,
  filterAndSearchGraphNodes,
  isExternalReferenceNode,
  isJudgmentSpineKind,
} from './graphNavigation.ts';
import type { ThinkingGraphState } from './types.ts';

const SAMPLE_GRAPH: ThinkingGraphState = {
  nodes: [
    { id: 'root', kind: 'issue', label: '单卡 48GB 显存分配架构', parent_id: null },
    { id: 'optA', kind: 'option', label: '双模型同驻 + Triton Attention', parent_id: 'root' },
    { id: 'optB', kind: 'option', label: '按需卸载切换权重', parent_id: 'root' },
    {
      id: 'factA1',
      kind: 'fact',
      tag: '显存公式',
      label: 'KV Cache 剩余 26GB',
      latex: 'M_{kv} = 48 - 19.5 - 1.8',
      parent_id: 'optA',
    },
    { id: 'concA', kind: 'conclusion', label: '采纳双模型常驻方案', parent_id: 'factA1' },
    { id: 'conB1', kind: 'con', label: '冷加载延迟 > 12s 打断心流', parent_id: 'optB' },
    { id: 'src1', kind: 'source', label: 'SGLang RadixAttention 论文', parent_id: 'root' },
    { id: 'cand1', kind: 'action', stage: 'candidate', label: '压测 8 并发膨胀比', parent_id: 'concA' },
  ],
  edges: [
    { id: 'e1', from: 'root', to: 'optA', relation: '方案' },
    { id: 'e2', from: 'root', to: 'optB', relation: '方案' },
    { id: 'e3', from: 'optA', to: 'factA1', relation: '依据' },
    { id: 'e4', from: 'factA1', to: 'concA', relation: '推导' },
    { id: 'e5', from: 'optB', to: 'conB1', relation: '缺陷' },
    { id: 'e6', from: 'root', to: 'src1', relation: '文献' },
    { id: 'e7', from: 'concA', to: 'cand1', relation: '下一步' },
    { id: 'eref', from: 'src1', to: 'concA', relation: '理论支撑', edge_kind: 'reference_link' },
  ],
};

test('filterAndSearchGraphNodes matches cross-kind latex, custom tag, and stage presets', () => {
  const formulaHits = filterAndSearchGraphNodes(SAMPLE_GRAPH, '', 'formula');
  assert.deepEqual(formulaHits.map((n) => n.id), ['factA1']);

  const latexQueryHits = filterAndSearchGraphNodes(SAMPLE_GRAPH, '19.5', 'all');
  assert.deepEqual(latexQueryHits.map((n) => n.id), ['factA1']);

  const candidateHits = filterAndSearchGraphNodes(SAMPLE_GRAPH, '', 'candidate');
  assert.deepEqual(candidateHits.map((n) => n.id), ['cand1']);
});

test('computeLineageSpotlight captures ancestor chain, descendants, and reference_link peers while excluding unrelated branches', () => {
  const spotlight = computeLineageSpotlight(SAMPLE_GRAPH, 'concA');
  assert.ok(spotlight);
  assert.deepEqual(
    Array.from(spotlight.nodeIds).sort(),
    ['cand1', 'concA', 'factA1', 'optA', 'root', 'src1'],
  );
  assert.equal(spotlight.nodeIds.has('optB'), false);
  assert.equal(spotlight.nodeIds.has('conB1'), false);
  assert.equal(spotlight.edgeIds.has('eref'), true);
});

test('computeCollapsedIdsForMaxDepth, solo branch, and collectCollapsedAncestorsToUnfold work deterministically', () => {
  // 收至 2 层（depth 0 + depth 1 可见，depth >= 1 的非叶节点被折叠）
  const depth1 = computeCollapsedIdsForMaxDepth(SAMPLE_GRAPH, 1);
  assert.equal(depth1.has('root'), false);
  assert.equal(depth1.has('optA'), true);
  assert.equal(depth1.has('optB'), true);

  // 独奏 optA 分支：optB 被收起，root / optA / factA1 / concA 保持展开
  const solo = computeSoloBranchCollapsedIds(SAMPLE_GRAPH, 'factA1');
  assert.equal(solo.has('optB'), true);
  assert.equal(solo.has('root'), false);
  assert.equal(solo.has('optA'), false);
  assert.equal(solo.has('factA1'), false);

  // 定位折叠深处的 cand1 时自动找出需展开的折叠祖先
  const toUnfold = collectCollapsedAncestorsToUnfold(
    SAMPLE_GRAPH,
    'cand1',
    new Set(['optA', 'concA']),
  );
  assert.deepEqual(toUnfold.sort(), ['concA', 'optA']);
});

test('computeJudgmentBranchProjection lights up chosen spine path (including intermediate bridge) and retains unchosen branch as muted contrast', () => {
  const unweighed = computeJudgmentBranchProjection(SAMPLE_GRAPH, new Set());
  assert.equal(unweighed.weighableIssueOptionCounts.get('root'), 2);
  assert.equal(unweighed.decidedIssueIds.has('root'), false);
  assert.equal(unweighed.unselectedBranchNodeIds.size, 0);

  const decided = computeJudgmentBranchProjection(SAMPLE_GRAPH, new Set(['opt_optA']));
  assert.equal(decided.decidedIssueIds.has('root'), true);
  // 主选路径包含 root -> optA -> factA1(桥梁) -> concA
  assert.deepEqual(
    Array.from(decided.selectedPathNodeIds).sort(),
    ['concA', 'factA1', 'optA', 'root'],
  );
  assert.deepEqual(
    Array.from(decided.selectedPathEdgeIds).sort(),
    ['e1', 'e3', 'e4'],
  );
  // 落选分支 optB 及其子卡 conB1 进入低饱和留痕对照集合，不被删除
  assert.deepEqual(Array.from(decided.unselectedOptionRootIds), ['optB']);
  assert.deepEqual(
    Array.from(decided.unselectedBranchNodeIds).sort(),
    ['conB1', 'optB'],
  );
  assert.deepEqual(
    Array.from(decided.unselectedBranchEdgeIds).sort(),
    ['e2', 'e5'],
  );
});

test('computeSpineFocusProjection and external reference helpers preserve connected spine while muting background leaves', () => {
  const spineHits = filterAndSearchGraphNodes(SAMPLE_GRAPH, '', 'spine');
  assert.deepEqual(
    spineHits.map((n) => n.id),
    ['root', 'optA', 'optB', 'concA'],
  );

  const proj = computeSpineFocusProjection(SAMPLE_GRAPH);
  // factA1 作为 concA 的祖先保持高亮不产生孤岛；conB1 / src1 / cand1 退居背景
  assert.deepEqual(
    Array.from(proj.spineNodeIds).sort(),
    ['concA', 'factA1', 'optA', 'optB', 'root'],
  );
  assert.deepEqual(
    Array.from(proj.supportMutedNodeIds).sort(),
    ['cand1', 'conB1', 'src1'],
  );

  assert.equal(isJudgmentSpineKind('issue'), true);
  assert.equal(isJudgmentSpineKind('option'), true);
  assert.equal(isJudgmentSpineKind('conclusion'), true);
  assert.equal(isJudgmentSpineKind('fact'), false);

  assert.equal(
    isExternalReferenceNode({ id: 's', kind: 'source', label: '文献', parent_id: null }),
    true,
  );
  assert.equal(
    isExternalReferenceNode({ id: 'r', kind: 'fact', origin: 'reference', label: '摘录', parent_id: null }),
    true,
  );
  assert.equal(
    isExternalReferenceNode({ id: 'p', kind: 'option', origin: 'body', label: '我的方案', parent_id: null }),
    false,
  );
});
