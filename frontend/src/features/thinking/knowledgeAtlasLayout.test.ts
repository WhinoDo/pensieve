import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { WorkspaceKnowledgeAtlas } from './api.ts';
import {
  collectSelectionNeighborhood,
  computeHubRadius,
  computeKnowledgeAtlasLayout,
  resolveAtlasDefaultSelection,
} from './knowledgeAtlasLayout.ts';

function buildFixtureAtlas(): WorkspaceKnowledgeAtlas {
  return {
    summary: {
      total_hubs: 4,
      board_hubs: 3,
      diary_hubs: 1,
      total_cards: 62,
      total_conclusions: 9,
      total_formulas: 4,
      total_open_issues: 3,
      cited_doc_count: 2,
      co_cited_doc_count: 1,
      bridge_edge_count: 2,
      isolated_hub_count: 1,
    },
    hubs: [
      {
        hub_id: 'board-radix',
        hub_kind: 'board',
        board_id: 'board-radix',
        diary_date: null,
        title: 'SGLang RadixAttention 前缀树缓存架构',
        preview: '探索双模型 KV Cache 前缀对齐与旁路隔离',
        route: '/write?board=board-radix',
        archived: false,
        updated_at: '2026-12-25T09:00:00Z',
        latest_ckpt_id: 'ckpt-1',
        node_count: 24,
        edge_count: 23,
        conclusion_count: 4,
        formula_count: 2,
        issue_count: 3,
        open_issue_count: 2,
        cited_doc_count: 1,
        shared_bridge_count: 2,
        concepts: ['RadixAttention', 'SGLang', 'KV Cache'],
        highlights: [
          {
            node_id: 'n-open-1',
            kind: 'issue',
            label: '多分支回滚后如何避免前缀缓存抖动？',
            tag: 'RadixAttention',
            latex: null,
            is_open_issue: true,
            route: '/write?board=board-radix&focus_node=n-open-1',
          },
          {
            node_id: 'n-form-1',
            kind: 'formula',
            label: '前缀命中率收益上界',
            tag: 'KV Cache',
            latex: 'H = L_{shared} / L_{total}',
            is_open_issue: false,
            route: '/write?board=board-radix&focus_node=n-form-1',
          },
        ],
        cited_docs: [
          {
            doc_id: 'doc-sglang',
            title: 'SGLang Efficient Execution of Structured LM Programs',
            kb_mode: 'context',
            node_id: 'n-open-1',
            route: '/write?board=board-radix&focus_node=n-open-1',
          },
        ],
      },
      {
        hub_id: 'board-rocm',
        hub_kind: 'board',
        board_id: 'board-rocm',
        diary_date: null,
        title: 'W7900D 48GB 双模型显存预算与吞吐调优',
        preview: 'Qwen4-35B-A3B 与 0.6B 网关双驻留分析',
        route: '/write?board=board-rocm',
        archived: false,
        updated_at: '2026-12-25T08:30:00Z',
        latest_ckpt_id: 'ckpt-2',
        node_count: 18,
        edge_count: 17,
        conclusion_count: 3,
        formula_count: 2,
        issue_count: 2,
        open_issue_count: 0,
        cited_doc_count: 2,
        shared_bridge_count: 1,
        concepts: ['SGLang', 'RadixAttention', 'W7900D'],
        highlights: [
          {
            node_id: 'n-conc-2',
            kind: 'conclusion',
            label: '固定 0.72 mem-fraction 可为 0.6B 网关预留充足显存余量',
            tag: 'W7900D',
            latex: null,
            is_open_issue: false,
            route: '/write?board=board-rocm&focus_node=n-conc-2',
          },
        ],
        cited_docs: [
          {
            doc_id: 'doc-sglang',
            title: 'SGLang Efficient Execution of Structured LM Programs',
            kb_mode: 'context',
            node_id: 'n-conc-2',
            route: '/write?board=board-rocm&focus_node=n-conc-2',
          },
          {
            doc_id: 'doc-rocm',
            title: 'AMD ROCm Triton Kernel Tuning Notes',
            kb_mode: 'sidecar',
            node_id: 'n-conc-2',
            route: '/write?board=board-rocm&focus_node=n-conc-2',
          },
        ],
      },
      {
        hub_id: 'diary:2026-12-24',
        hub_kind: 'diary',
        board_id: null,
        diary_date: '2026-12-24',
        title: '2026-12-24 日记图谱',
        preview: '复盘 RadixAttention 旁路检索隔离实验',
        route: '/write?date=2026-12-24',
        archived: false,
        updated_at: '2026-12-24T22:00:00Z',
        latest_ckpt_id: 'ckpt-3',
        node_count: 12,
        edge_count: 11,
        conclusion_count: 1,
        formula_count: 0,
        issue_count: 1,
        open_issue_count: 1,
        cited_doc_count: 0,
        shared_bridge_count: 1,
        concepts: ['RadixAttention'],
        highlights: [],
        cited_docs: [],
      },
      {
        hub_id: 'board-isolated',
        hub_kind: 'board',
        board_id: 'board-isolated',
        diary_date: null,
        title: '个人年度阅读书单整理',
        preview: '人文与历史笔记',
        route: '/write?board=board-isolated',
        archived: false,
        updated_at: '2026-12-20T10:00:00Z',
        latest_ckpt_id: 'ckpt-4',
        node_count: 8,
        edge_count: 7,
        conclusion_count: 1,
        formula_count: 0,
        issue_count: 0,
        open_issue_count: 0,
        cited_doc_count: 0,
        shared_bridge_count: 0,
        concepts: ['历史阅读'],
        highlights: [],
        cited_docs: [],
      },
    ],
    documents: [
      {
        doc_id: 'doc-sglang',
        title: 'SGLang Efficient Execution of Structured LM Programs',
        source_kind: 'file',
        kb_mode: 'context',
        cited_hub_count: 2,
        is_co_cited: true,
        citations: [
          {
            hub_id: 'board-radix',
            hub_title: 'SGLang RadixAttention 前缀树缓存架构',
            hub_kind: 'board',
            node_id: 'n-open-1',
            node_label: '多分支回滚后如何避免前缀缓存抖动？',
            anchor_quote: 'RadixAttention maintains an LRU radix tree of KV cache prefixes.',
            route: '/write?board=board-radix&focus_node=n-open-1',
          },
          {
            hub_id: 'board-rocm',
            hub_title: 'W7900D 48GB 双模型显存预算与吞吐调优',
            hub_kind: 'board',
            node_id: 'n-conc-2',
            node_label: '固定 0.72 mem-fraction 可为 0.6B 网关预留充足显存余量',
            anchor_quote: 'Prefix sharing reduces memory footprint across branches.',
            route: '/write?board=board-rocm&focus_node=n-conc-2',
          },
        ],
      },
      {
        doc_id: 'doc-rocm',
        title: 'AMD ROCm Triton Kernel Tuning Notes',
        source_kind: 'paste',
        kb_mode: 'sidecar',
        cited_hub_count: 1,
        is_co_cited: false,
        citations: [
          {
            hub_id: 'board-rocm',
            hub_title: 'W7900D 48GB 双模型显存预算与吞吐调优',
            hub_kind: 'board',
            node_id: 'n-conc-2',
            node_label: '固定 0.72 mem-fraction 可为 0.6B 网关预留充足显存余量',
            anchor_quote: null,
            route: '/write?board=board-rocm&focus_node=n-conc-2',
          },
        ],
      },
    ],
    bridges: [
      {
        edge_id: 'board-radix::board-rocm',
        source_hub_id: 'board-radix',
        target_hub_id: 'board-rocm',
        bridge_kind: 'hybrid',
        weight: 5.12,
        shared_doc_ids: ['doc-sglang'],
        shared_doc_titles: ['SGLang Efficient Execution of Structured LM Programs'],
        shared_concepts: ['RadixAttention', 'SGLang'],
      },
      {
        edge_id: 'board-radix::diary:2026-12-24',
        source_hub_id: 'board-radix',
        target_hub_id: 'diary:2026-12-24',
        bridge_kind: 'concept',
        weight: 1.42,
        shared_doc_ids: [],
        shared_doc_titles: [],
        shared_concepts: ['RadixAttention'],
      },
    ],
  };
}

