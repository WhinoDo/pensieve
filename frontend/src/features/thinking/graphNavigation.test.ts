import assert from 'node:assert/strict';
import test from 'node:test';
import {
  collectCollapsedAncestorsToUnfold,
  computeCollapsedIdsForMaxDepth,
  computeLineageSpotlight,
  computeSoloBranchCollapsedIds,
  filterAndSearchGraphNodes,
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
