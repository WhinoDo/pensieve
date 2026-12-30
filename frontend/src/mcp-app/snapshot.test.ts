import assert from 'node:assert/strict';
import test from 'node:test';
import { extractSnapshot, resolveSnapshotTransition } from './snapshot.ts';

test('V04: extractSnapshot supports GenerateCardsResponse / DivergeCardResponse nodes+edges and board_id/ckpt_id fallbacks', () => {
  const generated = extractSnapshot({
    ok: true,
    board_id: 'board_gen_1',
    persisted: true,
    ckpt_id: 'ckpt_99',
    nodes: [{ id: 'n1', kind: 'issue', label: '核心问题', parent_id: null }],
    edges: [],
  });
  assert.ok(generated);
  assert.equal(generated.board_id, 'board_gen_1');
  assert.equal(generated.checkpoint_id, 'ckpt_99');
  assert.equal(generated.ephemeral, undefined);
  assert.equal(generated.graph?.nodes.length, 1);
  assert.deepEqual(generated.graph?.edges, []);

  // 未持久化临时推演草图标记 ephemeral，防止覆盖当前打开的其它画板
  const ephemeral = extractSnapshot({
    ok: true,
    board_id: null,
    persisted: false,
    ckpt_id: null,
    nodes: [{ id: 'n_tmp', kind: 'fact', label: '临时卡', parent_id: null }],
    edges: [],
  });
  assert.ok(ephemeral);
  assert.equal(ephemeral.ephemeral, true);
  assert.equal(ephemeral.board_id, undefined);
  assert.equal(ephemeral.graph?.nodes.length, 1);
});

test('V04: extractSnapshot ignores upsert_board mode append/replace and prefers canonical graph when present', () => {
  const upsertedWithoutGraph = extractSnapshot({
    ok: true,
    created: true,
    mode: 'append',
    board: { board_id: 'board_B', title: '新画板 B', body: '正文 B' },
  });
  assert.ok(upsertedWithoutGraph);
  assert.equal(upsertedWithoutGraph.mode, undefined);
  assert.equal(upsertedWithoutGraph.board?.board_id, 'board_B');
  assert.equal(upsertedWithoutGraph.graph, undefined);

  const transition = resolveSnapshotTransition('board_A', upsertedWithoutGraph);
  assert.deepEqual(transition, { kind: 'switch_and_load', boardId: 'board_B' });

  // 若同一画板收到无 graph 的元数据更新，不清空当前画板
  assert.deepEqual(resolveSnapshotTransition('board_B', upsertedWithoutGraph), { kind: 'apply_resolved' });

  // 若切换画板且已携带 graph，直接应用新图谱
  const upsertedWithGraph = extractSnapshot({
    ok: true,
    mode: 'desktop',
    board: { board_id: 'board_C', title: '新画板 C' },
    graph: { nodes: [{ id: 'c1', kind: 'issue', label: 'C 节点', parent_id: null }], edges: [] },
    checkpoint_id: 'ckpt_c1',
  });
  assert.ok(upsertedWithGraph);
  assert.equal(upsertedWithGraph.mode, 'desktop');
  assert.equal(upsertedWithGraph.checkpoint_id, 'ckpt_c1');
  assert.deepEqual(resolveSnapshotTransition('board_A', upsertedWithGraph), { kind: 'apply_resolved' });
});

test('extractSnapshot strips legacy emoji icons and pictographic emojis while keeping math symbols', () => {
  const snap = extractSnapshot({
    ok: true,
    board: {
      board_id: 'board_legacy',
      title: '🛠️ [TEST-1] 复合Emoji · ∑ 压测',
    },
    boards: [
      {
        board_id: 'board_legacy',
        title: '🎨 旧版图标画板',
        node_count: 1,
      },
    ],
    graph: {
      nodes: [
        {
          id: 'n1',
          kind: 'formula',
          icon: '⚡',
          tag: '📌 显存预算',
          label: '🚀 前缀共享满足 ∑ M_i ≤ B',
          note: '📄 server/thinking_service.py:1270',
          ai_review: '⚖️ 隐含前提成立',
          parent_id: null,
        },
      ],
      edges: [],
    },
  });
  assert.ok(snap);
  assert.equal(snap.board?.title, '[TEST-1] 复合Emoji · ∑ 压测');
  assert.equal(snap.boards?.[0]?.title, '旧版图标画板');
  const node = snap.graph?.nodes[0];
  assert.ok(node);
  assert.equal(node.icon, undefined);
  assert.equal(node.tag, '显存预算');
  assert.equal(node.label, '前缀共享满足 ∑ M_i ≤ B');
  assert.equal(node.note, 'server/thinking_service.py:1270');
  assert.equal(node.ai_review, '隐含前提成立');
});

test('extractSnapshot preserves board content_version and revision_token for optimistic concurrent saves', () => {
  const snap = extractSnapshot({
    ok: true,
    mode: 'lite',
    board: {
      board_id: 'board-ag-1234567890ab',
      title: '并行伴随画板',
      content_version: 7,
      revision_token: '2026-12-28T15:00:00Z:v7:5',
    },
    graph: { nodes: [], edges: [] },
  });
  assert.ok(snap);
  assert.equal(snap.board?.content_version, 7);
  assert.equal(snap.board?.revision_token, '2026-12-28T15:00:00Z:v7:5');
});
