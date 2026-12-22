// node tests/test-thinking-canvas.mjs — 思考画布解析物理弹簧、横向思维导图排版与空间键盘导航单元测试。
import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const esbuildPath = path.join(root, 'frontend/node_modules/esbuild/lib/main.js');
const { build } = await import(pathToFileURL(esbuildPath).href);

const bundleResult = await build({
  stdin: {
    contents: `
      export { stepAnalyticalSpring1D, SPRING_OMEGA, SPRING_DAMPING_RATIO } from './frontend/src/features/thinking/useSpringPositions.ts';
      export {
        CARD_WIDTH,
        CARD_HEIGHT,
        computeAutoForestLayout,
        applyPinnedPositions,
        computeTargetPositions,
        computeOutgoingPortCollapseTarget,
      } from './frontend/src/features/thinking/layout.ts';
      export { resolveSpatialNeighbor, resolveSelectionAfterDelete } from './frontend/src/features/thinking/treeNavigation.ts';
      export {
        codePointToUtf16Offset,
        utf16OffsetToCodePoint,
        verifyCodePointEvidence,
        verifyCodePointEvidenceFromPoints,
        countSolidDescendants,
        computeDeleteNodeImpact,
      } from './frontend/src/features/thinking/types.ts';
      export {
        isValidIsoCalendarDate,
        normalizeThinkingRoute,
      } from './frontend/src/features/writing/storageKeys.ts';
    `,
    resolveDir: root,
    loader: 'ts',
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'neutral',
  treeShaking: true,
  plugins: [
    {
      name: 'stub-react',
      setup(b) {
        b.onResolve({ filter: /^react$/ }, () => ({ path: 'react', namespace: 'stub' }));
        b.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({
          contents: 'export const useEffect = () => {}; export const useRef = () => ({}); export const useState = () => [];',
        }));
      },
    },
  ],
});

const code = bundleResult.outputFiles[0].text;
const mod = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);

const {
  stepAnalyticalSpring1D,
  CARD_WIDTH,
  CARD_HEIGHT,
  computeAutoForestLayout,
  applyPinnedPositions,
  computeTargetPositions,
  computeOutgoingPortCollapseTarget,
  resolveSpatialNeighbor,
  resolveSelectionAfterDelete,
  verifyCodePointEvidenceFromPoints,
  countSolidDescendants,
  computeDeleteNodeImpact,
} = mod;

// 1. 精确闭合解析谐振子：60Hz vs 120Hz vs 非均匀帧步长的半群帧率无关性（误差 < 1e-11）与无超调单调收敛
{
  const dt60 = 1 / 60;
  const dt120 = 1 / 120;
  let s60 = { pos: 40, vel: -220 };
  let s120 = { pos: 40, vel: -220 };
  const target = 360;

  for (let frame = 0; frame < 18; frame += 1) {
    s60 = stepAnalyticalSpring1D(s60.pos, s60.vel, target, dt60);
    s120 = stepAnalyticalSpring1D(s120.pos, s120.vel, target, dt120);
    s120 = stepAnalyticalSpring1D(s120.pos, s120.vel, target, dt120);
    assert(
      Math.abs(s60.pos - s120.pos) < 1e-11,
      `第 ${frame} 帧 60Hz 与 120Hz 位置偏差过大：${Math.abs(s60.pos - s120.pos)}`,
    );
    assert(
      Math.abs(s60.vel - s120.vel) < 1e-10,
      `第 ${frame} 帧 60Hz 与 120Hz 速度偏差过大：${Math.abs(s60.vel - s120.vel)}`,
    );
  }

  // 初速为 0 从 0 -> 300 推进：在 ζ = 0.94 下第一半周期绝不反向炸飞，300ms 内平滑逼近目标
  let s = { pos: 0, vel: 0 };
  let maxOvershoot = 0;
  for (let i = 0; i < 60; i += 1) {
    s = stepAnalyticalSpring1D(s.pos, s.vel, 300, dt120);
    maxOvershoot = Math.max(maxOvershoot, s.pos - 300);
  }
  assert(Math.abs(s.pos - 300) < 0.25, `500ms 后应已收敛至目标：pos=${s.pos}`);
  assert(maxOvershoot < 1.2, `ζ=0.94 过冲必须极微小（<1.2px），实际=${maxOvershoot}`);
}

