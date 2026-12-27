import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import * as graphNavigation from './graphNavigation.ts';
import {
  areNodesReadableInSafeViewport,
  CARD_WIDTH,
  computeSafeFitAllViewport,
  computeTargetPositions,
  type SafeViewportPadding,
} from './layout.ts';
import {
  type NodeSize,
  type ThinkingGraphState,
  updateNodeFieldsClient,
} from './types.ts';

function assertNoCardOverlap(
  coords: Record<string, { x: number; y: number }>,
  ids: readonly string[],
  measured: Record<string, NodeSize> | undefined,
  minGap = 16,
): void {
  for (let i = 0; i < ids.length; i += 1) {
    const idA = ids[i]!;
    const posA = coords[idA];
    assert.ok(posA, `missing position for ${idA}`);
    const wA = measured?.[idA]?.width ?? CARD_WIDTH;
    const hA = measured?.[idA]?.height ?? 96;
    for (let j = i + 1; j < ids.length; j += 1) {
      const idB = ids[j]!;
      const posB = coords[idB];
      assert.ok(posB, `missing position for ${idB}`);
      const wB = measured?.[idB]?.width ?? CARD_WIDTH;
      const hB = measured?.[idB]?.height ?? 96;
      const gapX = Math.max(posB.x - (posA.x + wA), posA.x - (posB.x + wB));
      const gapY = Math.max(posB.y - (posA.y + hA), posA.y - (posB.y + hB));
      assert.ok(
        gapX >= minGap || gapY >= minGap,
        `cards ${idA} and ${idB} overlap or are too close (gapX=${gapX.toFixed(1)}, gapY=${gapY.toFixed(1)})`,
      );
    }
  }
}

