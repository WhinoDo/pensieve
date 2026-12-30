import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { WorkspaceKnowledgeAtlas } from './api.ts';
import {
  ATLAS_DOC_PILL_CO_CITED,
  ATLAS_DOC_PILL_SINGLE,
  ATLAS_STAGE_HEIGHT,
  ATLAS_STAGE_WIDTH,
  collectSelectionNeighborhood,
  computeHubRadius,
  computeKnowledgeAtlasLayout,
  computeVisibleAtlasLabelIds,
  groupAtlasDocCitationsByHub,
  measureAtlasLabelWidth,
  resolveAtlasDefaultSelection,
  resolveAtlasEmptyMode,
  trimQuadraticCurveToBoundaries,
  truncateAtlasLabel,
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

  it('结论透镜（conclusions）仅保留含已沉淀结论的画板，并与搜索联动准确', () => {
    const fixture = buildFixtureAtlas();
    const zeroConclusion = {
      ...fixture.hubs[3]!,
      hub_id: 'board-no-conclusion',
      board_id: 'board-no-conclusion',
      conclusion_count: 0,
      cited_docs: [
        {
          doc_id: 'doc-sglang',
          title: 'SGLang Efficient Execution of Structured LM Programs',
          kb_mode: 'context' as const,
          node_id: 'n-x',
          route: '/write?board=board-no-conclusion&focus_node=n-x',
        },
      ],
    };
    const withZero: WorkspaceKnowledgeAtlas = {
      ...fixture,
      hubs: [...fixture.hubs, zeroConclusion],
      documents: fixture.documents.map((d) =>
        d.doc_id === 'doc-sglang'
          ? {
              ...d,
              citations: [
                ...d.citations,
                {
                  hub_id: 'board-no-conclusion',
                  hub_title: zeroConclusion.title,
                  hub_kind: 'board' as const,
                  node_id: 'n-x',
                  node_label: '无结论卡片',
                  anchor_quote: null,
                  route: '/write?board=board-no-conclusion&focus_node=n-x',
                },
              ],
            }
          : d,
      ),
    };

    const conclusions = computeKnowledgeAtlasLayout(withZero, { lens: 'conclusions' });
    assert.ok(!conclusions.hubById.has('board-no-conclusion'));
    assert.ok(conclusions.hubById.has('board-radix'));
    assert.ok(conclusions.hubById.has('board-rocm'));

    const conclusionsWithPaperQuery = computeKnowledgeAtlasLayout(withZero, {
      lens: 'conclusions',
      query: 'Structured LM Programs',
    });
    assert.ok(!conclusionsWithPaperQuery.hubById.has('board-no-conclusion'));
    assert.deepEqual(
      conclusionsWithPaperQuery.hubs.map((h) => h.hub.hub_id).sort(),
      ['board-radix', 'board-rocm'],
    );
  });

  it('resolveAtlasEmptyMode 准确区分真冷启动空库与筛选无结果', () => {
    const emptyAtlas: WorkspaceKnowledgeAtlas = {
      summary: {
        total_hubs: 0,
        board_hubs: 0,
        diary_hubs: 0,
        total_cards: 0,
        total_conclusions: 0,
        total_formulas: 0,
        total_open_issues: 0,
        cited_doc_count: 0,
        co_cited_doc_count: 0,
        bridge_edge_count: 0,
        isolated_hub_count: 0,
      },
      hubs: [],
      documents: [],
      bridges: [],
    };
    assert.equal(resolveAtlasEmptyMode(emptyAtlas), 'workspace_empty');
    assert.equal(resolveAtlasEmptyMode(buildFixtureAtlas()), 'filtered_empty');
    assert.equal(resolveAtlasEmptyMode(null), 'workspace_empty');
  });

  it('桥接与文献系留曲线均止步于节点圆盘/胶囊外边界，不穿刺中心数字', () => {
    const trimmed = trimQuadraticCurveToBoundaries(
      100,
      100,
      100,
      300,
      100,
      200,
      { kind: 'circle', r: 28 },
      { kind: 'rect', halfW: ATLAS_DOC_PILL_CO_CITED.w / 2, halfH: ATLAS_DOC_PILL_CO_CITED.h / 2 },
      3,
    );
    const matches = trimmed.match(/M ([\d.-]+) ([\d.-]+) Q ([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+)/);
    assert.ok(matches, `unexpected pathD: ${trimmed}`);
    const sx = Number(matches[1]);
    const sy = Number(matches[2]);
    const ex = Number(matches[5]);
    const ey = Number(matches[6]);
    assert.ok(Math.hypot(sx - 100, sy - 100) >= 30, `start too close to hub center: (${sx}, ${sy})`);
    assert.ok(
      Math.abs(ey - 300) >= ATLAS_DOC_PILL_CO_CITED.h / 2 + 2,
      `end penetrated doc pill: (${ex}, ${ey})`,
    );

    const fixture = buildFixtureAtlas();
    const layout = computeKnowledgeAtlasLayout(fixture);
    for (const br of layout.bridges) {
      const src = layout.hubById.get(br.edge.source_hub_id)!;
      const dst = layout.hubById.get(br.edge.target_hub_id)!;
      const m = br.pathD.match(/M ([\d.-]+) ([\d.-]+) Q [\d.-]+ [\d.-]+ ([\d.-]+) ([\d.-]+)/);
      assert.ok(m);
      assert.ok(Math.hypot(Number(m[1]) - src.x, Number(m[2]) - src.y) >= src.radius + 1);
      assert.ok(Math.hypot(Number(m[3]) - dst.x, Number(m[4]) - dst.y) >= dst.radius + 1);
    }
    for (const t of layout.tethers) {
      const doc = layout.docById.get(t.docId)!;
      const hub = layout.hubById.get(t.hubId)!;
      const pill = doc.doc.is_co_cited ? ATLAS_DOC_PILL_CO_CITED : ATLAS_DOC_PILL_SINGLE;
      const m = t.pathD.match(/M ([\d.-]+) ([\d.-]+) Q [\d.-]+ [\d.-]+ ([\d.-]+) ([\d.-]+)/);
      assert.ok(m);
      const dx = Math.abs(Number(m[1]) - doc.x);
      const dy = Math.abs(Number(m[2]) - doc.y);
      assert.ok(
        dx >= pill.w / 2 + 1 || dy >= pill.h / 2 + 1,
        `tether start entered doc pill: (${m[1]}, ${m[2]}) vs (${doc.x}, ${doc.y})`,
      );
      assert.ok(Math.hypot(Number(m[3]) - hub.x, Number(m[4]) - hub.y) >= hub.radius + 1);
    }
  });

  it('顶部画板标签置顶避免压住内侧连线，且文献胶囊间距避让、中文标签宽度估算准确', () => {
    const fixture = buildFixtureAtlas();
    const layout = computeKnowledgeAtlasLayout(fixture);
    const topHub = layout.hubs.reduce((acc, h) => (h.y < acc.y ? h : acc));
    const bottomHub = layout.hubs.reduce((acc, h) => (h.y > acc.y ? h : acc));
    assert.equal(topHub.labelPlacement, 'above');
    assert.equal(bottomHub.labelPlacement, 'below');
    assert.ok(measureAtlasLabelWidth('分布式 KV 缓存', 11.5) > measureAtlasLabelWidth('RadixTree', 11.5));

    // 多篇共引与单引文献同时存在时，胶囊之间保持足够垂直/径向间距容纳标签
    const singleDoc = layout.docById.get('doc-rocm')!;
    const hostHub = layout.hubById.get('board-rocm')!;
    assert.ok(Math.hypot(singleDoc.x - hostHub.x, singleDoc.y - hostHub.y) >= hostHub.radius + 54);
  });

  it('groupAtlasDocCitationsByHub 按画板分组并保持首次出现顺序与原始索引（不修改原数组）', () => {
    const raw = [
      {
        hub_id: 'board-a',
        hub_title: '超长画板标题 A',
        hub_kind: 'board' as const,
        node_id: 'n1',
        node_label: '锚点 1',
        anchor_quote: '引用切片 1',
        route: '/write?board=board-a&focus_node=n1',
      },
      {
        hub_id: 'board-b',
        hub_title: '画板 B',
        hub_kind: 'diary' as const,
        node_id: 'n2',
        node_label: '锚点 2',
        anchor_quote: null,
        route: '/write?date=2026-12-26&focus_node=n2',
      },
      {
        hub_id: 'board-a',
        hub_title: '超长画板标题 A',
        hub_kind: 'board' as const,
        node_id: 'n3',
        node_label: '锚点 3',
        anchor_quote: '引用切片 3',
        route: '/write?board=board-a&focus_node=n3',
      },
    ];
    const snapshot = JSON.stringify(raw);
    const grouped = groupAtlasDocCitationsByHub(raw);

    assert.equal(JSON.stringify(raw), snapshot);
    assert.equal(grouped.length, 2);
    assert.equal(grouped[0]!.hubId, 'board-a');
    assert.equal(grouped[0]!.hubTitle, '超长画板标题 A');
    assert.deepEqual(
      grouped[0]!.citations.map((item) => ({
        originalIndex: item.originalIndex,
        nodeId: item.citation.node_id,
      })),
      [
        { originalIndex: 0, nodeId: 'n1' },
        { originalIndex: 2, nodeId: 'n3' },
      ],
    );
    assert.equal(grouped[1]!.hubId, 'board-b');
    assert.equal(grouped[1]!.citations.length, 1);
    assert.equal(grouped[1]!.citations[0]!.originalIndex, 1);
  });

  it('超高密度 140 画板动态扩展世界画布、零圆盘重叠，且语义标签防叠裁剪始终保留选中/悬停/共引文献标题', () => {
    const fixture = buildFixtureAtlas();
    const baseHub = fixture.hubs[0]!;
    const manyHubs = Array.from({ length: 140 }, (_, idx) => ({
      ...baseHub,
      hub_id: `board-mega-${String(idx).padStart(3, '0')}`,
      board_id: `board-mega-${String(idx).padStart(3, '0')}`,
      title: `跨画板专题研究与架构推演 #${idx}`,
      node_count: 1 + (idx % 32),
      open_issue_count: idx % 5 === 0 ? 2 : 0,
      formula_count: idx % 7 === 0 ? 1 : 0,
      shared_bridge_count: idx < 90 ? 2 + (idx % 5) : 0,
      cited_doc_count: idx < 4 ? 1 : 0,
      cited_docs:
        idx < 4
          ? [
              {
                doc_id: 'doc-shared-mega',
                title: 'Shared Core Literature',
                kb_mode: 'context' as const,
                node_id: 'n1',
                route: `/write?board=board-mega-${String(idx).padStart(3, '0')}`,
              },
            ]
          : [],
    }));
    const bridges = Array.from({ length: 90 }, (_, idx) => ({
      edge_id: `board-mega-${String(idx).padStart(3, '0')}::board-mega-${String((idx + 1) % 90).padStart(3, '0')}`,
      source_hub_id: `board-mega-${String(idx).padStart(3, '0')}`,
      target_hub_id: `board-mega-${String((idx + 1) % 90).padStart(3, '0')}`,
      bridge_kind: (idx < 3 ? 'co_citation' : 'concept') as 'co_citation' | 'concept',
      weight: idx < 3 ? 4.2 : 1.3,
      shared_doc_ids: idx < 3 ? ['doc-shared-mega'] : [],
      shared_doc_titles: idx < 3 ? ['Shared Core Literature'] : [],
      shared_concepts: ['SGLang'],
    }));
    const megaAtlas: WorkspaceKnowledgeAtlas = {
      summary: {
        ...fixture.summary,
        total_hubs: 140,
        board_hubs: 140,
        diary_hubs: 0,
        cited_doc_count: 1,
        co_cited_doc_count: 1,
        bridge_edge_count: bridges.length,
        isolated_hub_count: 50,
      },
      hubs: manyHubs,
      documents: [
        {
          doc_id: 'doc-shared-mega',
          title: 'Shared Core Literature',
          source_kind: 'file',
          kb_mode: 'context',
          cited_hub_count: 4,
          is_co_cited: true,
          citations: manyHubs.slice(0, 4).map((h) => ({
            hub_id: h.hub_id,
            hub_title: h.title,
            hub_kind: 'board' as const,
            node_id: 'n1',
            node_label: '核心引用',
            anchor_quote: null,
            route: h.route,
          })),
        },
      ],
      bridges,
    };

    const layout = computeKnowledgeAtlasLayout(megaAtlas);
    assert.equal(layout.isDense, true);
    assert.ok(layout.width > ATLAS_STAGE_WIDTH, `expected expanded width > ${ATLAS_STAGE_WIDTH}, got ${layout.width}`);
    assert.ok(layout.height > ATLAS_STAGE_HEIGHT, `expected expanded height > ${ATLAS_STAGE_HEIGHT}, got ${layout.height}`);
    assert.equal(layout.hubs.length, 140);
    assert.ok(layout.orbitGuides.length >= 4);

    // 严格核验：140 个圆盘无越界且任意两圆盘实体零重叠（dist >= r_a + r_b）
    for (let i = 0; i < layout.hubs.length; i++) {
      const a = layout.hubs[i]!;
      assert.ok(a.x >= 56 && a.x <= layout.width - 56, `hub ${i} x out of bounds: ${a.x}`);
      assert.ok(a.y >= 48 && a.y <= layout.height - 48, `hub ${i} y out of bounds: ${a.y}`);
      for (let j = i + 1; j < layout.hubs.length; j++) {
        const b = layout.hubs[j]!;
        const dist = Math.hypot(a.x - b.x, a.y - b.y);
        assert.ok(
          dist >= a.radius + b.radius,
          `140 画板高密度场景出现圆盘重叠: ${a.hub.hub_id} 与 ${b.hub.hub_id} 距 ${dist.toFixed(1)} < ${(a.radius + b.radius).toFixed(1)}`,
        );
      }
    }

    // 语义标签裁剪：保留选中、悬停、共引文献，同时任意已展示画板标题盒之间零重叠
    const selectedId = 'board-mega-135';
    const hoveredId = 'board-mega-050';
    const visible = computeVisibleAtlasLabelIds(layout, {
      zoom: 1,
      selection: { kind: 'hub', id: selectedId },
      hoveredSelection: { kind: 'hub', id: hoveredId },
      activeHubIds: new Set([selectedId]),
      activeDocIds: new Set(),
    });
    assert.ok(visible.visibleHubIds.has(selectedId));
    assert.ok(visible.visibleHubIds.has(hoveredId));
    assert.ok(visible.visibleDocIds.has('doc-shared-mega'));
    assert.ok(visible.hiddenHubLabelCount > 0, '高密度全景应裁剪部分次要标题防止糊成一团');

    const placedHubLabels = layout.hubs
      .filter((h) => visible.visibleHubIds.has(h.hub.hub_id) && h.hub.hub_id !== selectedId && h.hub.hub_id !== hoveredId)
      .map((h) => {
        const w = measureAtlasLabelWidth(truncateAtlasLabel(h.hub.title, 16), 11.5);
        const cy = h.labelPlacement === 'above' ? h.y - (h.radius + 14) : h.y + (h.radius + 15);
        return { id: h.hub.hub_id, x1: h.x - w / 2, y1: cy - 9, x2: h.x + w / 2, y2: cy + 9 };
      });
    for (let i = 0; i < placedHubLabels.length; i++) {
      const a = placedHubLabels[i]!;
      for (let j = i + 1; j < placedHubLabels.length; j++) {
        const b = placedHubLabels[j]!;
        const overlaps = a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;
        assert.equal(overlaps, false, `高密度可见标题重叠: ${a.id} vs ${b.id}`);
      }
    }

    // hideIsolated 选项仅保留有关联的 90 个画板并收紧世界尺寸
    const connectedOnly = computeKnowledgeAtlasLayout(megaAtlas, { hideIsolated: true });
    assert.equal(connectedOnly.hubs.length, 90);
    assert.ok(connectedOnly.width < layout.width);
  });
});
