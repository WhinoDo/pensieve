import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildArchivedBranchesModel,
  buildBranchGraphTopology,
  computeBodyTextDiff,
  resolveActiveChain,
  summarizeCheckpointDelta,
} from './checkpointBranches.ts';
import type { CheckpointRecord, ThinkingNode } from './types.ts';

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
    graph: overrides.graph ?? { nodes: [], edges: [] },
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
