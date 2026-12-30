import assert from 'node:assert/strict';
import test from 'node:test';
import type { ThinkingGraphState } from '../features/thinking/types.ts';
import type { BoardSummaryItem } from './snapshot.ts';
import {
  computeBoardSummarySignature,
  detectExternalBoardUpdate,
  projectPartialStreamingGraph,
} from './streamingOps.ts';

const SAMPLE_BASE_GRAPH: ThinkingGraphState = {
  nodes: [
    {
      id: 'root',
      kind: 'issue',
      label: '既有核心议题',
      parent_id: null,
      origin: 'node_input',
      stage: 'committed',
    },
    {
      id: 'child_a',
      kind: 'option',
      label: '既有方案 A',
      parent_id: 'root',
      origin: 'node_input',
      stage: 'committed',
    },
  ],
  edges: [
    {
      id: 'e_root_child_a',
      from: 'root',
      to: 'child_a',
      relation: '展开',
      edge_kind: 'tree',
    },
  ],
};

test('projectPartialStreamingGraph returns null for read-only open_board calls without mutation fields', () => {
  assert.equal(
    projectPartialStreamingGraph({
      baseGraph: SAMPLE_BASE_GRAPH,
      baseBoardId: 'board-1',
      baseTitle: '原画板',
      rawArgs: {},
    }),
    null,
  );
  assert.equal(
    projectPartialStreamingGraph({
      baseGraph: SAMPLE_BASE_GRAPH,
      baseBoardId: 'board-1',
      baseTitle: '原画板',
      rawArgs: { board_id: 'board-1', workspace_root: '/repo' },
    }),
    null,
  );
});

test('projectPartialStreamingGraph progressively renders healed partial ops for a new board and skips empty trailing ghosts', () => {
  const projected = projectPartialStreamingGraph({
    baseGraph: SAMPLE_BASE_GRAPH,
    baseBoardId: 'board-old',
    baseTitle: '旧画板',
    rawArgs: {
      title: '流式新建排查画板',
      ops: [
        {
          op: 'upsert_node',
          id: 'n_issue',
          kind: 'issue',
          tag: '核心卡点',
          label: '为什么每次改卡都弹 MCP 审批？',
          parent_id: null,
        },
        // 模拟 LLM 正在吐第二个节点：kind 还在半截 "conc"，label 已经吐了一半，op 在末尾还没吐完
        {
          id: 'n_concl',
          kind: 'conc',
          label: '收敛到单一 aux_pane 工具并声明',
          parent_id: 'n_issue',
          op: 'upsert_n',
        },
        // 模拟末尾第 3 个元素只刚吐出 id，还没有 label，必须跳过不渲染空白幽灵卡
        {
          op: 'upsert_node',
          id: 'n_ghost_incomplete',
        },
      ],
    },
  });

  assert.ok(projected);
  assert.equal(projected.title, '流式新建排查画板');
  assert.equal(projected.targetBoardId, null);
  // 未传 board_id 视为新建画板，不应混入旧画板节点
  assert.deepEqual(
    projected.graph.nodes.map((n) => n.id),
    ['n_issue', 'n_concl'],
  );
  assert.equal(projected.graph.nodes[1]?.kind, 'fact');
  assert.equal(projected.activeStreamingNodeId, 'n_concl');
  assert.equal(projected.graph.edges.length, 1);
  assert.equal(projected.graph.edges[0]?.from, 'n_issue');
  assert.equal(projected.graph.edges[0]?.to, 'n_concl');
});