// 2. 横向（自左向右）思维导图排版：X 随层级严格递增、高卡片动态避让不重叠、多主题树纵向堆叠且左对齐
{
  const graph = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '核心议题 1', parent_id: null },
      { id: 'c1', kind: 'option', label: '方案甲（展开高卡片）', parent_id: 'r1' },
      { id: 'c2', kind: 'option', label: '方案乙', parent_id: 'r1' },
      { id: 'g1', kind: 'pro', label: '方案甲优势', parent_id: 'c1' },
      { id: 'r2', kind: 'issue', label: '独立议题 2', parent_id: null },
      { id: 'r2_c1', kind: 'action', label: '行动项', parent_id: 'r2' },
    ],
    edges: [],
  };
  const measured = {
    c1: { width: CARD_WIDTH, height: 340 },
    c2: { width: CARD_WIDTH, height: 120 },
  };

  const autoForest = computeAutoForestLayout(graph, 'horizontal', measured);
  const pos = applyPinnedPositions(graph.nodes, autoForest, {});
  const directPos = computeTargetPositions(graph, 'horizontal', {}, measured);
  assert.deepEqual(pos, directPos, '两段式解耦排版结果应与 computeTargetPositions 完全一致');

  // 横向流向：父在左、子在右、孙更右
  assert(pos.c1.x > pos.r1.x + CARD_WIDTH, `子节点应在父节点右侧：r1.x=${pos.r1.x}, c1.x=${pos.c1.x}`);
  assert(pos.g1.x > pos.c1.x + CARD_WIDTH, `孙节点应在子节点右侧：c1.x=${pos.c1.x}, g1.x=${pos.g1.x}`);

  // 同级高卡片 c1(340px) 与 c2(120px) 纵向绝不重叠
  const c1Bottom = pos.c1.y + measured.c1.height;
  assert(pos.c2.y >= c1Bottom + 16, `高卡片动态纵向避让失败：c1Bottom=${c1Bottom}, c2.y=${pos.c2.y}`);

  // 多主题树纵向排列且根节点 X 左对齐
  assert.equal(pos.r1.x, pos.r2.x, '横向森林的多棵树根节点应左对齐');
  assert(pos.r2.y > pos.c2.y + measured.c2.height, '第二棵主题树应排在第一棵树下方且无重叠');

  // 出流端口折叠目标锚点校验（考虑子卡自身宽高的内缩吸附点）
  const portH = computeOutgoingPortCollapseTarget({ x: 100, y: 200 }, 'horizontal', { width: 248, height: 120 });
  assert.equal(portH.x, Number((100 + 248 * 0.42).toFixed(1)));
  const portV = computeOutgoingPortCollapseTarget({ x: 100, y: 200 }, 'vertical', { width: 248, height: 120 });
  assert.equal(portV.y, Number((200 + 120 * 0.36).toFixed(1)));

  // 3. 空间键盘拓扑导航校验（横向 & 纵向 & 跨树锥体回退）
  assert.equal(resolveSpatialNeighbor(graph, pos, 'r1', 'ArrowRight', 'horizontal', measured), 'c1');
  assert.equal(resolveSpatialNeighbor(graph, pos, 'c1', 'ArrowDown', 'horizontal', measured), 'c2');
  assert.equal(resolveSpatialNeighbor(graph, pos, 'c2', 'ArrowUp', 'horizontal', measured), 'c1');
  assert.equal(resolveSpatialNeighbor(graph, pos, 'c2', 'ArrowLeft', 'horizontal', measured), 'r1');
  assert.equal(resolveSpatialNeighbor(graph, pos, 'c1', 'ArrowRight', 'horizontal', measured), 'g1');
  // 从第一棵树根节点向下按 ArrowDown 可跨树跳到下方第二棵树根节点 r2
  assert.equal(resolveSpatialNeighbor(graph, pos, 'r1', 'ArrowDown', 'horizontal', measured), 'r2');

  const vPos = computeTargetPositions(graph, 'vertical', {}, measured);
  assert.equal(resolveSpatialNeighbor(graph, vPos, 'r1', 'ArrowDown', 'vertical', measured), 'c1');
  assert.equal(resolveSpatialNeighbor(graph, vPos, 'c1', 'ArrowRight', 'vertical', measured), 'c2');
  assert.equal(resolveSpatialNeighbor(graph, vPos, 'c2', 'ArrowUp', 'vertical', measured), 'r1');
  // 横向根节点按 ArrowLeft 与纵向根节点按 ArrowUp 保持原地，不误跳入其他主题树子节点
  assert.equal(resolveSpatialNeighbor(graph, pos, 'r2', 'ArrowLeft', 'horizontal', measured), null);
  assert.equal(resolveSpatialNeighbor(graph, vPos, 'r2', 'ArrowUp', 'vertical', measured), null);

  // 键盘删卡连续承接：删 c1 移交同级 c2；删唯一子卡 g1 回退父卡 c1；O(N) 子孙统计准确
  assert.equal(countSolidDescendants(graph, 'r1'), 3);
  assert.equal(resolveSelectionAfterDelete(graph, pos, 'c1', 'horizontal', false, measured), 'c2');
  assert.equal(resolveSelectionAfterDelete(graph, pos, 'g1', 'horizontal', false, measured), 'c1');
  const impact = computeDeleteNodeImpact(graph, 'c1', false);
  assert.equal(impact.removedIds.has('c1'), true);
  assert.equal(impact.promotedIds.has('g1'), true);
}

