import assert from 'node:assert/strict';
import test from 'node:test';
import { extractApiErrorDetail } from '../../api/errorDetail.ts';
import { buildGraphSvgMarkup, buildSelectedNodesContextText } from './boardIo.ts';
import { computeAutoForestLayout } from './layout.ts';
import {
  CARD_CHAT_MAX_HISTORY_TURNS,
  CARD_CHAT_MAX_QUESTION_CHARS,
  CARD_CHAT_MAX_TURN_CHARS,
  CARD_META,
  applyGraphOpClient,
  cleanCardIcon,
  cleanCardTag,
  getCardDisplayMeta,
  getCardMeta,
  serializeGraphForWire,
  truncateCodePoints,
  updateNodeFieldsClient,
  type CardKind,
  type ThinkingGraphState,
} from './types.ts';

test('V02: getCardMeta safely resolves all valid kinds and falls back to fact for dirty or prototype keys', () => {
  for (const kind of Object.keys(CARD_META) as CardKind[]) {
    assert.equal(getCardMeta(kind), CARD_META[kind]);
  }
  for (const dirty of ['summary', 'question', 'note', '', null, undefined, 42, 'toString', 'constructor', '__proto__']) {
    assert.equal(getCardMeta(dirty), CARD_META.fact);
  }
});

test('V02: SVG export, context summary, and layout never throw on dirty node.kind values', () => {
  const dirtyGraph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'summary' as CardKind, label: '历史脏节点', parent_id: null },
      { id: 'n2', kind: 'question' as CardKind, label: '未知子节点', parent_id: 'n1' },
      { id: 'n3', kind: 'toString' as CardKind, label: '原型键节点', parent_id: 'n1' },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n2', relation: '展开' },
      { id: 'e2', from: 'n1', to: 'n3', relation: '展开' },
    ],
  };

  const svg = buildGraphSvgMarkup({
    graph: dirtyGraph,
    title: '脏数据容错',
    pinnedPositions: {},
  });
  assert.match(svg.svg, /事实约束/);
  assert.match(svg.svg, /历史脏节点/);

  const summary = buildSelectedNodesContextText(dirtyGraph.nodes, '脏数据容错');
  assert.match(summary, /\[事实约束\] 历史脏节点/);
  assert.match(summary, /\[事实约束\] 原型键节点/);

  const forest = computeAutoForestLayout(dirtyGraph, 'vertical', undefined, 'semantic_kind');
  assert.equal(forest.autoCoords.size, 3);
  for (const pos of forest.autoCoords.values()) {
    assert.ok(Number.isFinite(pos.x) && Number.isFinite(pos.y));
  }
});

test('V06: card-chat limits and truncateCodePoints align with Python max_length without splitting surrogate pairs', () => {
  assert.equal(CARD_CHAT_MAX_HISTORY_TURNS, 20);
  assert.equal(CARD_CHAT_MAX_TURN_CHARS, 8000);
  assert.equal(CARD_CHAT_MAX_QUESTION_CHARS, 4000);

  const emojiStr = '🚀'.repeat(4005);
  const clamped = truncateCodePoints(emojiStr, CARD_CHAT_MAX_QUESTION_CHARS);
  assert.equal(Array.from(clamped).length, 4000);
  assert.equal(clamped.includes('\uFFFD'), false);
  // 末位不得为截断后的孤立高代理码元
  const lastCode = clamped.charCodeAt(clamped.length - 1);
  assert.ok(!(lastCode >= 0xd800 && lastCode <= 0xdbff));

  assert.equal(truncateCodePoints('短问题', 4000), '短问题');
});

