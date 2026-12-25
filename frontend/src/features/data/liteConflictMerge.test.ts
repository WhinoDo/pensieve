import assert from 'node:assert/strict';
import test from 'node:test';
import type { ThinkingGraphState } from '../thinking/types.ts';
import {
  assembleMergedConflictGraph,
  createDefaultConflictSelection,
  formatChangedFieldLabel,
  type LiteConflictPreviewData,
} from './liteConflictMerge.ts';

function makeSamplePreview(): LiteConflictPreviewData {
  const desktopGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n-root',
        kind: 'issue',
        tag: '同步架构',
        icon: '🧭',
        label: '离线副库与主库双端同步优化',
        parent_id: null,
        pinned: true,
        x: 120,
        y: 80,
        dev_status: 'open',
        evidence: {
          start: 0,
          end: 13,
          quote: '🚀 离线副库同步主线目标',
          source_type: 'diary_body',
        },
      },
      {
        id: 'n-desktop-only',
        kind: 'fact',
        tag: '主库基准',
        label: '桌面端测得 150 画板 1054 次 SQL 查询',
        parent_id: 'n-root',
        x: 140,
        y: 220,
        ref_doc_ids: ['doc-bench'],
      },
    ],
    edges: [
      { id: 'e_n-root_n-desktop-only', from: 'n-root', to: 'n-desktop-only', relation: '', edge_kind: 'tree' },
    ],
  };

  const liteGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n-root',
        kind: 'issue',
        tag: '同步架构',
        icon: '🧭',
        label: '离线副库与主库双端同步优化（已定位根因）',
        parent_id: null,
        dev_status: 'verified',
        note: 'server/lite_sync.py:3153 逐画板循环查账本',
        ref_doc_ids: ['doc-plugin-trace'],
      },
      {
        id: 'n-lite-pitfall',
        kind: 'con',
        tag: '踩坑记录',
        icon: '🕳️',
        label: '插件离线排查发现 inbox_staging 全量读大字段',
        parent_id: 'n-root',
        dev_status: 'pitfall',
        evidence: {
          start: 0,
          end: 16,
          quote: '🕳️ 插件离线新增踩坑段落验证',
          source_type: 'diary_body',
        },
      },
    ],
    edges: [
      { id: 'e_n-root_n-lite-pitfall', from: 'n-root', to: 'n-lite-pitfall', relation: '', edge_kind: 'tree' },
      {
        id: 'eref_pitfall_desktop',
        from: 'n-lite-pitfall',
        to: 'n-desktop-only',
        relation: '印证查询风暴',
        edge_kind: 'reference_link',
      },
    ],
  };

  return {
    conflict: {
      conflict_id: 'lsc-test-1',
      conflict_revision: 'rev-1',
      store_key: 'meta:test-store',
      source_board_id: 'board-sync',
      target_board_id: 'board-sync',
      reason: 'both_modified',
      status: 'open',
      resolution: null,
      allowed_resolutions: ['keep_desktop', 'accept_lite', 'merged'],
      source_title: '离线同步优化',
      source_body: '🕳️ 插件离线新增踩坑段落验证',
      source_mood: null,
      source_energy: null,
      source_version: 3,
      source_digest: 'sd',
      source_graph_digest: 'v2:sg',
      source_ckpt_id: 'ckpt-lite-1',
      desktop_ckpt_id: 'ckpt-desk-1',
      desktop_digest: 'dd',
      desktop_graph_digest: 'v2:dg',
      current_desktop_ckpt_id: 'ckpt-desk-1',
      current_desktop_digest: 'dd',
      current_desktop_graph_digest: 'v2:dg',
      desktop_state_token: 'tok-1',
      details: {},
      created_at: '2026-12-25T10:00:00Z',
      updated_at: '2026-12-25T10:05:00Z',
      resolved_at: null,
    },
    desktop: {
      board_exists: true,
      title: '离线同步优化',
      body: '🚀 离线副库同步主线目标',
      mood: null,
      energy: null,
      ckpt_id: 'ckpt-desk-1',
      graph: desktopGraph,
    },
    lite: {
      title: '离线同步优化',
      body: '🕳️ 插件离线新增踩坑段落验证',
      mood: null,
      energy: null,
      ckpt_id: 'ckpt-lite-1',
      graph: liteGraph,
      source_graph_changed: true,
      unresolved_lite_doc_ids: [],
    },
    diff: {
      title_changed: false,
      body_changed: true,
      mood_changed: false,
      energy_changed: false,
      shared_unchanged_count: 0,
      desktop_only_cards: [desktopGraph.nodes[1]!],
      lite_only_cards: [liteGraph.nodes[1]!],
      modified_cards: [
        {
          node_id: 'n-root',
          changed_fields: ['label', 'dev_status', 'note', 'ref_doc_ids'],
          desktop_node: desktopGraph.nodes[0]!,
          lite_node: liteGraph.nodes[0]!,
        },
      ],
      desktop_only_paragraphs: ['🚀 离线副库同步主线目标'],
      lite_only_paragraphs: ['🕳️ 插件离线新增踩坑段落验证'],
    },
    suggested_merge: {
      title: '离线同步优化',
      body: '🚀 离线副库同步主线目标\n\n🕳️ 插件离线新增踩坑段落验证',
      mood: null,
      energy: null,
      graph: { nodes: [], edges: [] },
    },
  };
}