test('projectPartialStreamingGraph incrementally extends current board when board_id matches and supports deferred edges + remove_node', () => {
  const projected = projectPartialStreamingGraph({
    baseGraph: SAMPLE_BASE_GRAPH,
    baseBoardId: 'board-1',
    baseTitle: '原画板',
    rawArgs: {
      board_id: 'board-1',
      ops: [
        // 先写引用边，后写目标节点：延迟边解析应在节点出现后自动连线
        {
          op: 'upsert_edge',
          id: 'e_ref',
          from: 'child_a',
          to: 'formula_1',
          relation: '复杂度支撑',
          edge_kind: 'reference_link',
        },
        {
          op: 'upsert_node',
          id: 'formula_1',
          kind: 'formula',
          parent_id: 'root',
          latex: 'T(N) = O(N)',
        },
      ],
    },
  });

  assert.ok(projected);
  assert.equal(projected.title, '原画板');
  assert.deepEqual(
    projected.graph.nodes.map((n) => n.id),
    ['root', 'child_a', 'formula_1'],
  );
  assert.equal(
    projected.graph.edges.some((e) => e.id === 'e_ref' && e.edge_kind === 'reference_link'),
    true,
  );

  // 测试删除中间节点并将子节点提升到祖父节点
  const afterRemove = projectPartialStreamingGraph({
    baseGraph: projected.graph,
    baseBoardId: 'board-1',
    baseTitle: '原画板',
    rawArgs: {
      board_id: 'board-1',
      ops: [{ op: 'remove_node', id: 'child_a' }],
    },
  });
  assert.ok(afterRemove);
  assert.deepEqual(
    afterRemove.graph.nodes.map((n) => n.id),
    ['root', 'formula_1'],
  );
  assert.equal(
    afterRemove.graph.edges.some((e) => e.from === 'child_a' || e.to === 'child_a'),
    false,
  );
});

test('detectExternalBoardUpdate detects active board mutations and brand-new top boards without false positives', () => {
  const b1: BoardSummaryItem = {
    board_id: 'b1',
    title: '画板 1',
    node_count: 3,
    updated_at: '2026-12-26T10:00:00Z',
    revision_token: '2026-12-26T10:00:00Z:v1:3',
  };
  const b2: BoardSummaryItem = {
    board_id: 'b2',
    title: '画板 2',
    node_count: 2,
    updated_at: '2026-12-26T09:00:00Z',
    revision_token: '2026-12-26T09:00:00Z:v1:2',
  };
  const sigMap = new Map<string, string>([
    [b1.board_id, computeBoardSummarySignature(b1)],
    [b2.board_id, computeBoardSummarySignature(b2)],
  ]);

  // 无变化时不触发任何刷新
  assert.deepEqual(
    detectExternalBoardUpdate({
      activeBoardId: 'b1',
      knownSignatures: sigMap,
      knownTopBoardId: 'b1',
      isBaselineInitialized: true,
      boards: [b1, b2],
    }),
    { action: 'none' },
  );

  // 当前活跃画板在同一秒内被 push_cards 更新了 content_version
  const b1Updated: BoardSummaryItem = {
    ...b1,
    node_count: 5,
    revision_token: '2026-12-26T10:00:00Z:v2:5',
  };
  assert.deepEqual(
    detectExternalBoardUpdate({
      activeBoardId: 'b1',
      knownSignatures: sigMap,
      knownTopBoardId: 'b1',
      isBaselineInitialized: true,
      boards: [b1Updated, b2],
    }),
    { action: 'reload_active_board', boardId: 'b1' },
  );

  // 外部新建了一张榜首画板 b3
  const b3New: BoardSummaryItem = {
    board_id: 'b3',
    title: '新排障画板',
    node_count: 4,
    updated_at: '2026-12-26T10:05:00Z',
    revision_token: '2026-12-26T10:05:00Z:v1:4',
  };
  assert.deepEqual(
    detectExternalBoardUpdate({
      activeBoardId: 'b1',
      knownSignatures: sigMap,
      knownTopBoardId: 'b1',
      isBaselineInitialized: true,
      boards: [b3New, b1, b2],
    }),
    { action: 'switch_to_board', boardId: 'b3' },
  );

  // 会话画板钉选后：另一个窗口新建榜首画板 b3 不得劫持当前窗口，而本画板 b1 自身变更仍会静默重载
  assert.deepEqual(
    detectExternalBoardUpdate({
      activeBoardId: 'b1',
      pinnedSessionBoardId: 'b1',
      knownSignatures: sigMap,
      knownTopBoardId: 'b1',
      isBaselineInitialized: true,
      boards: [b3New, b1, b2],
    }),
    { action: 'none' },
  );
  assert.deepEqual(
    detectExternalBoardUpdate({
      activeBoardId: 'b1',
      pinnedSessionBoardId: 'b1',
      knownSignatures: sigMap,
      knownTopBoardId: 'b1',
      isBaselineInitialized: true,
      boards: [b3New, b1Updated, b2],
    }),
    { action: 'reload_active_board', boardId: 'b1' },
  );
});