test('V09: extractApiErrorDetail unpacks string and object {code, message, current_version} details', () => {
  assert.equal(extractApiErrorDetail({ detail: '纯字符串错误' }), '纯字符串错误');
  assert.equal(
    extractApiErrorDetail({
      detail: { code: 'version_conflict', message: '版本已过期，请刷新后重试', current_version: 5 },
    }),
    '版本已过期，请刷新后重试',
  );
  assert.equal(
    extractApiErrorDetail({ detail: { code: 'version_required', message: '   ' } }),
    'version_required',
  );
  assert.equal(extractApiErrorDetail({ detail: '' }), null);
  assert.equal(extractApiErrorDetail(null), null);
  assert.equal(extractApiErrorDetail('not-an-object'), null);
});

test('Adaptive card tag & icon: cleaning, fallback, cross-kind latex facet, and SVG/context export', () => {
  assert.equal(cleanCardIcon('🩺'), '🩺');
  assert.equal(cleanCardIcon('⚠️ 风险'), '⚠️');
  assert.equal(cleanCardIcon('∑'), '∑');
  assert.equal(cleanCardIcon('fact'), '');
  assert.equal(cleanCardIcon('核心'), '');

  assert.equal(cleanCardTag(' [🩺 根因假设] '), '根因假设');
  assert.equal(cleanCardTag('SLO 约束'), 'SLO 约束');
  assert.equal(cleanCardTag('卡片'), '');
  assert.equal(cleanCardTag('node'), '');

  let graph = applyGraphOpClient(
    { nodes: [], edges: [] },
    {
      op: 'upsert_node',
      id: 'n1',
      kind: 'fact',
      tag: '🧱 显存预算',
      icon: '🧱',
      label: 'W7900D 单卡 48GB',
      parent_id: null,
      latex: '$$M_{kv} \\le 27\\text{ GB}$$',
    },
  );
  const n1 = graph.nodes[0]!;
  assert.equal(n1.tag, '显存预算');
  assert.equal(n1.icon, '🧱');
  assert.equal(n1.latex, 'M_{kv} \\le 27\\text{ GB}');

  const display = getCardDisplayMeta(n1);
  assert.equal(display.icon, '🧱');
  assert.equal(display.badge, '显存预算');
  assert.equal(display.accentVar, CARD_META.fact.accentVar);

  // 用户双击编辑清空 tag/icon 后平滑回退至底层 kind 原型徽标，且切换 kind 不丢失已填公式
  const updated = updateNodeFieldsClient(graph, 'n1', {
    kind: 'con',
    tag: '',
    icon: null,
  });
  assert.equal(updated.changed, true);
  assert.equal(updated.updatedNode?.tag, undefined);
  assert.equal(updated.updatedNode?.icon, undefined);
  assert.equal(updated.updatedNode?.latex, 'M_{kv} \\le 27\\text{ GB}');
  assert.equal(getCardDisplayMeta(updated.updatedNode).badge, CARD_META.con.badge);

  const wire = serializeGraphForWire(graph, {});
  assert.equal(wire.nodes[0]?.tag, '显存预算');
  assert.equal(wire.nodes[0]?.icon, '🧱');

  const svg = buildGraphSvgMarkup({ graph, title: '主题卡片测试' });
  assert.match(svg.svg, /🧱 显存预算/);
  assert.match(svg.svg, /M_\{kv\}/);

  const summary = buildSelectedNodesContextText(graph.nodes, '主题卡片测试');
  assert.match(summary, /\[🧱 显存预算\] W7900D 单卡 48GB/);
});

