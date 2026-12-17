import assert from 'node:assert/strict';
import test from 'node:test';
import {
  areNormalizedTextsCharEquivalent,
  capturePrunedTombstones,
  detectTextDeletion,
  hasMatchingPrunedTombstone,
  normalizeForEvidenceMatch,
  pruneGraphForText,
  restoreGraphFromTombstones,
  TOMBSTONE_TTL_MS,
} from './prune.ts';
import type { PinnedPositionMap, ThinkingGraphState } from './types.ts';

test('detectTextDeletion distinguishes append, typos, pure deletion, and equal/longer in-place replacement', () => {
  const base = '核心问题：部署架构选型。\n方案 A：调用云端接口省事但成本很高。';

  // 1) 纯末尾追加：不触发删改
  const appendDiff = detectTextDeletion(base, `${base}\n另外需要支持断网离线。`);
  assert.equal(appendDiff.hasRemovalOrEdit, false);
  assert.equal(appendDiff.hasSubstantialRemoval, false);
  assert.equal(appendDiff.pureDeletion, false);

  // 2) 改 2 个错字：非实质删改
  const typoDiff = detectTextDeletion(
    '方案 B：前端按引用即时剪枝配合后端语义对账。',
    '方案 B：前端按饮用即时剪枝配合后端语意对账。',
  );
  assert.equal(typoDiff.hasRemovalOrEdit, true);
  assert.equal(typoDiff.removedChars, 2);
  assert.equal(typoDiff.hasSubstantialRemoval, false);
  assert.equal(typoDiff.pureDeletion, false);

  // 3) 纯删减一整句
  const delDiff = detectTextDeletion(base, '核心问题：部署架构选型。');
  assert.equal(delDiff.hasRemovalOrEdit, true);
  assert.equal(delDiff.hasSubstantialRemoval, true);
  assert.equal(delDiff.pureDeletion, true);
  assert.ok(delDiff.removedChars >= 12);

  // 4) 原地等长/变长覆盖替换（删 A 写 B，净字数变长 netRemovedChars == 0）：精准识别实质替换
  const replaceDiff = detectTextDeletion(
    base,
    '核心问题：部署架构选型。\n方案 B：完全改用本地 SGLang 双端口流式推理，零外网依赖且延迟极低。',
  );
  assert.equal(replaceDiff.netRemovedChars, 0);
  assert.equal(replaceDiff.hasRemovalOrEdit, true);
  assert.equal(replaceDiff.hasSubstantialRemoval, true);
  assert.equal(replaceDiff.pureDeletion, false);
  assert.ok(replaceDiff.removedChars >= 10);
  assert.ok(replaceDiff.addedChars >= 20);
});

