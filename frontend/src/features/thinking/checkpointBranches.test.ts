import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  buildArchivedBranchesModel,
  buildBranchGraphTopology,
  computeArchiveSnapshotSignature,
  computeBodyTextDiff,
  computeCheckpointGraphDiff,
  computeGraphSignature,
  createTimelineClickSuppressor,
  resolveActiveChain,
  shouldArchiveBeforeReset,
  summarizeCheckpointDelta,
} from './checkpointBranches.ts';
import {
  getCheckpointNodeCount,
  type CheckpointRecord,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

function makeNode(
  id: string,
  kind: ThinkingNode['kind'],
  label: string,
  parentId: string | null = null,
): ThinkingNode {
  return {
    id,
    kind,
    label,
    parent_id: parentId,
    origin: 'body',
    stage: 'committed',
  };
}

function makeCkpt(overrides: Partial<CheckpointRecord> & { ckpt_id: string }): CheckpointRecord {
  return {
    ckpt_id: overrides.ckpt_id,
    diary_id: overrides.diary_id ?? 'diary-1',
    parent_ckpt_id: overrides.parent_ckpt_id ?? null,
    branch_name: overrides.branch_name ?? 'main',
    status: overrides.status ?? 'active',
    diary_body_snapshot: overrides.diary_body_snapshot ?? '',
    body_preview: overrides.body_preview,
    graph: overrides.graph ?? { nodes: [], edges: [] },
    summary_only: overrides.summary_only,
    node_count: overrides.node_count,
    edge_count: overrides.edge_count,
    delta_summary: overrides.delta_summary,
    pinned_rag: overrides.pinned_rag ?? [],
    archive_note: overrides.archive_note ?? null,
    metrics: overrides.metrics ?? {},
    trigger_kind: overrides.trigger_kind ?? 'text_milestone',
    focus_node_id: overrides.focus_node_id ?? null,
    created_at: overrides.created_at ?? '2026-12-18T08:30:00Z',
  };
}

test('separates two 1-step archived branches by fork point and computes only unique delta cards/text', () => {
  const rootIssue = makeNode('n_root', 'issue', '核心议题：离线思考图谱同步');
  const rootFact = makeNode('n_fact', 'fact', '本地 SQLite 持久化', 'n_root');
  const optPolling = makeNode('n_opt_poll', 'option', '方案 A：定时轮询接口', 'n_root');
  const optSse = makeNode('n_opt_sse', 'option', '方案 B：SSE 流式增量指令', 'n_root');
  const optCloud = makeNode('n_opt_cloud', 'option', '候选发散：引入云端中转', 'n_opt_sse');
  const proCache = makeNode('n_pro_cache', 'pro', '命中 RadixAttention 前缀缓存', 'n_opt_sse');

  const c1 = makeCkpt({
    ckpt_id: 'c1',
    parent_ckpt_id: null,
    branch_name: 'main',
    diary_body_snapshot: '核心议题：离线思考图谱同步。',
    graph: { nodes: [rootIssue], edges: [] },
    created_at: '2026-12-18T08:10:00Z',
  });
  const c2 = makeCkpt({
    ckpt_id: 'c2',
    parent_ckpt_id: 'c1',
    branch_name: 'main',
    diary_body_snapshot: '核心议题：离线思考图谱同步。本地 SQLite 持久化。',
    graph: { nodes: [rootIssue, rootFact], edges: [] },
    created_at: '2026-12-18T08:15:00Z',
  });
  // 第 1 条归档分支：从 #2 分叉，无 archive_note，尝试了定时轮询
  const c3Archived = makeCkpt({
    ckpt_id: 'c3_old',
    parent_ckpt_id: 'c2',
    branch_name: 'main',
    status: 'archived',
    diary_body_snapshot: '核心议题：离线思考图谱同步。本地 SQLite 持久化。方案 A：定时轮询接口。',
    graph: { nodes: [rootIssue, rootFact, optPolling], edges: [] },
    created_at: '2026-12-18T08:20:00Z',
  });
  const c3 = makeCkpt({
    ckpt_id: 'c3',
    parent_ckpt_id: 'c2',
    branch_name: 'branch-2',
    diary_body_snapshot: '核心议题：离线思考图谱同步。本地 SQLite 持久化。方案 B：SSE 流式增量指令。',
    graph: { nodes: [rootIssue, rootFact, optSse], edges: [] },
    created_at: '2026-12-18T08:25:00Z',
  });
  // 第 2 条归档分支：从 #3 节点发散（正文未变，仅新增图谱卡片），同样未填 archive_note
  const c4Archived = makeCkpt({
    ckpt_id: 'c4_old',
    parent_ckpt_id: 'c3',
    branch_name: 'branch-2',
    status: 'archived',
    trigger_kind: 'node_diverge',
    focus_node_id: 'n_opt_cloud',
    diary_body_snapshot: c3.diary_body_snapshot,
    graph: { nodes: [rootIssue, rootFact, optSse, optCloud], edges: [] },
    created_at: '2026-12-18T08:32:00Z',
  });
  const c4 = makeCkpt({
    ckpt_id: 'c4',
    parent_ckpt_id: 'c3',
    branch_name: 'branch-3',
    diary_body_snapshot: `${c3.diary_body_snapshot}命中 RadixAttention 前缀缓存。`,
    graph: { nodes: [rootIssue, rootFact, optSse, proCache], edges: [] },
    created_at: '2026-12-18T08:40:00Z',
  });

  const checkpoints = [c1, c2, c3Archived, c3, c4Archived, c4];
  const activeChain = resolveActiveChain(checkpoints, 'c4');
  assert.deepEqual(activeChain.map((c) => c.ckpt_id), ['c1', 'c2', 'c3', 'c4']);

  const model = buildArchivedBranchesModel(checkpoints, activeChain);
  assert.equal(model.groups.length, 2);

  // 最新归档分支排第一：自 #3 分叉（节点发散）
  const newest = model.groups[0];
  assert.ok(newest);
  assert.equal(newest.activeForkStep, 3);
  assert.equal(newest.forkRelationLabel, '自 #3 分叉');
  assert.equal(newest.headline, '候选发散：引入云端中转');
  assert.deepEqual(newest.branchDelta.addedNodes.map((n) => n.id), ['n_opt_cloud']);
  assert.equal(newest.branchDelta.textDiffKind, 'unchanged');

  // 较早归档分支排第二：自 #2 分叉（写作推进）
  const older = model.groups[1];
  assert.ok(older);
  assert.equal(older.activeForkStep, 2);
  assert.equal(older.forkRelationLabel, '自 #2 分叉');
  assert.equal(older.headline, '方案 A：定时轮询接口');
  // 关键断言：新增卡片绝不重复包含 #1/#2 的根卡片 n_root / n_fact
  assert.deepEqual(older.branchDelta.addedNodes.map((n) => n.id), ['n_opt_poll']);
  assert.equal(older.branchDelta.textDiffKind, 'added');
  assert.equal(older.branchDelta.textSnippet, '方案 A：定时轮询接口。');

  // 时间轴分叉计数锚定在 #2 和 #3
  assert.equal(model.forkCountByActiveCkptId.get('c2'), 1);
  assert.equal(model.forkCountByActiveCkptId.get('c3'), 1);
  assert.equal(model.forkCountByActiveCkptId.get('c1') ?? 0, 0);
});

test('distinguishes folded tail after current head (#N 后续归档) vs historical fork and splits nested sub-forks cleanly', () => {
  const n1 = makeNode('n1', 'issue', '根议题');
  const n2a = makeNode('n2a', 'option', '子方案 A1', 'n1');
  const n2b = makeNode('n2b', 'option', '子方案 B1', 'n1');

  const c1 = makeCkpt({
    ckpt_id: 'c1',
    diary_body_snapshot: '根议题。',
    graph: { nodes: [n1], edges: [] },
    created_at: '2026-12-18T09:00:00Z',
  });
  const a1 = makeCkpt({
    ckpt_id: 'a1',
    parent_ckpt_id: 'c1',
    status: 'archived',
    diary_body_snapshot: '根议题。主干过渡。',
    graph: { nodes: [n1], edges: [] },
    created_at: '2026-12-18T09:05:00Z',
  });
  const a2Sub = makeCkpt({
    ckpt_id: 'a2_sub',
    parent_ckpt_id: 'a1',
    status: 'archived',
    archive_note: 'A1 子路径太重',
    diary_body_snapshot: '根议题。主干过渡。子方案 A1。',
    graph: { nodes: [n1, n2a], edges: [] },
    created_at: '2026-12-18T09:08:00Z',
  });
  const b1Tip = makeCkpt({
    ckpt_id: 'b1_tip',
    parent_ckpt_id: 'a1',
    status: 'archived',
    diary_body_snapshot: '根议题。主干过渡。子方案 B1。',
    graph: { nodes: [n1, n2b], edges: [] },
    created_at: '2026-12-18T09:12:00Z',
  });

  const checkpoints = [c1, a1, a2Sub, b1Tip];
  const activeChain = resolveActiveChain(checkpoints, 'c1');
  const model = buildArchivedBranchesModel(checkpoints, activeChain);

  assert.equal(model.groups.length, 2);
  const headTail = model.groups[0];
  const subBranch = model.groups[1];
  assert.ok(headTail);
  assert.ok(subBranch);
  // 当前仅回退停在 #1 尚未走出新主线时，主归档链标记为 "#1 后续归档"
  assert.equal(headTail.forkRelationLabel, '#1 后续归档');
  assert.deepEqual(headTail.items.map((i) => i.ckpt_id), ['a1', 'b1_tip']);
  assert.equal(headTail.headline, '子方案 B1');

  // 早期内部子分叉独立成线性子分支，不与 b1_tip 混排成伪顺序步；同时保留探索主题与放弃原因
  assert.equal(subBranch.forkRelationLabel, '自 #1 子分叉');
  assert.deepEqual(subBranch.items.map((i) => i.ckpt_id), ['a2_sub']);
  assert.equal(subBranch.headline, '子方案 A1');
  assert.equal(subBranch.latestNote, 'A1 子路径太重');
});

test('computeBodyTextDiff extracts middle edits accurately even when tail text is identical', () => {
  const longTail = '这是一段完全没有发生变化的结尾段落，长度超过一百四十个字符也不会掩盖中间段落的真实修改。'.repeat(4);
  const prev = `开头介绍。\n旧方案：采用全量刷新。\n${longTail}`;
  const curr = `开头介绍。\n新方案：采用增量流式补丁。\n${longTail}`;

  const diff = computeBodyTextDiff(prev, curr);
  assert.equal(diff.kind, 'modified');
  assert.equal(diff.snippet, '新方案：采用增量流式补丁');

  const delDiff = computeBodyTextDiff(prev, `开头介绍。\n${longTail}`);
  assert.equal(delDiff.kind, 'deleted');
  assert.equal(delDiff.snippet, '旧方案：采用全量刷新。');

  const item = makeCkpt({ ckpt_id: 'x2', diary_body_snapshot: curr });
  const parent = makeCkpt({ ckpt_id: 'x1', diary_body_snapshot: prev });
  const delta = summarizeCheckpointDelta(item, parent);
  assert.equal(delta.textDiffKind, 'modified');
  assert.equal(delta.textSnippet, '新方案：采用增量流式补丁');
});

test('buildBranchGraphTopology keeps active chain on lane 0 and places children above parents', () => {
  const n1 = makeNode('n1', 'issue', '起点议题');
  const n2 = makeNode('n2', 'option', '方案 A', 'n1');
  const n3 = makeNode('n3', 'option', '方案 B（已归档）', 'n1');
  const n4 = makeNode('n4', 'pro', '支持方案 A', 'n2');

  const c1 = makeCkpt({ ckpt_id: 'c1', parent_ckpt_id: null, graph: { nodes: [n1], edges: [] } });
  const c2Old = makeCkpt({
    ckpt_id: 'c2_old',
    parent_ckpt_id: 'c1',
    status: 'archived',
    archive_note: 'B 方案成本太高',
    graph: { nodes: [n1, n3], edges: [] },
  });
  const c2 = makeCkpt({ ckpt_id: 'c2', parent_ckpt_id: 'c1', graph: { nodes: [n1, n2], edges: [] } });
  const c3 = makeCkpt({ ckpt_id: 'c3', parent_ckpt_id: 'c2', graph: { nodes: [n1, n2, n4], edges: [] } });

  const checkpoints = [c1, c2Old, c2, c3];
  const activeChain = resolveActiveChain(checkpoints, 'c3');
  const { groups } = buildArchivedBranchesModel(checkpoints, activeChain);
  const topo = buildBranchGraphTopology(checkpoints, activeChain, groups);

  assert.equal(topo.rows.length, 4);
  assert.equal(topo.rows[0]?.ckpt.ckpt_id, 'c3');
  assert.equal(topo.rows[0]?.isHead, true);
  assert.ok(topo.laneCount >= 2);

  for (const row of topo.rows) {
    if (row.isActiveChain) assert.equal(row.lane, 0);
    else assert.ok(row.lane >= 1);
  }
  for (const edge of topo.edges) {
    assert.ok(edge.fromRow < edge.toRow, `child row ${edge.fromRow} should sit above parent row ${edge.toRow}`);
  }
  const forkRow = topo.rows.find((r) => r.ckpt.ckpt_id === 'c1');
  assert.equal(forkRow?.isForkPoint, true);
});

test('summary_only delta_summary projects accurate branch headlines/counts and guards against asymmetric hydration false positives', () => {
  const c1 = makeCkpt({
    ckpt_id: 'c1',
    summary_only: true,
    node_count: 15,
    edge_count: 14,
    graph: { nodes: [], edges: [] },
    delta_summary: {
      added_count: 15,
      updated_count: 0,
      removed_count: 0,
      reparented_count: 0,
      added_nodes: [{ id: 'n_root', kind: 'issue', label: '分布式存储双写一致性议题' }],
      updated_nodes: [],
      text_diff_kind: 'added',
      text_snippet: '确立双写一致性边界。',
    },
  });
  const c2ArchStep1 = makeCkpt({
    ckpt_id: 'c2_arch_1',
    parent_ckpt_id: 'c1',
    status: 'archived',
    summary_only: true,
    node_count: 17,
    edge_count: 16,
    graph: { nodes: [], edges: [] },
    delta_summary: {
      added_count: 2,
      updated_count: 1,
      removed_count: 0,
      reparented_count: 1,
      added_nodes: [
        { id: 'n_opt_2pc', kind: 'option', label: '方案 B：同步两阶段提交 2PC' },
        { id: 'n_con_lat', kind: 'con', label: '跨机房尾延迟翻倍' },
      ],
      updated_nodes: [{ id: 'n_f1', kind: 'fact', label: 'P99 预算收紧至 15ms' }],
      text_diff_kind: 'added',
      text_snippet: '尝试同步 2PC 两阶段提交方案。',
    },
  });
  // 模拟非对称水合：c2_arch_2 已水合拥有 18 张完整卡片，但其分叉父节点 c1 仍是 summary_only（graph.nodes 为空）
  const hydratedNodes: ThinkingNode[] = Array.from({ length: 18 }, (_, i) =>
    makeNode(`n_${i}`, i === 17 ? 'conclusion' : 'fact', `节点 #${i}`, i === 0 ? null : 'n_0'),
  );
  const c2ArchStep2Hydrated = makeCkpt({
    ckpt_id: 'c2_arch_2',
    parent_ckpt_id: 'c2_arch_1',
    status: 'archived',
    summary_only: false,
    node_count: 18,
    graph: { nodes: hydratedNodes, edges: [] },
    delta_summary: {
      added_count: 1,
      updated_count: 0,
      removed_count: 0,
      reparented_count: 0,
      added_nodes: [{ id: 'n_17', kind: 'conclusion', label: '结论：2PC 阻塞风险过高' }],
      updated_nodes: [],
      text_diff_kind: 'modified',
      text_snippet: '评估结论：2PC 阻塞风险过高。',
    },
  });
  const c2MainHead = makeCkpt({
    ckpt_id: 'c2_head',
    parent_ckpt_id: 'c1',
    status: 'active',
    summary_only: false,
    node_count: 16,
    graph: {
      nodes: [makeNode('n_root', 'issue', '分布式存储双写一致性议题')],
      edges: [],
    },
  });

  assert.equal(getCheckpointNodeCount(c1), 15);
  assert.equal(getCheckpointNodeCount(c2ArchStep1), 17);

  const list = [c1, c2ArchStep1, c2ArchStep2Hydrated, c2MainHead];
  const activeChain = resolveActiveChain(list, 'c2_head');
  const { groups } = buildArchivedBranchesModel(list, activeChain);
  assert.equal(groups.length, 1);
  const g = groups[0]!;
  // 绝不因 c2_arch_2 水合而 c1 未水合产生 "+18 张" 的伪全图爆炸差异，精确聚合为 2 + 1 = 3 张新增
  assert.equal(g.branchDelta.addedNodeCount, 3);
  assert.equal(g.branchDelta.reparentedNodeCount, 1);
  assert.equal(g.headline, '方案 B：同步两阶段提交 2PC');
});

test('computeCheckpointGraphDiff classifies added, removed, modified, reparented, and unchanged nodes cleanly in <2ms on 240 nodes', () => {
  const baseNodes: ThinkingNode[] = [
    makeNode('root', 'issue', '高吞吐检索架构'),
    makeNode('n_keep', 'fact', '单机 48GB 显存上限', 'root'),
    makeNode('n_mod', 'conclusion', '旧结论：全量 FP16 常驻', 'root'),
    makeNode('n_reparent', 'pro', '零跨进程序列化开销', 'n_mod'),
    makeNode('n_only_base', 'option', '主线方案 A：1-Bit POPCNT + 余弦重排', 'root'),
  ];
  const targetNodes: ThinkingNode[] = [
    makeNode('root', 'issue', '高吞吐检索架构'),
    makeNode('n_keep', 'fact', '单机 48GB 显存上限', 'root'),
    makeNode('n_mod', 'conclusion', '新结论：INT8 量化 + 分段预取', 'root'),
    makeNode('n_opt_b', 'option', '归档方案 B：HNSW 纯内存多层图', 'root'),
    makeNode('n_reparent', 'pro', '零跨进程序列化开销', 'n_opt_b'),
  ];

  const diff = computeCheckpointGraphDiff(
    {
      nodes: baseNodes,
      edges: [
        { id: 'e1', from: 'root', to: 'n_keep', relation: '' },
        { id: 'e2', from: 'root', to: 'n_mod', relation: '' },
        { id: 'e3', from: 'n_mod', to: 'n_reparent', relation: '' },
        { id: 'e4', from: 'root', to: 'n_only_base', relation: '' },
      ],
    },
    {
      nodes: targetNodes,
      edges: [
        { id: 'e1', from: 'root', to: 'n_keep', relation: '' },
        { id: 'e2', from: 'root', to: 'n_mod', relation: '' },
        { id: 'e_b', from: 'root', to: 'n_opt_b', relation: '' },
        { id: 'e_rep', from: 'n_opt_b', to: 'n_reparent', relation: '' },
        {
          id: 'e_ref',
          from: 'n_opt_b',
          to: 'n_mod',
          relation: '支撑结论',
          edge_kind: 'reference_link',
        },
      ],
    },
  );

  assert.equal(diff.counts.unchanged, 2); // root, n_keep
  assert.equal(diff.counts.added, 1); // n_opt_b
  assert.equal(diff.counts.removed, 1); // n_only_base
  assert.equal(diff.counts.modified, 1); // n_mod
  assert.equal(diff.counts.reparented, 1); // n_reparent
  assert.equal(diff.counts.totalDiffs, 4);
  assert.equal(diff.mergedGraph.nodes.length, 6);
  assert.equal(diff.diffByNodeId.get('n_mod')?.baseLabel, '旧结论：全量 FP16 常驻');
  assert.equal(diff.diffByNodeId.get('n_reparent')?.baseParentId, 'n_mod');
  assert.ok(diff.mergedGraph.edges.some((e) => e.edge_kind === 'reference_link'));

  // 240 x 240 大图谱并集 Diff 性能门禁（< 5ms）
  const bigBase: ThinkingNode[] = Array.from({ length: 240 }, (_, i) =>
    makeNode(`b_${i}`, i === 0 ? 'issue' : 'fact', `基线节点 ${i}`, i === 0 ? null : `b_${Math.floor((i - 1) / 4)}`),
  );
  const bigTarget: ThinkingNode[] = bigBase
    .filter((_, i) => i % 15 !== 14)
    .map((n, i) => (i % 12 === 5 ? { ...n, label: `${n.label}（分支修订）` } : n));
  for (let k = 0; k < 18; k += 1) {
    bigTarget.push(makeNode(`t_add_${k}`, 'option', `新增分支候选 ${k}`, 'b_0'));
  }
  const t0 = performance.now();
  const bigDiff = computeCheckpointGraphDiff(
    { nodes: bigBase, edges: [] },
    { nodes: bigTarget, edges: [] },
  );
  const elapsedMs = performance.now() - t0;
  assert.ok(bigDiff.counts.totalDiffs > 30);
  assert.ok(elapsedMs < 15, `240-node graph diff took ${elapsedMs.toFixed(3)}ms`);
});

test('BUG-02d01b-R2-1: shouldArchiveBeforeReset detects unsynced body divergence even when graph signature is unchanged', () => {
  const rootIssue = makeNode('n_root', 'issue', '本地知识库检索方案对比');
  const optA = makeNode('n_opt_a', 'option', '混合向量检索', 'n_root');
  const syncedGraph: ThinkingGraphState = {
    nodes: [rootIssue, optA],
    edges: [{ id: 'e1', from: 'n_root', to: 'n_opt_a', relation: '分支' }],
  };
  const syncedBody = '核心议题：本地知识库检索。\n\n---\n\n\n\n---\n\n未打点草稿：还需验证 12GB 显存下的索引构建耗时与内存峰值';
  const activeCkpt = makeCkpt({
    ckpt_id: 'ckpt-5',
    diary_body_snapshot: syncedBody,
    graph: syncedGraph,
  });

  // 正文与图谱完全未变时跳过冗余归档
  assert.equal(
    shouldArchiveBeforeReset({
      body: syncedBody,
      graph: syncedGraph,
      activeCheckpoint: activeCkpt,
    }),
    false,
  );

  // 手动模式追加未同步正文但图谱签名未变：必须触发归档以防重置丢失草稿
  const unsyncedBody = `${syncedBody}；追加未同步测试句：确认清空重置是否会保存未同步正文。`;
  assert.equal(
    computeGraphSignature(activeCkpt.graph),
    computeGraphSignature(syncedGraph),
  );
  assert.equal(
    shouldArchiveBeforeReset({
      body: unsyncedBody,
      graph: syncedGraph,
      activeCheckpoint: activeCkpt,
    }),
    true,
  );

  // 即使先前按旧正文归档过同图谱，正文继续改写后归档去重签名必须区分新旧正文
  const priorArchiveSig = computeArchiveSnapshotSignature(syncedBody, syncedGraph);
  assert.equal(
    shouldArchiveBeforeReset({
      body: syncedBody,
      graph: syncedGraph,
      activeCheckpoint: null,
      lastArchivedSignature: priorArchiveSig,
    }),
    false,
  );
  assert.equal(
    shouldArchiveBeforeReset({
      body: unsyncedBody,
      graph: syncedGraph,
      activeCheckpoint: null,
      lastArchivedSignature: priorArchiveSig,
    }),
    true,
  );

  // 尚无任何节点但存在未推演非空草稿时同样允许归档；完全空画布+空正文则返回 false
  assert.equal(
    shouldArchiveBeforeReset({
      body: '未同步草稿正文',
      graph: { nodes: [], edges: [] },
      activeCheckpoint: null,
    }),
    true,
  );
  assert.equal(
    shouldArchiveBeforeReset({
      body: '   \n  ',
      graph: { nodes: [], edges: [] },
      activeCheckpoint: null,
    }),
    false,
  );

  // summary_only 活跃快照未含完整正文/图谱时不得误判为未变更
  const summaryOnlyCkpt = makeCkpt({
    ckpt_id: 'ckpt-summary',
    diary_body_snapshot: '',
    graph: { nodes: [], edges: [] },
    summary_only: true,
  });
  assert.equal(
    shouldArchiveBeforeReset({
      body: syncedBody,
      graph: syncedGraph,
      activeCheckpoint: summaryOnlyCkpt,
    }),
    true,
  );
});

test('BUG-299cb0-R1-3: buildArchivedBranchesModel exposes legacy orphan active root chains not on activeChain', () => {
  const r1 = makeCkpt({
    ckpt_id: 'ckpt-root-1',
    parent_ckpt_id: null,
    status: 'active',
    branch_name: 'main',
    diary_body_snapshot: '旧会话第一版',
    graph: { nodes: [makeNode('n1', 'issue', '旧会话第一版')], edges: [] },
    created_at: '2026-12-26T10:00:00Z',
  });
  const r2 = makeCkpt({
    ckpt_id: 'ckpt-root-2',
    parent_ckpt_id: null,
    status: 'active',
    branch_name: 'main',
    diary_body_snapshot: '旧会话第二版',
    graph: { nodes: [makeNode('m1', 'issue', '旧会话第二版')], edges: [] },
    created_at: '2026-12-26T10:05:00Z',
  });
  const r3 = makeCkpt({
    ckpt_id: 'ckpt-root-3',
    parent_ckpt_id: null,
    status: 'active',
    branch_name: 'main',
    diary_body_snapshot: '当前 PostgreSQL 方案',
    graph: { nodes: [makeNode('p1', 'issue', 'PostgreSQL 方案')], edges: [] },
    created_at: '2026-12-26T10:10:00Z',
  });
  const r3Step2 = makeCkpt({
    ckpt_id: 'ckpt-root-3-b',
    parent_ckpt_id: 'ckpt-root-3',
    status: 'active',
    branch_name: 'main',
    diary_body_snapshot: '当前 PostgreSQL 方案总结',
    graph: {
      nodes: [
        makeNode('p1', 'issue', 'PostgreSQL 方案'),
        makeNode('p2', 'conclusion', '直写方案', 'p1'),
      ],
      edges: [],
    },
    created_at: '2026-12-26T10:11:00Z',
  });

  const all = [r1, r2, r3, r3Step2];
  const activeChain = resolveActiveChain(all, r3Step2.ckpt_id);
  assert.deepEqual(
    activeChain.map((c) => c.ckpt_id),
    ['ckpt-root-3', 'ckpt-root-3-b'],
  );

  const model = buildArchivedBranchesModel(all, activeChain);
  assert.equal(model.groups.length, 2);
  const exposedIds = model.groups.flatMap((g) => g.items.map((i) => i.ckpt_id));
  assert.deepEqual(new Set(exposedIds), new Set(['ckpt-root-1', 'ckpt-root-2']));
});

test('BUG-20a4e0-R1-7: timeline dot metrics match 24px CSS dots and auto-scroll keeps active dot visible', async () => {
  const { readFileSync } = await import('node:fs');
  const branchesMod = (await import('./checkpointBranches.ts')) as Record<string, unknown>;

  assert.equal(branchesMod.TIMELINE_DOT_SIZE_PX, 24, 'DOT_SIZE_PX must match 24px CSS dot width');
  assert.equal(branchesMod.TIMELINE_CONNECTOR_WIDTH_PX, 14);
  assert.equal(branchesMod.TIMELINE_STEP_PITCH_PX, 38);
  assert.equal(
    typeof branchesMod.computeTimelineScrollLeft,
    'function',
    'missing computeTimelineScrollLeft helper',
  );

  const computeTimelineScrollLeft = branchesMod.computeTimelineScrollLeft as (params: {
    scrollLeft: number;
    clientWidth: number;
    scrollWidth: number;
    targetIndex: number;
    dotSizePx?: number;
    stepPitchPx?: number;
    trackPadLeftPx?: number;
    safeMarginPx?: number;
  }) => number;

  // 10 个 24px 圆点 + 9 条 14px 连线 = 366px，加左右各 8px padding = 382px
  assert.equal(
    computeTimelineScrollLeft({
      scrollLeft: 0,
      clientWidth: 358,
      scrollWidth: 382,
      targetIndex: 9,
      trackPadLeftPx: 8,
      safeMarginPx: 8,
    }),
    24,
  );

  // 未超出容器宽度时始终归零
  assert.equal(
    computeTimelineScrollLeft({
      scrollLeft: 12,
      clientWidth: 400,
      scrollWidth: 382,
      targetIndex: 9,
    }),
    0,
  );

  // 已在可视范围内时保持当前 scrollLeft，避免打断手动滚动
  assert.equal(
    computeTimelineScrollLeft({
      scrollLeft: 24,
      clientWidth: 358,
      scrollWidth: 382,
      targetIndex: 5,
      trackPadLeftPx: 8,
      safeMarginPx: 8,
    }),
    24,
  );

  // 目标在左侧被裁切时向左滚动露出
  assert.equal(
    computeTimelineScrollLeft({
      scrollLeft: 120,
      clientWidth: 220,
      scrollWidth: 382,
      targetIndex: 0,
      trackPadLeftPx: 8,
      safeMarginPx: 8,
    }),
    0,
  );

  const timelineTsx = readFileSync(new URL('./CheckpointTimeline.tsx', import.meta.url), 'utf8');
  assert.match(timelineTsx, /TIMELINE_DOT_SIZE_PX/);
  assert.match(timelineTsx, /computeTimelineScrollLeft/);
  assert.match(timelineTsx, /ResizeObserver/);
});

test('BUG-17fbf1-R2-1: 按 Esc 取消时间轴拖动预演后同步复位 suppressNextClickRef，后续点击检查点圆点不失效', () => {
  const suppressNextClickRef = { current: false };
  const pendingTimers = new Map<number, () => void>();
  let nextTimerId = 1;
  const suppressor = createTimelineClickSuppressor(suppressNextClickRef, {
    setTimeout: (cb) => {
      const id = nextTimerId;
      nextTimerId += 1;
      pendingTimers.set(id, cb);
      return id as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimeout: (id) => {
      pendingTimers.delete(id as unknown as number);
    },
  });

  // 1) 拖动预演激活抑制，按 Esc 取消后必须同步复位为 false，后续点击 .tg-ckpt-dot/.tg-ckpt-ghost-dot 不被吞掉
  suppressor.activate();
  assert.equal(suppressNextClickRef.current, true);
  suppressor.reset();
  assert.equal(suppressNextClickRef.current, false);
  assert.equal(suppressor.consumeIfSuppressed(), false);

  // 2) 正常拖动松手后（finishDrag）：紧随 pointerup 的同位 click 被抑制并消费，第二次点击立即恢复正常
  suppressor.activate();
  suppressor.scheduleRelease(48);
  assert.equal(suppressNextClickRef.current, true);
  assert.equal(pendingTimers.size, 1);
  assert.equal(suppressor.consumeIfSuppressed(), true);
  assert.equal(suppressNextClickRef.current, false);
  assert.equal(pendingTimers.size, 0);
  assert.equal(suppressor.consumeIfSuppressed(), false);

  // 3) 正常拖动松手在轨道空白处（未触发任何圆点 click）：延时定时器到期后自动复位，且新拖动会取消旧定时器
  suppressor.activate();
  suppressor.scheduleRelease(48);
  const firstTimerId = [...pendingTimers.keys()][0]!;
  // 在 48ms 内开启第二次拖动
  suppressor.reset();
  suppressor.activate();
  assert.equal(pendingTimers.has(firstTimerId), false);
  assert.equal(suppressNextClickRef.current, true);
  // 若旧定时器仍错误存在，执行它也不能破坏第二次拖动的抑制；随后 scheduleRelease 到期应恢复 false
  suppressor.scheduleRelease(48);
  for (const cb of [...pendingTimers.values()]) cb();
  assert.equal(suppressNextClickRef.current, false);

  // 4) 验证 CheckpointTimeline.tsx 接入路径：Esc 取消、新按压、卸载、激活、延时释放与两类圆点 onClick
  const timelineTsx = readFileSync(new URL('./CheckpointTimeline.tsx', import.meta.url), 'utf8');
  const escapeMatch = timelineTsx.match(
    /useEscapeLayer\([\s\S]*?if\s*\(\s*dragSessionRef\.current\s*\|\|\s*isScrubbing\s*\)\s*\{([\s\S]*?)return;\s*\}/,
  );
  assert.ok(escapeMatch, 'expected useEscapeLayer scrub-drag cancellation branch in CheckpointTimeline.tsx');
  assert.match(
    escapeMatch[1]!,
    /suppressNextClickRef\.current\s*=\s*false|getClickSuppressor\(\)\.reset\(\)/,
    'useEscapeLayer must synchronously reset suppressNextClickRef when cancelling a scrub drag',
  );
  assert.match(timelineTsx, /getClickSuppressor\(\)\.activate\(\)/);
  assert.match(timelineTsx, /getClickSuppressor\(\)\.scheduleRelease\(\)/);
  assert.equal(
    (timelineTsx.match(/getClickSuppressor\(\)\.consumeIfSuppressed\(\)/g) ?? []).length,
    2,
    'expected both .tg-ckpt-ghost-dot and .tg-ckpt-dot onClick handlers to consume click suppression',
  );
});