test('BUG-36f765-R3-4: search/filter/lineage masks stay strictly separate from rollback archive preview and never show 将归档', () => {
  // 1) 纯函数分离契约：computeCanvasMaskState 必须把归档预览遮罩与检索/聚光淡化严格拆分为独立集合
  assert.equal(
    typeof (graphNavigation as Record<string, unknown>).computeCanvasMaskState,
    'function',
    'expected computeCanvasMaskState helper to be exported from graphNavigation.ts',
  );
  const computeCanvasMaskState = (
    graphNavigation as unknown as {
      computeCanvasMaskState: (input: {
        graph: ThinkingGraphState;
        previewDimmedNodeIds?: ReadonlySet<string>;
        previewTargetNodeIds?: ReadonlySet<string>;
        navHasFilter: boolean;
        navMatches: readonly { id: string }[];
        lineageNodeIds?: ReadonlySet<string> | null;
      }) => {
        archiveDimmedIds: ReadonlySet<string>;
        archiveTargetIds: ReadonlySet<string>;
        filterDimmedIds: ReadonlySet<string>;
        filterTargetIds: ReadonlySet<string>;
        radarHighlightedIds: ReadonlySet<string>;
      };
    }
  ).computeCanvasMaskState;

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '边界公式检查', parent_id: null },
      { id: 'n2', kind: 'fact', label: '空公式', parent_id: 'n1' },
      { id: 'n3', kind: 'formula', label: '截断宏错误', latex: 'E = \\fr', parent_id: 'n1' },
      { id: 'f_formula_2', kind: 'formula', label: '合法长公式', latex: 'E = mc^2', parent_id: null },
    ],
    edges: [],
  };

  // 检索态（无检查点回滚预览）：不得把未命中卡片放进 archiveDimmedIds
  const searchMask = computeCanvasMaskState({
    graph,
    previewDimmedNodeIds: new Set(),
    previewTargetNodeIds: new Set(),
    navHasFilter: true,
    navMatches: [{ id: 'n3' }],
    lineageNodeIds: null,
  });
  assert.deepEqual(Array.from(searchMask.archiveDimmedIds), []);
  assert.deepEqual(Array.from(searchMask.filterTargetIds), ['n3']);
  assert.deepEqual(
    Array.from(searchMask.filterDimmedIds).sort(),
    ['f_formula_2', 'n1', 'n2'],
  );
  assert.deepEqual(Array.from(searchMask.radarHighlightedIds), ['n3']);

  // 因果聚光态（无检查点回滚预览）：同样不得写入 archiveDimmedIds
  const lineageMask = computeCanvasMaskState({
    graph,
    previewDimmedNodeIds: new Set(),
    previewTargetNodeIds: new Set(),
    navHasFilter: false,
    navMatches: [],
    lineageNodeIds: new Set(['n1', 'n2']),
  });
  assert.deepEqual(Array.from(lineageMask.archiveDimmedIds), []);
  assert.deepEqual(
    Array.from(lineageMask.filterDimmedIds).sort(),
    ['f_formula_2', 'n3'],
  );

  // 检查点回滚预览态：仅此时填充 archiveDimmedIds，且优先于检索淡化
  const rollbackMask = computeCanvasMaskState({
    graph,
    previewDimmedNodeIds: new Set(['f_formula_2']),
    previewTargetNodeIds: new Set(['n1', 'n2', 'n3']),
    navHasFilter: true,
    navMatches: [{ id: 'n3' }],
    lineageNodeIds: null,
  });
  assert.deepEqual(Array.from(rollbackMask.archiveDimmedIds), ['f_formula_2']);
  assert.deepEqual(Array.from(rollbackMask.archiveTargetIds).sort(), ['n1', 'n2', 'n3']);
  assert.deepEqual(Array.from(rollbackMask.filterDimmedIds), []);

  // 2) 组件接线：ThinkingGraphPane 关闭寻卡（包括 CanvasCognitiveNavigator 内 Esc 与 ×）必须清空检索词、预设筛选与匹配下标
  const paneSrc = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  const cardSrc = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  const edgeSrc = fs.readFileSync(new URL('./ThinkingEdge.tsx', import.meta.url), 'utf8');

  assert.doesNotMatch(
    paneSrc,
    /effectivePreviewDimmedIds/,
    'ThinkingGraphPane must not merge search/lineage dimming into effectivePreviewDimmedIds',
  );
  assert.match(
    paneSrc,
    /computeCanvasMaskState\(/,
    'ThinkingGraphPane should delegate archive vs filter masking to computeCanvasMaskState',
  );
  assert.match(
    paneSrc,
    /isPreviewDimmed:\s*Boolean\(canvasMask\.archiveDimmedIds\.has\(node\.id\)\)/,
    'ThinkingCardNode isPreviewDimmed must come strictly from archiveDimmedIds',
  );
  assert.match(
    paneSrc,
    /isFilterDimmed:\s*Boolean\(canvasMask\.filterDimmedIds\.has\(node\.id\)\)/,
    'ThinkingCardNode must receive separate isFilterDimmed flag for search/lineage dimming',
  );
  assert.match(
    paneSrc,
    /clearAndCloseNav[\s\S]*?setNavOpen\(false\)[\s\S]*?setNavQuery\(''\)[\s\S]*?setNavPreset\('all'\)[\s\S]*?setNavMatchIdx\(0\)/,
    'closing CanvasCognitiveNavigator must clear navQuery, navPreset, and navMatchIdx',
  );
  assert.match(
    paneSrc,
    /onClose=\{clearAndCloseNav\}/,
    'CanvasCognitiveNavigator onClose must invoke clearAndCloseNav so Escape inside search input leaves zero residual filter',
  );
  assert.match(
    cardSrc,
    /data-filter-dimmed=\{isFilterDimmed\s*\?\s*'true'\s*:\s*'false'\}/,
    'ThinkingCardNode must expose data-filter-dimmed separately from data-preview-dimmed',
  );
  assert.match(
    cardSrc,
    /\{isPreviewDimmed\s*\?\s*\(\s*<span className="tg-archive-preview-chip">将归档<\/span>/,
    '将归档 chip must remain strictly gated by rollback-only isPreviewDimmed',
  );
  assert.match(
    edgeSrc,
    /isFilterDimmed/,
    'ThinkingEdge must accept separate isFilterDimmed flag',
  );
});

test('BUG-36f765-R3-5: horizontal and vertical multi-root forests wrap into readable 2D grids without single-column/single-row collapse', () => {
  const container = { width: 1440, height: 900 };
  const safeInsets: SafeViewportPadding = { top: 116, right: 36, bottom: 108, left: 440 };

  // 场景 1：2026-10-03 同构 8 根异构卡片（5 张普通 + 3 张公式卡，高度约 160-196px）
  const forest8: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '复盘与梳理', parent_id: null },
      { id: 'n2', kind: 'fact', label: '问题与背景', parent_id: null },
      { id: 'n3', kind: 'fact', label: '技术复盘', parent_id: null },
      { id: 'n4', kind: 'option', label: '解决方案建议', parent_id: null },
      { id: 'n5', kind: 'formula', label: '显存上界推导', parent_id: null, latex: 'L \\le \\sqrt{M}' },
      { id: 'f1', kind: 'formula', label: '序列长度满足', parent_id: null, latex: 'L \\le \\sqrt{\\frac{2M}{d_h}}' },
      { id: 'f2', kind: 'formula', label: '缩放系数', parent_id: null, latex: '\\alpha = \\frac{1}{\\sqrt{d_k}}' },
      { id: 'f3', kind: 'formula', label: '总显存占用', parent_id: null, latex: 'M_{total} \\le 48' },
    ],
    edges: [],
  };
  const measured8: Record<string, NodeSize> = {
    n1: { width: CARD_WIDTH, height: 144 },
    n2: { width: CARD_WIDTH, height: 148 },
    n3: { width: CARD_WIDTH, height: 148 },
    n4: { width: CARD_WIDTH, height: 164 },
    n5: { width: CARD_WIDTH, height: 184 },
    f1: { width: CARD_WIDTH, height: 176 },
    f2: { width: CARD_WIDTH, height: 176 },
    f3: { width: CARD_WIDTH, height: 184 },
  };
  const ids8 = forest8.nodes.map((n) => n.id);

  // 横向布局：不得退化为单列垂直针状线（曾低至 28%）；应形成 >= 2 列多行二维网格，适配缩放 >= 0.70
  const horizPos = computeTargetPositions(forest8, 'horizontal', {}, measured8);
  assertNoCardOverlap(horizPos, ids8, measured8, 24);
  const horizXs = new Set(ids8.map((id) => Math.round(horizPos[id]!.x / 10)));
  const horizYs = new Set(ids8.map((id) => Math.round(horizPos[id]!.y / 10)));
  assert.ok(horizXs.size >= 2, `expected >= 2 columns in 8-root horizontal forest, got ${horizXs.size}`);
  assert.ok(horizYs.size >= 2, `expected >= 2 rows in 8-root horizontal forest, got ${horizYs.size}`);
  const horizVp = computeSafeFitAllViewport(ids8, horizPos, measured8, container, safeInsets);
  assert.ok(horizVp && horizVp.zoom >= 0.7, `expected 8-root horizontal fit zoom >= 0.70, got ${horizVp?.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(ids8, horizPos, measured8, horizVp, container, safeInsets, 0.7, 1),
    true,
  );

  // 纵向布局：不得退化为单行水平长蛇（曾低至 52%）；应折为 >= 2 行二维网格，适配缩放 >= 0.70
  const vertPos = computeTargetPositions(forest8, 'vertical', {}, measured8);
  assertNoCardOverlap(vertPos, ids8, measured8, 24);
  const vertXs = new Set(ids8.map((id) => Math.round(vertPos[id]!.x / 10)));
  const vertYs = new Set(ids8.map((id) => Math.round(vertPos[id]!.y / 10)));
  assert.ok(vertXs.size >= 2, `expected >= 2 columns in 8-root vertical forest, got ${vertXs.size}`);
  assert.ok(vertYs.size >= 2, `expected >= 2 rows in 8-root vertical forest, got ${vertYs.size}`);
  const vertVp = computeSafeFitAllViewport(ids8, vertPos, measured8, container, safeInsets);
  assert.ok(vertVp && vertVp.zoom >= 0.7, `expected 8-root vertical fit zoom >= 0.70, got ${vertVp?.zoom}`);

  // 场景 2：2026-10-11 同构 4 根异构森林（1 棵 3 子节点主树 + 3 张独立公式卡）
  const forest4: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '实时协作引擎选型', parent_id: null },
      { id: 'a1', kind: 'option', label: '方案 A: Yjs CRDT', parent_id: 'r1' },
      { id: 'b1', kind: 'option', label: '方案 B: ShareDB OT', parent_id: 'r1' },
      { id: 'c1', kind: 'formula', label: '收敛速率推导', parent_id: 'r1', latex: 'R_T / T' },
      { id: 'f1', kind: 'formula', label: '步长为', parent_id: null, latex: '\\eta = 1/\\sqrt{T}' },
      { id: 'f2', kind: 'formula', label: 'Lipschitz 常数', parent_id: null, latex: 'L \\le \\beta' },
      { id: 'f3', kind: 'formula', label: '平均遗憾满足', parent_id: null, latex: 'R_T/T \\le C' },
    ],
    edges: [
      { id: 'e1', from: 'r1', to: 'a1', relation: '方案' },
      { id: 'e2', from: 'r1', to: 'b1', relation: '方案' },
      { id: 'e3', from: 'r1', to: 'c1', relation: '推导' },
    ],
  };
  const measured4 = Object.fromEntries(
    forest4.nodes.map((n) => [n.id, { width: CARD_WIDTH, height: n.kind === 'formula' ? 168 : 136 }]),
  );
  const ids4 = forest4.nodes.map((n) => n.id);
  const vert4Pos = computeTargetPositions(forest4, 'vertical', {}, measured4);
  assertNoCardOverlap(vert4Pos, ids4, measured4, 24);
  const vert4Vp = computeSafeFitAllViewport(ids4, vert4Pos, measured4, container, safeInsets);
  assert.ok(vert4Vp && vert4Vp.zoom >= 0.72, `expected 4-root vertical fit zoom >= 0.72, got ${vert4Vp?.zoom}`);

  // 场景 3：3 根森林在横向布局下也应二维折行而非单列直排
  const forest3: ThinkingGraphState = {
    nodes: [
      { id: 'h1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'h2', kind: 'fact', label: '主题二', parent_id: null },
      { id: 'h3', kind: 'formula', label: '主题三', parent_id: null, latex: 'E=mc^2' },
    ],
    edges: [],
  };
  const ids3 = forest3.nodes.map((n) => n.id);
  const horiz3Pos = computeTargetPositions(forest3, 'horizontal', {});
  assertNoCardOverlap(horiz3Pos, ids3, undefined, 24);
  const horiz3Xs = new Set(ids3.map((id) => Math.round(horiz3Pos[id]!.x / 10)));
  assert.ok(horiz3Xs.size >= 2, `expected >= 2 columns in 3-root horizontal forest, got ${horiz3Xs.size}`);
});

test('BUG-36f765-R3-6: clearing formula LaTeX on an existing formula card auto-downgrades kind to fact and clears default formula tag/icon/relation', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'root', kind: 'issue', label: '误差上界推导', parent_id: null, origin: 'body' },
      {
        id: 'f_formula_3',
        kind: 'formula',
        tag: '核心公式',
        icon: '∑',
        label: '则总误差满足',
        latex: 'E = \\sum_{i=1}^N x_i',
        parent_id: 'root',
        origin: 'body',
      },
      {
        id: 'f_custom',
        kind: 'formula',
        tag: '注意力缩放',
        icon: '🧮',
        label: '缩放因子',
        latex: '\\frac{1}{\\sqrt{d_k}}',
        parent_id: 'root',
        origin: 'node_input',
      },
    ],
    edges: [
      { id: 'e_f3', from: 'root', to: 'f_formula_3', relation: '公式推导', edge_kind: 'tree' },
      { id: 'e_fc', from: 'root', to: 'f_custom', relation: '公式推导', edge_kind: 'tree' },
    ],
  };

  // 1) 源码模式清空 latex（传 null）并保持原 kind='formula' 提交保存 → 自动降级为 fact，移除 latex/默认公式标签/∑图标，默认边改为「补充知识」
  const cleared = updateNodeFieldsClient(graph, 'f_formula_3', {
    label: '则总误差满足',
    latex: null,
    kind: 'formula',
  });
  assert.equal(cleared.changed, true);
  assert.equal(cleared.updatedNode?.kind, 'fact');
  assert.equal('latex' in (cleared.updatedNode ?? {}), false);
  assert.equal(cleared.updatedNode?.tag, undefined);
  assert.equal(cleared.updatedNode?.icon, undefined);
  assert.equal(cleared.graph.edges.find((e) => e.id === 'e_f3')?.relation, '补充知识');

  // 2) 只剩定界符 "$$" 或空白时同样视为空公式并自动降级；自定义领域标签与图标保留不被误抹
  const clearedDelim = updateNodeFieldsClient(cleared.graph, 'f_custom', {
    label: '缩放因子',
    latex: '  $$  ',
    kind: 'formula',
  });
  assert.equal(clearedDelim.updatedNode?.kind, 'fact');
  assert.equal('latex' in (clearedDelim.updatedNode ?? {}), false);
  assert.equal(clearedDelim.updatedNode?.tag, '注意力缩放');
  assert.equal(clearedDelim.updatedNode?.icon, '🧮');

  // 3) 若用户是从 fact 主动切换为 formula 准备稍后输入公式，则不得被提前强制降级回 fact
  const factGraph: ThinkingGraphState = {
    nodes: [{ id: 'f_new', kind: 'fact', label: '待写公式项', parent_id: null, origin: 'node_input' }],
    edges: [],
  };
  const switchedToFormula = updateNodeFieldsClient(factGraph, 'f_new', {
    label: '待写公式项',
    kind: 'formula',
    latex: null,
  });
  assert.equal(switchedToFormula.updatedNode?.kind, 'formula');

  // 4) NodeFocusBar 必须向用户提示清空公式保存后将转为「事实」卡片，并在提交前归一化 LaTeX
  const focusBarSrc = fs.readFileSync(new URL('./NodeFocusBar.tsx', import.meta.url), 'utf8');
  assert.match(
    focusBarSrc,
    /tg-focus-formula-downgrade-hint/,
    'NodeFocusBar should render inline hint when clearing an existing formula',
  );
  assert.match(
    focusBarSrc,
    /latex:\s*normalizedEditLatex\s*\|\|\s*null/,
    'NodeFocusBar handleSaveCard should pass normalizedEditLatex || null',
  );
});