test('tombstone restores pruned node with original id, pinned position, collapsed state, and cascaded ghost on Cmd+Z and cut-paste relocation', () => {
  const s1 = '核心问题：如何让思考图谱与正文删减保持同步？';
  const s2 = '方案 B：本地零延迟剪枝配合决策网关对账。';
  const s3 = '风险是每次删字都全图重绘会导致严重卡顿闪烁。';
  const fullBody = `${s1}\n${s2}\n${s3}`;
  const shortBody = `${s1}\n${s2}`;

  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '思考图谱删减同步',
        parent_id: null,
        evidence: { start: 0, end: s1.length, quote: s1 },
      },
      {
        id: 'n2',
        kind: 'option',
        label: '本地剪枝配决策网关',
        parent_id: 'n1',
        evidence: { start: s1.length + 1, end: s1.length + 1 + s2.length, quote: s2 },
      },
      {
        id: 'n3',
        kind: 'con',
        label: '全图重绘卡顿闪烁',
        parent_id: 'n2',
        evidence: {
          start: s1.length + s2.length + 2,
          end: fullBody.length,
          quote: s3,
        },
        collapsed: true,
      },
      {
        id: 'g3',
        kind: 'ghost_question',
        label: '待思考：如何避免撤销丢坐标？',
        parent_id: 'n3',
      },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '方案' },
      { id: 'e23', from: 'n2', to: 'n3', relation: '风险' },
      { id: 'e3g', from: 'n3', to: 'g3', relation: '盲点' },
    ],
  };
  const pinned: PinnedPositionMap = { n3: { x: 420, y: 260 } };
  const collapsed = new Set<string>(['n3']);

  // 1) 删除 s3：本地即时剪枝 n3 及级联盲点 g3，并写入 20 秒墓碑
  const pruned = pruneGraphForText(graph, shortBody);
  assert.equal(pruned.changed, true);
  assert.deepEqual(new Set(pruned.removedNodeIds), new Set(['n3', 'g3']));
  assert.deepEqual(
    pruned.graph.nodes.map((n) => n.id),
    ['n1', 'n2'],
  );

  const t0 = 10_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: pinned,
    prevCollapsed: collapsed,
    removedNodeIds: pruned.removedNodeIds,
    prevBody: fullBody,
    clearAllBatch: false,
    nowMs: t0,
  });
  assert.equal(tombstones.length, 1);
  assert.equal(tombstones[0]?.node.id, 'n3');
  assert.deepEqual(tombstones[0]?.pinnedPos, { x: 420, y: 260 });
  assert.equal(tombstones[0]?.cascadedNodes.length, 1);
  assert.equal(tombstones[0]?.cascadedNodes[0]?.node.id, 'g3');

  // 2) 5 秒后 Cmd+X -> Cmd+V 将 s3 粘贴到文档开头：原 ID、手调坐标、折叠态、附属盲点均复活且重锚到 0，fullyCovered=true
  const relocatedBody = `${s3}\n${s1}\n${s2}`;
  assert.equal(
    areNormalizedTextsCharEquivalent(
      normalizeForEvidenceMatch(relocatedBody),
      normalizeForEvidenceMatch(fullBody),
    ),
    true,
  );
  assert.equal(hasMatchingPrunedTombstone(tombstones, pruned.graph, relocatedBody, t0 + 5_000), true);

  const restored = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: relocatedBody,
    tombstones,
    nowMs: t0 + 5_000,
  });
  assert.equal(restored.changed, true);
  assert.equal(restored.fullyCovered, true);
  assert.deepEqual(new Set(restored.restoredNodeIds), new Set(['n3', 'g3']));
  assert.deepEqual(restored.pinnedPositions.n3, { x: 420, y: 260 });
  assert.equal(restored.collapsedNodeIds.has('n3'), true);
  const restoredN3 = restored.graph.nodes.find((n) => n.id === 'n3');
  assert.equal(restoredN3?.parent_id, 'n2');
  assert.equal(restoredN3?.evidence?.start, 0);
  assert.equal(restoredN3?.evidence?.end, s3.length);
  const restoredN1 = restored.graph.nodes.find((n) => n.id === 'n1');
  assert.equal(restoredN1?.evidence?.start, s3.length + 1);
  assert.ok(restored.graph.edges.some((e) => e.from === 'n2' && e.to === 'n3'));
  assert.ok(restored.graph.edges.some((e) => e.from === 'n3' && e.to === 'g3'));
  assert.equal(restored.remainingTombstones.length, 0);

  // 3) 若恢复 s3 的同时又写了新句子 s4：n3 照样复活，但 fullyCovered=false 以允许后端增量生成 s4
  const restoredPlusNew = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: `${fullBody}\n新增结论：同时引入 0.6B 零输出逐卡判别。`,
    tombstones,
    nowMs: t0 + 6_000,
  });
  assert.equal(restoredPlusNew.changed, true);
  assert.equal(restoredPlusNew.fullyCovered, false);
  assert.ok(restoredPlusNew.restoredNodeIds.includes('n3'));

  // 4) 超过 20 秒 TTL 自动过期不再复活
  const expired = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: fullBody,
    tombstones,
    nowMs: t0 + TOMBSTONE_TTL_MS + 1,
  });
  assert.equal(expired.changed, false);
  assert.equal(expired.remainingTombstones.length, 0);
});

test('clear-all tombstone restores inductive body nodes on Cmd+Z while keeping non-body nodes untouched', () => {
  const body = '核心问题：如何让本地写作更流畅？\n另外要注意断网回退体验。';
  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '本地写作流畅度',
        parent_id: null,
        evidence: { start: 0, end: 16, quote: '核心问题：如何让本地写作更流畅？' },
      },
      {
        id: 'n_ind',
        kind: 'fact',
        label: '需保障断网离线回退',
        parent_id: 'n1',
      },
      {
        id: 'n_ref',
        kind: 'source',
        label: '离线架构文档',
        parent_id: 'n1',
        origin: 'reference',
      },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n_ind', relation: '约束' },
      { id: 'e2', from: 'n1', to: 'n_ref', relation: '文献', edge_kind: 'reference_link' },
    ],
  };

  // 清空正文：仅移除 body 节点，保留文献源节点
  const cleared = pruneGraphForText(graph, '');
  assert.deepEqual(
    cleared.graph.nodes.map((n) => n.id),
    ['n_ref'],
  );
  assert.deepEqual(new Set(cleared.removedNodeIds), new Set(['n1', 'n_ind']));

  const t0 = 50_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: { n_ind: { x: 200, y: 180 } },
    prevCollapsed: new Set(),
    removedNodeIds: cleared.removedNodeIds,
    prevBody: body,
    clearAllBatch: true,
    nowMs: t0,
  });

  // Cmd+Z 恢复正文：带 quote 的 n1 与无 quote 归纳卡 n_ind 一并复活，且 fullyCovered=true
  const undone = restoreGraphFromTombstones({
    graph: cleared.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: body,
    tombstones,
    nowMs: t0 + 3_000,
  });
  assert.equal(undone.changed, true);
  assert.equal(undone.fullyCovered, true);
  assert.deepEqual(
    new Set(undone.graph.nodes.map((n) => n.id)),
    new Set(['n1', 'n_ind', 'n_ref']),
  );
  assert.deepEqual(undone.pinnedPositions.n_ind, { x: 200, y: 180 });
});