test('assembleMergedConflictGraph preserves desktop layout, unions ref_doc_ids, and re-anchors emoji code-point evidence', () => {
  const preview = makeSamplePreview();
  const baseSelection = createDefaultConflictSelection(preview);
  const merged = assembleMergedConflictGraph(
    preview.desktop.graph,
    preview.lite.graph,
    {
      ...baseSelection,
      modifiedChoices: { 'n-root': 'lite' },
    },
    preview.suggested_merge.body,
  );

  assert.equal(merged.nodes.length, 3);
  const root = merged.nodes.find((n) => n.id === 'n-root');
  assert.ok(root);
  assert.equal(root.dev_status, 'verified');
  assert.equal(root.pinned, true);
  assert.equal(root.x, 120);
  assert.equal(root.y, 80);
  assert.deepEqual(root.ref_doc_ids, ['doc-plugin-trace']);

  const pitfall = merged.nodes.find((n) => n.id === 'n-lite-pitfall');
  assert.ok(pitfall?.evidence);
  const bodyCps = Array.from(preview.suggested_merge.body);
  assert.equal(
    bodyCps.slice(pitfall.evidence.start, pitfall.evidence.end).join(''),
    '🕳️ 插件离线新增踩坑段落验证',
  );

  // 2 条 tree 边 + 1 条跨分支 reference_link 边
  assert.equal(merged.edges.filter((e) => e.edge_kind === 'tree').length, 2);
  assert.equal(merged.edges.filter((e) => e.edge_kind === 'reference_link').length, 1);
  assert.equal(formatChangedFieldLabel('dev_status'), '排障进展');
});

test('assembleMergedConflictGraph breaks cross-device parent cycles and cleans unchecked parent pointers', () => {
  const desktopGraph: ThinkingGraphState = {
    nodes: [
      { id: 'a', kind: 'issue', label: 'A', parent_id: 'b' },
      { id: 'b', kind: 'fact', label: 'B', parent_id: null },
    ],
    edges: [{ id: 'e_b_a', from: 'b', to: 'a', relation: '', edge_kind: 'tree' }],
  };
  const liteGraph: ThinkingGraphState = {
    nodes: [
      { id: 'a', kind: 'issue', label: 'A', parent_id: null },
      { id: 'b', kind: 'fact', label: 'B (reparented)', parent_id: 'a' },
      { id: 'c', kind: 'action', label: 'C under unchecked', parent_id: 'missing' },
    ],
    edges: [{ id: 'e_a_b', from: 'a', to: 'b', relation: '', edge_kind: 'tree' }],
  };

  const merged = assembleMergedConflictGraph(
    desktopGraph,
    liteGraph,
    {
      includedDesktopOnlyIds: new Set(),
      includedLiteOnlyIds: new Set(['c']),
      modifiedChoices: { a: 'desktop', b: 'lite' },
    },
    '',
  );

  assert.equal(merged.nodes.length, 3);
  const nodeA = merged.nodes.find((n) => n.id === 'a')!;
  const nodeB = merged.nodes.find((n) => n.id === 'b')!;
  const nodeC = merged.nodes.find((n) => n.id === 'c')!;
  // a->b 与 b->a 环必须在切入插件版的 b 上断开，保证无环森林
  assert.equal(nodeA.parent_id, 'b');
  assert.equal(nodeB.parent_id, null);
  assert.equal(nodeC.parent_id, null);
  assert.equal(merged.edges.length, 1);
  assert.equal(merged.edges[0]?.from, 'b');
  assert.equal(merged.edges[0]?.to, 'a');
});