describe('knowledgeAtlasLayout 确定性星图布局与多透镜过滤引擎', () => {
  it('重复调用零随机抖动，且关联画板分入 connected 环、孤立画板分入 isolated 环', () => {
    const fixture = buildFixtureAtlas();
    const runA = computeKnowledgeAtlasLayout(fixture, { lens: 'all', query: '' });
    const runB = computeKnowledgeAtlasLayout(fixture, { lens: 'all', query: '' });

    assert.equal(runA.hubs.length, 4);
    assert.equal(runA.docs.length, 2);
    assert.equal(runA.bridges.length, 2);
    assert.deepEqual(
      runA.hubs.map((h) => ({ id: h.hub.hub_id, x: h.x, y: h.y, ring: h.ring })),
      runB.hubs.map((h) => ({ id: h.hub.hub_id, x: h.x, y: h.y, ring: h.ring })),
    );

    const isolated = runA.hubById.get('board-isolated');
    assert.ok(isolated);
    assert.equal(isolated.ring, 'isolated');
    assert.equal(runA.hubById.get('board-radix')?.ring, 'connected');
  });

  it('高密度 36 画板场景下节点圆盘消碰后无重叠越界', () => {
    const fixture = buildFixtureAtlas();
    const baseHub = fixture.hubs[0]!;
    const manyHubs = Array.from({ length: 36 }, (_, idx) => ({
      ...baseHub,
      hub_id: `board-dense-${idx}`,
      board_id: `board-dense-${idx}`,
      title: `思考画板 #${idx}`,
      node_count: 5 + (idx % 40),
      shared_bridge_count: idx % 3 === 0 ? 0 : 2,
      cited_doc_count: idx % 4 === 0 ? 1 : 0,
    }));
    const denseAtlas: WorkspaceKnowledgeAtlas = {
      ...fixture,
      hubs: manyHubs,
      documents: [],
      bridges: manyHubs.slice(0, 24).map((h, idx) => ({
        edge_id: `${h.hub_id}::board-dense-${(idx + 1) % 24}`,
        source_hub_id: h.hub_id,
        target_hub_id: `board-dense-${(idx + 1) % 24}`,
        bridge_kind: 'concept' as const,
        weight: 1.5,
        shared_doc_ids: [],
        shared_doc_titles: [],
        shared_concepts: ['SGLang'],
      })),
    };

    const res = computeKnowledgeAtlasLayout(denseAtlas);
    assert.equal(res.hubs.length, 36);
    for (let i = 0; i < res.hubs.length; i++) {
      const a = res.hubs[i]!;
      assert.ok(a.x >= 40 && a.x <= res.width - 40);
      assert.ok(a.y >= 40 && a.y <= res.height - 40);
      for (let j = i + 1; j < res.hubs.length; j++) {
        const b = res.hubs[j]!;
        const dist = Math.hypot(a.x - b.x, a.y - b.y);
        assert.ok(dist >= Math.min(a.radius, b.radius), `节点 ${i} 与 ${j} 距离过近: ${dist}`);
      }
    }
    assert.ok(computeHubRadius(200) > computeHubRadius(2));
  });

  it('四类聚焦透镜（co_citation / open_issues / formulas）与文献搜索联动准确', () => {
    const fixture = buildFixtureAtlas();

    const coCit = computeKnowledgeAtlasLayout(fixture, { lens: 'co_citation' });
    assert.deepEqual(
      coCit.hubs.map((h) => h.hub.hub_id).sort(),
      ['board-radix', 'board-rocm'],
    );
    assert.deepEqual(
      coCit.docs.map((d) => d.doc.doc_id),
      ['doc-sglang'],
    );

    const openIssues = computeKnowledgeAtlasLayout(fixture, { lens: 'open_issues' });
    assert.deepEqual(
      openIssues.hubs.map((h) => h.hub.hub_id).sort(),
      ['board-radix', 'diary:2026-12-24'],
    );

    const formulas = computeKnowledgeAtlasLayout(fixture, { lens: 'formulas' });
    assert.deepEqual(
      formulas.hubs.map((h) => h.hub.hub_id).sort(),
      ['board-radix', 'board-rocm'],
    );

    const byPaperQuery = computeKnowledgeAtlasLayout(fixture, {
      lens: 'all',
      query: 'Structured LM Programs',
    });
    assert.deepEqual(
      byPaperQuery.hubs.map((h) => h.hub.hub_id).sort(),
      ['board-radix', 'board-rocm'],
    );
  });

  it('邻域高亮集合与默认选中策略正确覆盖画板与共引文献双向聚焦', () => {
    const fixture = buildFixtureAtlas();
    const layout = computeKnowledgeAtlasLayout(fixture);

    const defSel = resolveAtlasDefaultSelection(layout, 'board-rocm');
    assert.deepEqual(defSel, { kind: 'hub', id: 'board-rocm' });

    const docNeighbors = collectSelectionNeighborhood(layout, {
      kind: 'doc',
      id: 'doc-sglang',
    });
    assert.ok(docNeighbors.activeDocIds.has('doc-sglang'));
    assert.ok(docNeighbors.activeHubIds.has('board-radix'));
    assert.ok(docNeighbors.activeHubIds.has('board-rocm'));
    assert.ok(!docNeighbors.activeHubIds.has('board-isolated'));
    assert.ok(docNeighbors.activeBridgeIds.has('board-radix::board-rocm'));
  });
});