// 4. Unicode code point 证据单遍切片校验（含 Emoji 代理对）
{
  const raw = '今日复盘🚀核心突破：离线推理稳如磐石';
  const points = Array.from(raw);
  assert.equal(
    verifyCodePointEvidenceFromPoints(points, {
      start: 5,
      end: 9,
      quote: '核心突破',
      source_type: 'diary_body',
    }),
    true,
  );
  assert.equal(
    verifyCodePointEvidenceFromPoints(points, {
      start: 5,
      end: 9,
      quote: '核心突围',
      source_type: 'diary_body',
    }),
    false,
  );
}

// 5) 真实日历日期合法性校验与 Unicode Code Point <-> UTF-16 双向换算（含 Emoji / 扩展汉字）
{
  const {
    isValidIsoCalendarDate,
    normalizeThinkingRoute,
    codePointToUtf16Offset,
    utf16OffsetToCodePoint,
    verifyCodePointEvidence,
  } = mod;
  assert.equal(isValidIsoCalendarDate('2024-02-29'), true);
  assert.equal(isValidIsoCalendarDate('2026-12-20'), true);
  assert.equal(isValidIsoCalendarDate('2026-02-29'), false);
  assert.equal(isValidIsoCalendarDate('2026-02-31'), false);
  assert.equal(isValidIsoCalendarDate('2026-99-99'), false);
  assert.equal(normalizeThinkingRoute('/write?date=2024-02-29'), '/write?date=2024-02-29');
  assert.equal(normalizeThinkingRoute('/write?date=2026-02-31'), null);
  assert.equal(normalizeThinkingRoute('/write?board=board-demo_123'), '/write?board=board-demo_123');

  const mixed = '前沿🧪与𠀀推演📐锚点';
  const points = Array.from(mixed);
  for (let cp = 0; cp <= points.length; cp += 1) {
    const u16 = codePointToUtf16Offset(mixed, cp);
    assert.equal(utf16OffsetToCodePoint(mixed, u16), cp);
    assert.equal(mixed.slice(0, u16), points.slice(0, cp).join(''));
  }
  const verified = verifyCodePointEvidence(mixed, {
    start: 3,
    end: 7,
    quote: '与𠀀推演',
    source_type: 'diary_body',
  });
  assert.ok(verified);
  assert.equal(mixed.slice(verified.utf16Start, verified.utf16End), '与𠀀推演');
}

// 4. document_order 同级排序校验（概念拆解/公式推导按 evidence.start 升序，ghost_question 置末）
{
  const orderGraph = {
    nodes: [
      { id: 'root', kind: 'issue', label: '注意力机制', parent_id: null },
      { id: 'conc', kind: 'conclusion', label: '结论（来自第 4 段）', parent_id: 'root', evidence: { start: 200, end: 210, quote: '结论' } },
      { id: 'fact1', kind: 'fact', label: '前置知识（来自第 1 段）', parent_id: 'root', evidence: { start: 10, end: 20, quote: '前置' } },
      { id: 'ghost', kind: 'ghost_question', label: '待思考盲点', parent_id: 'root' },
      { id: 'fact2', kind: 'fact', label: '推导步骤（来自第 2 段）', parent_id: 'root', evidence: { start: 80, end: 90, quote: '推导' } },
    ],
    edges: [],
  };
  const docForest = computeAutoForestLayout(orderGraph, 'horizontal', {}, 'document_order');
  const docPos = applyPinnedPositions(orderGraph.nodes, docForest, {});
  assert(docPos.fact1.y < docPos.fact2.y, 'document_order 下前置知识应排在推导步骤之前');
  assert(docPos.fact2.y < docPos.conc.y, 'document_order 下推导步骤应排在结论之前');
  assert(docPos.conc.y < docPos.ghost.y, 'document_order 下 ghost_question 应排在最末');

  const semForest = computeAutoForestLayout(orderGraph, 'horizontal', {}, 'semantic_kind');
  const semPos = applyPinnedPositions(orderGraph.nodes, semForest, {});
  assert(semPos.conc.y < semPos.fact1.y, 'semantic_kind 下 conclusion 应置顶排在 fact 之前');
}

console.log('thinking canvas physics, horizontal layout & spatial navigation ok');