test('Cross-kind latex pairs & checkpoint delta track tag/icon/latex updates', async () => {
  const { collectFormulaChildPairs } = await import('./formulaCompute.ts');
  const { summarizeCheckpointDelta } = await import('./checkpointBranches.ts');

  const baseGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'p1',
        kind: 'fact',
        tag: '已知等式',
        icon: '📐',
        label: '平方差展开前',
        latex: 'x^2 - 1',
        parent_id: null,
      },
      {
        id: 'c1',
        kind: 'conclusion',
        tag: '推演结论',
        icon: '✅',
        label: '因式分解形式',
        latex: '(x-1)(x+1)',
        parent_id: 'p1',
      },
    ],
    edges: [{ id: 'e_p1_c1', from: 'p1', to: 'c1', relation: '推导' }],
  };

  const pairs = collectFormulaChildPairs(baseGraph);
  assert.equal(pairs.length, 1);
  assert.equal(pairs[0]?.childId, 'c1');

  const parentCkpt = {
    ckpt_id: 'ck1',
    diary_id: 'b1',
    parent_ckpt_id: null,
    branch_name: 'main',
    status: 'active' as const,
    diary_body_snapshot: '草稿',
    graph: baseGraph,
    pinned_rag: [],
    trigger_kind: 'text_milestone' as const,
    focus_node_id: null,
    archive_note: null,
    metrics: {},
    created_at: '2026-12-24T10:00:00Z',
  };
  const nextGraph: ThinkingGraphState = {
    ...baseGraph,
    nodes: [
      { ...baseGraph.nodes[0]!, tag: '关键前提' },
      baseGraph.nodes[1]!,
    ],
  };
  const childCkpt = {
    ...parentCkpt,
    ckpt_id: 'ck2',
    parent_ckpt_id: 'ck1',
    graph: nextGraph,
  };
  const delta = summarizeCheckpointDelta(childCkpt, parentCkpt);
  assert.equal(delta.updatedNodes.length, 1);
  assert.equal(delta.updatedNodes[0]?.id, 'p1');
});

test('Semantic zoom LOD hysteresis & 180-node spatial-grid radial layout stay stable and overlap-free', async () => {
  const { resolveSemanticZoomLod } = await import('./types.ts');

  // 小画布（< 24 节点）始终保持 detail，零心智突变
  assert.equal(resolveSemanticZoomLod(0.2, 'detail', 12), 'detail');

  // 大画布（>= 24 节点）三档回差切换无抖动
  let lod = resolveSemanticZoomLod(0.28, 'detail', 120);
  assert.equal(lod, 'macro');
  // 在 0.35（处于 0.32~0.37 回差带内）保持 macro 不来回闪烁
  lod = resolveSemanticZoomLod(0.35, lod, 120);
  assert.equal(lod, 'macro');
  lod = resolveSemanticZoomLod(0.42, lod, 120);
  assert.equal(lod, 'compact');
  lod = resolveSemanticZoomLod(0.57, lod, 120);
  assert.equal(lod, 'compact');
  lod = resolveSemanticZoomLod(0.65, lod, 120);
  assert.equal(lod, 'detail');

  // 180 节点（触发 >= 48 节点二维空间哈希碰撞网格）放射布局无 NaN 且两两无重叠
  const nodes: ThinkingGraphState['nodes'] = [
    { id: 'r0', kind: 'issue', label: '根节点', parent_id: null },
  ];
  const edges: ThinkingGraphState['edges'] = [];
  for (let i = 1; i < 180; i += 1) {
    const pid = i <= 6 ? 'r0' : `n_${Math.floor((i - 1) / 3)}`;
    nodes.push({ id: `n_${i}`, kind: 'fact', label: `节点 ${i}`, parent_id: pid });
    edges.push({ id: `e_${pid}_n_${i}`, from: pid, to: `n_${i}`, relation: '展开' });
  }
  const radial = computeAutoForestLayout({ nodes, edges }, 'radial', undefined, 'semantic_kind');
  assert.equal(radial.autoCoords.size, 180);
  const coords = Array.from(radial.autoCoords.values());
  for (let i = 0; i < coords.length; i += 1) {
    const a = coords[i]!;
    assert.ok(Number.isFinite(a.x) && Number.isFinite(a.y));
    for (let j = i + 1; j < coords.length; j += 1) {
      const b = coords[j]!;
      const overlapX = 248 - Math.abs(a.x - b.x);
      const overlapY = 108 - Math.abs(a.y - b.y);
      assert.ok(!(overlapX > 2 && overlapY > 2), `节点重叠: (${a.x},${a.y}) vs (${b.x},${b.y})`);
    }
  }
});
