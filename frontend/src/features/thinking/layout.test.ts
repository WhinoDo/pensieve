import assert from 'node:assert/strict';
import test from 'node:test';
import {
  areNodesReadableInSafeViewport,
  CARD_HEIGHT,
  CARD_WIDTH,
  clearPinsInLayout,
  computeBalancedAutoViewport,
  computeFocusViewport,
  computeFullscreenSafeInsets,
  computeRadarExclusionRect,
  computeSafeFitAllViewport,
  computeTargetPositions,
  createEmptyPinnedPositionsByLayout,
  DEFAULT_FULLSCREEN_SAFE_INSETS,
  extractRemovedPinsByLayout,
  filterVisibleGraph,
  FOREST_RADIAL_GAP,
  FOREST_TREE_GAP,
  getPinnedPositionsForLayout,
  mergePinnedPositionsByLayout,
  prunePinnedPositionsByLayout,
  resolveSiblingSpringClearance,
  setPinnedPositionInLayout,
  shouldAutoSettleFitAfterGeneration,
  unlockPinInLayout,
} from './layout.ts';
import { pruneGraphForText } from './prune.ts';
import {
  applyGraphOpClient,
  countSolidDescendants,
  serializeGraphForWire,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';
import {
  clampWheelAnchor,
  computeSubSliceAngles,
  computeTwoTierWheelHit,
  computeWheelSafeBand,
  computeWheelSector,
  roundedWedgePath,
  WHEEL_DEADZONE_R,
  WHEEL_HALF_GAP_PX,
  WHEEL_OUTER_CLAMP_MARGIN,
  WHEEL_R2_IN,
  WHEEL_R2_LABEL,
  WHEEL_R2_OUT,
  WHEEL_RC_IN,
  WHEEL_RC_OUT,
  WHEEL_RING2_ENTER_R,
  WHEEL_RING2_EXIT_R,
  WHEEL_R_IN,
  WHEEL_R_LABEL,
  WHEEL_R_OUT,
} from './wheelGeometry.ts';

function horizontalBounds(
  coords: Record<string, { x: number; y: number }>,
  ids: readonly string[],
): { minX: number; maxX: number } {
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  for (const id of ids) {
    const pos = coords[id];
    assert.ok(pos, `missing position for ${id}`);
    minX = Math.min(minX, pos.x);
    maxX = Math.max(maxX, pos.x + CARD_WIDTH);
  }
  return { minX, maxX };
}

test('vertical multi-root forest anchors left tree with zero drift and clear island gap', () => {
  const tree1Ids = ['n1', 'n2', 'n3', 'n4', 'n5'] as const;
  const tree1Only: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '开发 Pensieve Demo', parent_id: null },
      { id: 'n2', kind: 'action', label: '跑通输入输出', parent_id: 'n1' },
      { id: 'n3', kind: 'action', label: '学习 SGLang', parent_id: 'n1' },
      { id: 'n4', kind: 'action', label: '与 ysy 交流', parent_id: 'n1' },
      { id: 'n5', kind: 'action', label: '同步岗位信息', parent_id: 'n1' },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '行动计划' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '行动计划' },
      { id: 'e14', from: 'n1', to: 'n4', relation: '行动计划' },
      { id: 'e15', from: 'n1', to: 'n5', relation: '行动计划' },
    ],
  };
  const posSingle = computeTargetPositions(tree1Only, 'vertical', {});
  const bounds1 = horizontalBounds(posSingle, tree1Ids);

  // 新增第二棵独立主题树（单根）→ 左树坐标纹丝不动，新树以 FOREST_TREE_GAP 排在右侧
  const withSecondRoot: ThinkingGraphState = {
    nodes: [
      ...tree1Only.nodes,
      { id: 'n6', kind: 'issue', label: '对比 Antigravity 与 Codex', parent_id: null },
    ],
    edges: [...tree1Only.edges],
  };
  const posTwoRoots = computeTargetPositions(withSecondRoot, 'vertical', {});
  for (const id of tree1Ids) {
    assert.deepEqual(posTwoRoots[id], posSingle[id], `tree 1 node ${id} drifted when root 2 appeared`);
  }
  const n6Pos = posTwoRoots['n6'];
  assert.ok(n6Pos);
  assert.equal(n6Pos.y, 0);
  assert.ok(Math.abs(n6Pos.x - (bounds1.maxX + FOREST_TREE_GAP)) <= 0.2);

  // 第二棵树继续长出 3 个子节点 → 左树依然零漂移，两树包围盒保持 FOREST_TREE_GAP
  const withSecondTreeGrown: ThinkingGraphState = {
    nodes: [
      ...withSecondRoot.nodes,
      { id: 'n7', kind: 'option', label: 'Antigravity', parent_id: 'n6' },
      { id: 'n8', kind: 'option', label: 'Codex', parent_id: 'n6' },
      { id: 'n9', kind: 'option', label: 'Claude', parent_id: 'n6' },
    ],
    edges: [
      ...withSecondRoot.edges,
      { id: 'e67', from: 'n6', to: 'n7', relation: '备选路径' },
      { id: 'e68', from: 'n6', to: 'n8', relation: '备选路径' },
      { id: 'e69', from: 'n6', to: 'n9', relation: '备选路径' },
    ],
  };
  const posGrown = computeTargetPositions(withSecondTreeGrown, 'vertical', {});
  for (const id of tree1Ids) {
    assert.deepEqual(posGrown[id], posSingle[id], `tree 1 node ${id} drifted when tree 2 grew`);
  }
  const bounds2 = horizontalBounds(posGrown, ['n6', 'n7', 'n8', 'n9']);
  assert.ok(Math.abs(bounds2.minX - (bounds1.maxX + FOREST_TREE_GAP)) <= 0.2);
});

test('vertical forest computes per-tree level heights independently', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'n2', kind: 'action', label: '任务一', parent_id: 'n1' },
      { id: 'n3', kind: 'issue', label: '主题二（很长的多行卡片）', parent_id: null },
      { id: 'n4', kind: 'fact', label: '背景二', parent_id: 'n3' },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '' },
      { id: 'e34', from: 'n3', to: 'n4', relation: '' },
    ],
  };
  const pos = computeTargetPositions(graph, 'vertical', {}, {
    n1: { width: CARD_WIDTH, height: CARD_HEIGHT },
    n3: { width: CARD_WIDTH, height: 200 },
  });
  assert.equal(pos['n2']?.y, CARD_HEIGHT + 52);
  assert.equal(pos['n4']?.y, 200 + 52);
});

test('radial multi-root forest separates constellations without (0,0) overlap', () => {
  const twoSoloRoots: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'r2', kind: 'issue', label: '主题二', parent_id: null },
    ],
    edges: [],
  };
  const soloPos = computeTargetPositions(twoSoloRoots, 'radial', {});
  const r1 = soloPos['r1'];
  const r2 = soloPos['r2'];
  assert.ok(r1 && r2);
  assert.equal(r1.x, -CARD_WIDTH / 2);
  assert.equal(r2.x, CARD_WIDTH / 2 + FOREST_RADIAL_GAP);
  assert.equal(r1.y, r2.y);

  const twoClusters: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'c1', kind: 'action', label: '行动 1', parent_id: 'r1' },
      { id: 'c2', kind: 'action', label: '行动 2', parent_id: 'r1' },
      { id: 'r2', kind: 'issue', label: '主题二', parent_id: null },
      { id: 'd1', kind: 'option', label: '方案 1', parent_id: 'r2' },
      { id: 'd2', kind: 'option', label: '方案 2', parent_id: 'r2' },
    ],
    edges: [
      { id: 'e1', from: 'r1', to: 'c1', relation: '' },
      { id: 'e2', from: 'r1', to: 'c2', relation: '' },
      { id: 'e3', from: 'r2', to: 'd1', relation: '' },
      { id: 'e4', from: 'r2', to: 'd2', relation: '' },
    ],
  };
  const clusterPos = computeTargetPositions(twoClusters, 'radial', {});
  const b1 = horizontalBounds(clusterPos, ['r1', 'c1', 'c2']);
  const b2 = horizontalBounds(clusterPos, ['r2', 'd1', 'd2']);
  assert.ok(Math.abs(b2.minX - (b1.maxX + FOREST_RADIAL_GAP)) <= 0.2);
});

test('forest preserves root appearance order and keeps cross-tree issue roots independent', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'r_fact', kind: 'fact', label: '先出现的独立记录', parent_id: null },
      { id: 'r_issue', kind: 'issue', label: '后出现的独立议题', parent_id: null },
      { id: 'r_issue_2', kind: 'issue', label: '第三个独立议题', parent_id: null },
    ],
    edges: [
      // 跨主题关联边不应把独立 issue 根节点降级成子节点
      { id: 'e_cross', from: 'r_issue', to: 'r_issue_2', relation: '关联' },
    ],
  };
  const pos = computeTargetPositions(graph, 'vertical', {});
  assert.ok((pos['r_fact']?.x ?? 0) < (pos['r_issue']?.x ?? 0));
  assert.ok((pos['r_issue']?.x ?? 0) < (pos['r_issue_2']?.x ?? 0));
  assert.equal(pos['r_fact']?.y, 0);
  assert.equal(pos['r_issue']?.y, 0);
  assert.equal(pos['r_issue_2']?.y, 0);
});

test('pinned second root keeps exact coordinates and shifts its unpinned children', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'n2', kind: 'issue', label: '主题二', parent_id: null },
      { id: 'n3', kind: 'fact', label: '主题二事实', parent_id: 'n2' },
    ],
    edges: [{ id: 'e23', from: 'n2', to: 'n3', relation: '' }],
  };
  const autoPos = computeTargetPositions(graph, 'vertical', {});
  const pinnedTarget = { x: 960, y: 120 };
  const pinnedPos = computeTargetPositions(graph, 'vertical', { n2: pinnedTarget });

  assert.deepEqual(pinnedPos['n2'], pinnedTarget);
  const autoN2 = autoPos['n2'];
  const autoN3 = autoPos['n3'];
  const pinnedN3 = pinnedPos['n3'];
  assert.ok(autoN2 && autoN3 && pinnedN3);
  assert.ok(Math.abs(pinnedN3.x - (autoN3.x + (pinnedTarget.x - autoN2.x))) <= 0.2);
  assert.ok(Math.abs(pinnedN3.y - (autoN3.y + (pinnedTarget.y - autoN2.y))) <= 0.2);
});

test('filterVisibleGraph collapses descendants and counts hidden nodes without breaking reference_link isolation', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '议题一', parent_id: null, origin: 'body' },
      { id: 's1', kind: 'source', label: '文献源 A', parent_id: 'r1', origin: 'reference' },
      { id: 'd1', kind: 'fact', label: '文献细分 1', parent_id: 's1', origin: 'reference' },
      { id: 'd2', kind: 'fact', label: '文献深层 2', parent_id: 'd1', origin: 'reference' },
      { id: 'r2', kind: 'issue', label: '议题二', parent_id: null, origin: 'body' },
    ],
    edges: [
      { id: 'e_r1_s1', from: 'r1', to: 's1', relation: '参考文献', edge_kind: 'tree' },
      { id: 'e_s1_d1', from: 's1', to: 'd1', relation: '细化', edge_kind: 'tree' },
      { id: 'e_d1_d2', from: 'd1', to: 'd2', relation: '细化', edge_kind: 'tree' },
      { id: 'e_ref_cross', from: 's1', to: 'r2', relation: '支撑引用', edge_kind: 'reference_link' },
    ],
  };

  // reference_link 跨树引用边不得将 r2 降级为 s1 的子节点
  const coords = computeTargetPositions(graph, 'vertical', {});
  assert.equal(coords['r2']?.y, 0);

  // 折叠 s1 后，d1 和 d2 被隐藏，s1 计数为 2
  const collapsed = filterVisibleGraph(graph, new Set(['s1']));
  assert.deepEqual(
    collapsed.graph.nodes.map((n) => n.id),
    ['r1', 's1', 'r2'],
  );
  assert.equal(collapsed.hiddenDescendantCount['s1'], 2);

  // 清空正文时，pruneGraphForText 只删除 body 来源卡片，严禁误删文献源与文献派生子树
  const pruned = pruneGraphForText(graph, '');
  assert.deepEqual(
    pruned.graph.nodes.map((n) => n.id),
    ['s1', 'd1', 'd2'],
  );
  assert.equal(pruned.graph.nodes[0]?.parent_id, null);
});

test('pizza-slice radial wheel geometry, deadzone, hysteresis and viewport clamping', () => {
  const path = roundedWedgePath(
    WHEEL_R_IN,
    WHEEL_R_OUT,
    -90,
    90,
    WHEEL_HALF_GAP_PX,
    WHEEL_RC_OUT,
    WHEEL_RC_IN,
  );
  assert.ok(path.startsWith('M ') && path.endsWith(' Z'));
  assert.ok(!path.includes('NaN'));

  const slices = [{ angleDeg: -90 }, { angleDeg: 0 }, { angleDeg: 90 }, { angleDeg: 180 }];

  // 中心死区内返回 -1（取消态）
  assert.equal(computeWheelSector(0, -12, slices, -1, false), -1);

  // 四个正方位精准命中对应扇片
  assert.equal(computeWheelSector(0, -56, slices, -1, false), 0); // 北：AI 发散
  assert.equal(computeWheelSector(56, 0, slices, -1, false), 1);  // 东：挂载文献
  assert.equal(computeWheelSector(0, 56, slices, -1, false), 2);  // 南：添加节点
  assert.equal(computeWheelSector(-56, 0, slices, -1, false), 3); // 西：折叠/原文

  // ±5° 角度迟滞保护：从北片(-90°)滑到 -42°（刚跨过 -45° 分界线 3°）时仍保持北片，滑到 -38° 才切到东片
  const r = 60;
  const rad42 = (-42 * Math.PI) / 180;
  assert.equal(computeWheelSector(Math.cos(rad42) * r, Math.sin(rad42) * r, slices, 0, false), 0);
  const rad38 = (-38 * Math.PI) / 180;
  assert.equal(computeWheelSector(Math.cos(rad38) * r, Math.sin(rad38) * r, slices, 0, false), 1);

  // 驻留模式下移出外围恢复未选中(-1)，按住滑选模式下快速甩出外围仍锁定目标扇片
  assert.equal(computeWheelSector(0, -140, slices, -1, true), -1);
  assert.equal(computeWheelSector(0, -140, slices, -1, false), 0);

  // 容器边缘夹紧防止轮盘被裁切（单层边距 120px，含二层外环边距 196px）
  assert.deepEqual(clampWheelAnchor(12, 18, 800, 600), { x: 120, y: 120 });
  assert.deepEqual(clampWheelAnchor(792, 595, 800, 600), { x: 680, y: 480 });
  assert.deepEqual(clampWheelAnchor(12, 18, 800, 600, true), { x: 196, y: 196 });
  assert.deepEqual(clampWheelAnchor(792, 595, 800, 600, true), { x: 604, y: 404 });
});

test('expanded tall card (> 240px) pushes child row down without vertical overlap', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'p', kind: 'issue', label: '长文本父节点', parent_id: null },
      { id: 'c', kind: 'fact', label: '下层子节点', parent_id: 'p' },
    ],
    edges: [{ id: 'e_pc', from: 'p', to: 'c', relation: '' }],
  };
  const pos = computeTargetPositions(graph, 'vertical', {}, {
    p: { width: CARD_WIDTH, height: 420 },
    c: { width: CARD_WIDTH, height: CARD_HEIGHT },
  });
  assert.equal(pos['p']?.y, 0);
  assert.equal(pos['c']?.y, 420 + 52);
});

test('computeFocusViewport keeps deep child divergence readable and inside unobstructed safe stage', () => {
  // 构造一棵宽而深的多主题大图（3 棵并列树 + 4 层深层子发散）
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '顶层主题一', parent_id: null },
      { id: 'r1_a', kind: 'option', label: '分支 A', parent_id: 'r1' },
      { id: 'r1_b', kind: 'option', label: '分支 B', parent_id: 'r1' },
      { id: 'r1_c', kind: 'option', label: '分支 C', parent_id: 'r1' },
      { id: 'r2', kind: 'issue', label: '顶层主题二', parent_id: null },
      { id: 'r2_sub', kind: 'fact', label: '中层子节点', parent_id: 'r2' },
      { id: 'd1', kind: 'fact', label: '深层发散细化 1', parent_id: 'r2_sub', stage: 'candidate' },
      { id: 'd2', kind: 'pro', label: '深层发散细化 2', parent_id: 'r2_sub', stage: 'candidate' },
      { id: 'd3', kind: 'con', label: '深层发散细化 3', parent_id: 'r2_sub', stage: 'candidate' },
      { id: 'r3', kind: 'issue', label: '顶层主题三', parent_id: null },
      { id: 'r3_a', kind: 'action', label: '远端节点 1', parent_id: 'r3' },
      { id: 'r3_b', kind: 'action', label: '远端节点 2', parent_id: 'r3' },
    ],
    edges: [],
  };
  const targets = computeTargetPositions(graph, 'vertical', {});
  const container = { width: 1360, height: 860 };
  const safeInsets = { top: 116, right: 36, bottom: 108, left: 440 };

  // 局部聚焦 r2_sub 及其发散子节点 d1..d3：缩放保持高可读（>= 0.75），绝不被远端 r1/r3 拉伸到 0.3x
  const vp = computeFocusViewport(
    ['r2_sub', 'd1', 'd2', 'd3'],
    targets,
    undefined,
    container,
    safeInsets,
    { anchorNodeId: 'r2_sub', latestNodeId: 'd3' },
  );
  assert.ok(vp);
  assert.ok(vp.zoom >= 0.75 && vp.zoom <= 1.04, `expected readable zoom, got ${vp.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(
      ['r2_sub', 'd1', 'd2', 'd3'],
      targets,
      undefined,
      vp,
      container,
      safeInsets,
    ),
    true,
  );

  // 当单批横向节点极多导致整批缩放低于可读下限时，自动收紧到「父锚点 + 最新正在生成节点」保持清晰放大
  const wideSiblingsGraph: ThinkingGraphState = {
    nodes: [
      { id: 'p', kind: 'issue', label: '父节点', parent_id: null },
      { id: 's1', kind: 'action', label: '子 1', parent_id: 'p' },
      { id: 's2', kind: 'action', label: '子 2', parent_id: 'p' },
      { id: 's3', kind: 'action', label: '子 3', parent_id: 'p' },
      { id: 's4', kind: 'action', label: '子 4', parent_id: 'p' },
      { id: 's5', kind: 'action', label: '子 5', parent_id: 'p' },
      { id: 's6', kind: 'action', label: '子 6', parent_id: 'p' },
    ],
    edges: [],
  };
  const wideTargets = computeTargetPositions(wideSiblingsGraph, 'vertical', {});
  const tightVp = computeFocusViewport(
    ['p', 's1', 's2', 's3', 's4', 's5', 's6'],
    wideTargets,
    undefined,
    container,
    safeInsets,
    { anchorNodeId: 'p', latestNodeId: 's6', readableMinZoom: 0.68 },
  );
  assert.ok(tightVp);
  assert.ok(tightVp.zoom >= 0.68, `expected tightened readable zoom >= 0.68, got ${tightVp.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(
      ['s6'],
      wideTargets,
      undefined,
      tightVp,
      container,
      safeInsets,
    ),
    true,
  );
});

test('applyGraphOpClient enforces single-parent tree edges, preserves reference_link, and 5-slice wheel hits delete_node', () => {
  let g: ThinkingGraphState = {
    nodes: [
      { id: 'r', kind: 'issue', label: '发布计划', parent_id: null },
      { id: 'fri', kind: 'action', label: '周五封版', parent_id: 'r' },
      { id: 'thu', kind: 'action', label: '周四测试', parent_id: 'r' },
      { id: 'c1', kind: 'fact', label: '全量覆盖', parent_id: 'fri' },
      { id: 'cand1', kind: 'pro', label: '未采纳候选', parent_id: 'thu', stage: 'candidate' },
    ],
    edges: [
      { id: 'e_r_fri', from: 'r', to: 'fri', relation: '' },
      { id: 'e_r_thu', from: 'r', to: 'thu', relation: '' },
      { id: 'e_fri_c1', from: 'fri', to: 'c1', relation: '' },
      { id: 'e_thu_cand1', from: 'thu', to: 'cand1', relation: '' },
    ],
  };

  // c1 改挂到 thu 下时，旧父边 fri -> c1 自动清理，不会残留双父连线
  g = applyGraphOpClient(g, {
    op: 'upsert_node',
    id: 'c1',
    kind: 'fact',
    label: '全量覆盖',
    parent_id: 'thu',
  });
  assert.deepEqual(
    g.edges.filter((e) => e.to === 'c1').map((e) => e.from),
    ['thu'],
  );

  // 跨分支非父子实线 tree 边被拒绝，但虚线 reference_link 允许保留
  g = applyGraphOpClient(g, {
    op: 'upsert_edge',
    id: 'e_rogue_seq',
    from: 'fri',
    to: 'c1',
    relation: '顺序',
  });
  assert.deepEqual(
    g.edges.filter((e) => e.to === 'c1').map((e) => e.from),
    ['thu'],
  );
  g = applyGraphOpClient(g, {
    op: 'upsert_edge',
    id: 'e_ref_ok',
    from: 'fri',
    to: 'c1',
    relation: '文献引用',
    edge_kind: 'reference_link',
  });
  assert.equal(g.edges.filter((e) => e.to === 'c1').length, 2);

  // 模型将父子边方向写反（子节点 -> 根节点）时自动翻转为正向并保留 relation；跨级指向根节点的实线边被拒绝
  g = applyGraphOpClient(g, {
    op: 'upsert_edge',
    id: 'e_rev_root',
    from: 'thu',
    to: 'r',
    relation: '串行递推',
  });
  assert.equal(
    g.edges.filter((e) => e.to === 'r' && e.edge_kind !== 'reference_link').length,
    0,
  );
  assert.equal(
    g.edges.find((e) => e.from === 'r' && e.to === 'thu')?.relation,
    '串行递推',
  );
  g = applyGraphOpClient(g, {
    op: 'upsert_edge',
    id: 'e_grand_to_root',
    from: 'c1',
    to: 'r',
    relation: '跨级回指',
  });
  assert.equal(
    g.edges.filter((e) => e.to === 'r' && e.edge_kind !== 'reference_link').length,
    0,
  );

  // 序列化历史脏图谱时自动剔除指向根节点的非 reference_link 边
  const serialized = serializeGraphForWire(
    {
      ...g,
      edges: [
        ...g.edges,
        { id: 'e_stale_root_loop', from: 'thu', to: 'r', relation: '旧回环' },
        { id: 'e_ref_root', from: 'c1', to: 'r', relation: '文献引用', edge_kind: 'reference_link' },
      ],
    },
    {},
  );
  assert.deepEqual(
    serialized.edges.filter((e) => e.to === 'r').map((e) => e.id),
    ['e_ref_root'],
  );

  // 删除父节点 thu 时：未采纳候选 cand1 级联清理，正式子节点 c1 提升到祖先 r 且边唯一
  g = applyGraphOpClient(g, { op: 'remove_node', id: 'thu' });
  assert.equal(g.nodes.some((n) => n.id === 'cand1'), false);
  const promotedC1 = g.nodes.find((n) => n.id === 'c1');
  assert.equal(promotedC1?.parent_id, 'r');
  assert.deepEqual(
    g.edges.filter((e) => e.to === 'c1' && e.edge_kind !== 'reference_link').map((e) => e.from),
    ['r'],
  );

  // 5 扇片操作轮盘（含 126° 删除节点）极坐标精确命中
  const fiveSlices = [
    { angleDeg: -90 },
    { angleDeg: -18 },
    { angleDeg: 54 },
    { angleDeg: 126 },
    { angleDeg: -162 },
  ];
  const radDelete = (126 * Math.PI) / 180;
  assert.equal(
    computeWheelSector(Math.cos(radDelete) * 60, Math.sin(radDelete) * 60, fiveSlices, -1, false),
    3,
  );
  // 放大后的中心取消死区（WHEEL_DEADZONE_R = 36）：退回 r = 30px 命中取消（-1）
  assert.equal(WHEEL_DEADZONE_R, 36);
  assert.equal(
    computeWheelSector(Math.cos(radDelete) * 30, Math.sin(radDelete) * 30, fiveSlices, 3, false),
    -1,
  );
});

test('two-tier wheel hit locks parent channel in outer ring, unlocks on retreat, and supports cascade branch delete', () => {
  const twoTierActions = [
    { angleDeg: -90, children: [{ id: 'diverge_drill' }, { id: 'diverge_challenge' }, { id: 'diverge_action' }] },
    { angleDeg: -18 },
    { angleDeg: 54, children: [{ id: 'add_fact' }, { id: 'add_action' }, { id: 'add_option' }] },
    { angleDeg: 126, children: [{ id: 'delete_only' }, { id: 'delete_branch' }] },
    { angleDeg: -162 },
  ];

  // 1) 在中心大圆取消区内（r = 30 < 36）：无命中
  const cancelHit = computeTwoTierWheelHit(20, 22, twoTierActions, { primaryIndex: 3, subIndex: 1, ring2Locked: true }, false);
  assert.deepEqual(cancelHit, { primaryIndex: -1, subIndex: -1, ring2Locked: false });

  // 2) 进入一级内环「删除…」（126°，r = 65）：选中一级项，未锁定外环
  const radDel = (126 * Math.PI) / 180;
  const innerHit = computeTwoTierWheelHit(
    Math.cos(radDel) * 65,
    Math.sin(radDel) * 65,
    twoTierActions,
    { primaryIndex: -1, subIndex: -1, ring2Locked: false },
    false,
  );
  assert.deepEqual(innerHit, { primaryIndex: 3, subIndex: -1, ring2Locked: false });

  // 3) 径向穿出到外环（r = 128 >= WHEEL_RING2_ENTER_R），偏向右侧子项（148° -> delete_branch）：锁定父项 3
  const subAngles = computeSubSliceAngles(126, 2);
  assert.equal(subAngles.length, 2);
  const radBranch = (subAngles[1]!.angleDeg * Math.PI) / 180;
  const outerHit = computeTwoTierWheelHit(
    Math.cos(radBranch) * (WHEEL_RING2_ENTER_R + 26),
    Math.sin(radBranch) * (WHEEL_RING2_ENTER_R + 26),
    twoTierActions,
    innerHit,
    false,
  );
  assert.deepEqual(outerHit, { primaryIndex: 3, subIndex: 1, ring2Locked: true });

  // 4) 父项通道锁定防漂移：在外环即使指针斜漂到相邻扇区角（86°，落在 54° 一级扇片角域），仍锁定在父项 3 的左子项（delete_only）
  const radDrift = (86 * Math.PI) / 180;
  const lockedDriftHit = computeTwoTierWheelHit(
    Math.cos(radDrift) * 126,
    Math.sin(radDrift) * 126,
    twoTierActions,
    outerHit,
    false,
  );
  assert.deepEqual(lockedDriftHit, { primaryIndex: 3, subIndex: 0, ring2Locked: true });

  // 5) 退回内环（r < WHEEL_RING2_EXIT_R）后自动解锁父项，可自由切换到其他一级扇片
  const radAdd = (54 * Math.PI) / 180;
  const unlockedHit = computeTwoTierWheelHit(
    Math.cos(radAdd) * (WHEEL_RING2_EXIT_R - 8),
    Math.sin(radAdd) * (WHEEL_RING2_EXIT_R - 8),
    twoTierActions,
    lockedDriftHit,
    false,
  );
  assert.deepEqual(unlockedHit, { primaryIndex: 2, subIndex: -1, ring2Locked: false });

  // 6) 几何无溢出护栏：校验所有一级 5 扇片与二级外环（2/3 片）的标签包围框四角严格位于扇环内
  const assertLabelFitsWedge = (
    deg: number,
    rIn: number,
    rOut: number,
    rLabel: number,
    spanDeg: number,
    boxW: number,
    boxH: number,
  ) => {
    const rad = (deg * Math.PI) / 180;
    const cx = Math.cos(rad) * rLabel;
    const cy = Math.sin(rad) * rLabel;
    for (const sx of [-1, 1]) {
      for (const sy of [-1, 1]) {
        const px = cx + (sx * boxW) / 2;
        const py = cy + (sy * boxH) / 2;
        const pr = Math.hypot(px, py);
        let dAng = (Math.atan2(py, px) * 180) / Math.PI - deg;
        while (dAng > 180) dAng -= 360;
        while (dAng < -180) dAng += 360;
        assert.ok(pr - rIn >= 4, `label inner overflow at ${deg}°: ${pr - rIn}`);
        assert.ok(rOut - pr >= 4, `label outer overflow at ${deg}°: ${rOut - pr}`);
        assert.ok(spanDeg / 2 - Math.abs(dAng) >= 7, `label angular overflow at ${deg}°`);
      }
    }
  };
  for (const act of twoTierActions) {
    assertLabelFitsWedge(act.angleDeg, WHEEL_R_IN, WHEEL_R_OUT, WHEEL_R_LABEL, 72, 50, 35);
    if (act.children) {
      const subGeoms = computeSubSliceAngles(act.angleDeg, act.children.length);
      const boxH = act.angleDeg === 126 ? 46 : 35;
      for (const g of subGeoms) {
        assertLabelFitsWedge(g.angleDeg, WHEEL_R2_IN, WHEEL_R2_OUT, WHEEL_R2_LABEL, g.spanDeg, 50, boxH);
      }
    }
  }

  // 7) countSolidDescendants 排除 candidate / ghost_question，cascade: true 递归清空整条分支
  const tree: ThinkingGraphState = {
    nodes: [
      { id: 'r', kind: 'issue', label: '选型', parent_id: null },
      { id: 'optA', kind: 'option', label: '方案 A', parent_id: 'r' },
      { id: 'pro1', kind: 'pro', label: '延迟低', parent_id: 'optA' },
      { id: 'sub1', kind: 'fact', label: '延迟孙节点', parent_id: 'pro1' },
      { id: 'cand1', kind: 'fact', label: '未采纳候选', parent_id: 'optA', stage: 'candidate' },
      { id: 'ghost1', kind: 'ghost_question', label: '待追问', parent_id: 'optA' },
      { id: 'optB', kind: 'option', label: '方案 B', parent_id: 'r' },
    ],
    edges: [
      { id: 'e_r_optA', from: 'r', to: 'optA', relation: '' },
      { id: 'e_optA_pro1', from: 'optA', to: 'pro1', relation: '' },
      { id: 'e_pro1_sub1', from: 'pro1', to: 'sub1', relation: '' },
      { id: 'e_optA_cand1', from: 'optA', to: 'cand1', relation: '' },
      { id: 'e_optA_ghost1', from: 'optA', to: 'ghost1', relation: '' },
      { id: 'e_r_optB', from: 'r', to: 'optB', relation: '' },
    ],
  };
  assert.equal(countSolidDescendants(tree, 'optA'), 2);
  assert.equal(countSolidDescendants(tree, 'optB'), 0);

  const afterCascade = applyGraphOpClient(tree, { op: 'remove_node', id: 'optA', cascade: true });
  assert.deepEqual(
    afterCascade.nodes.map((n) => n.id),
    ['r', 'optB'],
  );
  assert.deepEqual(
    afterCascade.edges.map((e) => e.id),
    ['e_r_optB'],
  );
});

test('resetting all pinned positions restores auto forest layout and fits within safe viewport', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '核心议题', parent_id: null },
      { id: 'o1', kind: 'option', label: '方案 A', parent_id: 'r1' },
      { id: 'o2', kind: 'option', label: '方案 B', parent_id: 'r1' },
      { id: 'p1', kind: 'pro', label: '方案 A 优势', parent_id: 'o1' },
    ],
    edges: [
      { id: 'e_r1_o1', from: 'r1', to: 'o1', relation: '备选方案' },
      { id: 'e_r1_o2', from: 'r1', to: 'o2', relation: '备选方案' },
      { id: 'e_o1_p1', from: 'o1', to: 'p1', relation: '支持论据' },
    ],
  };

  const baseline = computeTargetPositions(graph, 'vertical', {});
  const o1Base = baseline['o1']!;
  const p1Base = baseline['p1']!;
  const o2Base = baseline['o2']!;

  // 模拟拖拽锚定两张卡片：o1 被大幅拉偏（未锁定子节点 p1 跟随偏移），o2 也被拉偏
  const pinnedPositions = {
    o1: { x: o1Base.x + 260, y: o1Base.y + 180 },
    o2: { x: o2Base.x - 190, y: o2Base.y + 140 },
  };
  const scattered = computeTargetPositions(graph, 'vertical', pinnedPositions);
  assert.deepEqual(scattered['o1'], pinnedPositions.o1);
  assert.equal(scattered['p1']!.x, Math.round((p1Base.x + 260) * 10) / 10);
  assert.equal(scattered['p1']!.y, Math.round((p1Base.y + 180) * 10) / 10);

  // 一键整理清空 pinnedPositions → 全部节点 100% 回归初始自动森林坐标
  const restored = computeTargetPositions(graph, 'vertical', {});
  assert.deepEqual(restored, baseline);

  // 基于终态坐标计算安全视口（模拟左侧 440px 悬浮写作舱遮挡）
  const containerSize = { width: 1280, height: 760 };
  const safeInsets = { top: 76, right: 36, bottom: 96, left: 440 };
  const vp = computeFocusViewport(
    Object.keys(restored),
    restored,
    undefined,
    containerSize,
    safeInsets,
    { minZoom: 0.28, maxZoom: 1.06, readableMinZoom: 0.28 },
  );
  assert.ok(vp, 'expected valid viewport for arranged graph');
  assert.equal(
    areNodesReadableInSafeViewport(
      Object.keys(restored),
      restored,
      undefined,
      vp,
      containerSize,
      safeInsets,
      0.28,
    ),
    true,
  );
});

function assertNoCardOverlap(
  coords: Record<string, { x: number; y: number }>,
  ids: readonly string[],
  measuredSizes?: Record<string, { width: number; height: number }>,
  minGap = 14,
): void {
  for (let i = 0; i < ids.length; i += 1) {
    const idA = ids[i]!;
    const a = coords[idA];
    assert.ok(a, `missing coords for ${idA}`);
    const wA = Math.max(CARD_WIDTH, measuredSizes?.[idA]?.width ?? CARD_WIDTH);
    const hA = Math.max(CARD_HEIGHT, measuredSizes?.[idA]?.height ?? CARD_HEIGHT);
    for (let j = i + 1; j < ids.length; j += 1) {
      const idB = ids[j]!;
      const b = coords[idB];
      assert.ok(b, `missing coords for ${idB}`);
      const wB = Math.max(CARD_WIDTH, measuredSizes?.[idB]?.width ?? CARD_WIDTH);
      const hB = Math.max(CARD_HEIGHT, measuredSizes?.[idB]?.height ?? CARD_HEIGHT);
      const gapX = Math.max(b.x - (a.x + wA), a.x - (b.x + wB));
      const gapY = Math.max(b.y - (a.y + hA), a.y - (b.y + hB));
      const maxAxisGap = Math.max(gapX, gapY);
      assert.ok(
        maxAxisGap >= minGap - 0.5,
        `cards ${idA} and ${idB} overlap or too close (gapX=${gapX.toFixed(1)}, gapY=${gapY.toFixed(1)}, minGap=${minGap})`,
      );
    }
  }
}

test('radial layout keeps dense single-ring stars (9 & 16 children) completely overlap-free and ordered', () => {
  for (const childCount of [9, 16]) {
    const nodes: ThinkingGraphState['nodes'] = [
      { id: 'root', kind: 'issue', label: '单头缩放点积注意力前向推导', parent_id: null },
    ];
    const edges: ThinkingGraphState['edges'] = [];
    const measured: Record<string, { width: number; height: number }> = {
      root: { width: CARD_WIDTH, height: 140 },
    };
    for (let i = 0; i < childCount; i += 1) {
      const id = `c${i}`;
      nodes.push({
        id,
        kind: 'fact',
        label: `步骤 ${i + 1}`,
        parent_id: 'root',
        evidence: { start: i * 10, end: i * 10 + 6, quote: `步骤 ${i + 1}` },
      });
      edges.push({ id: `e_${id}`, from: 'root', to: id, relation: '约束' });
      measured[id] = { width: CARD_WIDTH, height: 132 + (i % 4) * 24 };
    }

    const pos = computeTargetPositions({ nodes, edges }, 'radial', {}, measured, 'document_order');
    assertNoCardOverlap(
      pos,
      nodes.map((n) => n.id),
      measured,
      16,
    );

    // 根节点固定锚定原点（居中），不因外环碰撞消解而漂移
    assert.equal(pos['root']?.x, -CARD_WIDTH / 2);
    assert.equal(pos['root']?.y, -140 / 2);

    // 验证顺时针圆周顺序严格守恒（按起始角归一化后单调递增）
    const childAngles = Array.from({ length: childCount }, (_, i) => {
      const id = `c${i}`;
      const p = pos[id]!;
      const h = measured[id]!.height;
      const cx = p.x + CARD_WIDTH / 2;
      const cy = p.y + h / 2;
      const raw = Math.atan2(cy, cx);
      return raw < 0 ? raw + Math.PI * 2 : raw;
    });
    const base = childAngles[0]!;
    const unwrapped = childAngles.map((a) => {
      const diff = a - base;
      return diff < -1e-6 ? diff + Math.PI * 2 : diff;
    });
    for (let i = 1; i < unwrapped.length; i += 1) {
      assert.ok(
        unwrapped[i]! > unwrapped[i - 1]!,
        `circular sibling order broke at index ${i} (${unwrapped[i - 1]} -> ${unwrapped[i]})`,
      );
    }

    // 确定性：连续两次计算坐标逐位一致
    const posAgain = computeTargetPositions({ nodes, edges }, 'radial', {}, measured, 'document_order');
    assert.deepEqual(posAgain, pos);
  }
});

test('radial layout handles asymmetric multi-depth trees with tall AI-evaluation cards without overlap', () => {
  // 复现典型不对称星图：根下 1 支重型上分支（含 420px 高卡）、1 支左分支、以及底部 7 张密集事实卡
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'root', kind: 'issue', label: '单头缩放点积注意力前向推导', parent_id: null },
      { id: 'top_b', kind: 'issue', label: '几何与分布直觉', parent_id: 'root' },
      { id: 'top_1', kind: 'conclusion', label: '加权求和=注意力分布期望（含AI评价）', parent_id: 'top_b' },
      { id: 'top_2', kind: 'fact', label: '凸组合保持值空间范围', parent_id: 'top_b' },
      { id: 'top_3', kind: 'fact', label: '梯度缩放避免饱和', parent_id: 'top_b' },
      { id: 'top_4', kind: 'formula', label: 'Attention(Q,K,V)', parent_id: 'top_b' },
      { id: 'top_5', kind: 'pro', label: '并行计算复杂度优势', parent_id: 'top_b' },
      { id: 'left_b', kind: 'issue', label: 'n=3 手算与闭式公式数值验证', parent_id: 'root' },
      { id: 'left_1', kind: 'fact', label: '构造 Q/K/V 示例矩阵', parent_id: 'left_b' },
      { id: 'left_2', kind: 'fact', label: '逐行 softmax 校验', parent_id: 'left_b' },
      { id: 'left_3', kind: 'conclusion', label: '与闭式结果逐元素一致', parent_id: 'left_b' },
      { id: 'f1', kind: 'fact', label: '角色投影得 Q、K、V', parent_id: 'root' },
      { id: 'f2', kind: 'fact', label: 'QK^T 两两相关性打分', parent_id: 'root' },
      { id: 'f3', kind: 'fact', label: '√d_k 稳定打分方差', parent_id: 'root' },
      { id: 'f4', kind: 'fact', label: '屏蔽未来与 padding', parent_id: 'root' },
      { id: 'f5', kind: 'fact', label: 'softmax 保证自回归', parent_id: 'root' },
      { id: 'f6', kind: 'fact', label: 'A V 加权汇聚得输出', parent_id: 'root' },
      { id: 'f7', kind: 'fact', label: '闭式公式统一六步', parent_id: 'root' },
    ],
    edges: [],
  };
  const measured: Record<string, { width: number; height: number }> = {
    root: { width: CARD_WIDTH, height: 132 },
    top_b: { width: CARD_WIDTH, height: 148 },
    top_1: { width: 320, height: 420 }, // 展开态超宽超高评价卡
    top_2: { width: CARD_WIDTH, height: 164 },
    top_3: { width: CARD_WIDTH, height: 152 },
    top_4: { width: 296, height: 188 },
    top_5: { width: CARD_WIDTH, height: 144 },
    left_b: { width: CARD_WIDTH, height: 156 },
    left_1: { width: CARD_WIDTH, height: 140 },
    left_2: { width: CARD_WIDTH, height: 148 },
    left_3: { width: CARD_WIDTH, height: 160 },
    f1: { width: CARD_WIDTH, height: 156 },
    f2: { width: CARD_WIDTH, height: 156 },
    f3: { width: CARD_WIDTH, height: 156 },
    f4: { width: CARD_WIDTH, height: 160 },
    f5: { width: CARD_WIDTH, height: 156 },
    f6: { width: CARD_WIDTH, height: 156 },
    f7: { width: CARD_WIDTH, height: 156 },
  };

  const pos = computeTargetPositions(graph, 'radial', {}, measured);
  assertNoCardOverlap(
    pos,
    graph.nodes.map((n) => n.id),
    measured,
    16,
  );

  // 验证第 2 层子节点牢牢留在各自父节点的径向扇区内（不跨分支飞到圆对侧导致连线交叉）
  const angleOf = (id: string) => {
    const p = pos[id]!;
    const s = measured[id]!;
    return Math.atan2(p.y + s.height / 2, p.x + s.width / 2);
  };
  const angularDistDeg = (a: number, b: number) => {
    let diff = Math.abs(a - b) % (Math.PI * 2);
    if (diff > Math.PI) diff = Math.PI * 2 - diff;
    return (diff * 180) / Math.PI;
  };
  const topParentAngle = angleOf('top_b');
  for (const cid of ['top_1', 'top_2', 'top_3', 'top_4', 'top_5']) {
    assert.ok(
      angularDistDeg(angleOf(cid), topParentAngle) <= 55,
      `child ${cid} drifted outside top_b radial sector`,
    );
  }
  const leftParentAngle = angleOf('left_b');
  for (const cid of ['left_1', 'left_2', 'left_3']) {
    assert.ok(
      angularDistDeg(angleOf(cid), leftParentAngle) <= 45,
      `child ${cid} drifted outside left_b radial sector`,
    );
  }

  // 多主题放射森林拼接时，相邻两个重型星系之间同样严格无重叠
  const secondTree: ThinkingGraphState = {
    nodes: [
      ...graph.nodes,
      { id: 'r2', kind: 'issue', label: '第二主题星系', parent_id: null },
      { id: 'r2_1', kind: 'option', label: '子方案 1', parent_id: 'r2' },
      { id: 'r2_2', kind: 'option', label: '子方案 2', parent_id: 'r2' },
      { id: 'r2_3', kind: 'option', label: '子方案 3', parent_id: 'r2' },
      { id: 'r2_4', kind: 'option', label: '子方案 4', parent_id: 'r2' },
    ],
    edges: [],
  };
  const forestPos = computeTargetPositions(secondTree, 'radial', {}, measured);
  assertNoCardOverlap(
    forestPos,
    secondTree.nodes.map((n) => n.id),
    measured,
    16,
  );
});

test('vertical semantic_kind orders facts/options/pros before formulas/sources and widens level gap on wide fanout', () => {
  const wideGraph: ThinkingGraphState = {
    nodes: [
      { id: 'r', kind: 'issue', label: '核心议题', parent_id: null },
      { id: 's', kind: 'source', label: '参考文献', parent_id: 'r' },
      { id: 'm', kind: 'formula', label: '核心公式', parent_id: 'r', latex: 'E=mc^2' },
      { id: 'p', kind: 'pro', label: '支撑论据', parent_id: 'r' },
      { id: 'o1', kind: 'option', label: '方案 A', parent_id: 'r' },
      { id: 'f', kind: 'fact', label: '客观前提', parent_id: 'r' },
    ],
    edges: [
      { id: 'e1', from: 'r', to: 's', relation: '' },
      { id: 'e2', from: 'r', to: 'm', relation: '' },
      { id: 'e3', from: 'r', to: 'p', relation: '' },
      { id: 'e4', from: 'r', to: 'o1', relation: '' },
      { id: 'e5', from: 'r', to: 'f', relation: '' },
    ],
  };
  const pos = computeTargetPositions(wideGraph, 'vertical', {});
  // 左→右认知推演序：fact -> option -> pro -> formula -> source
  assert.ok(pos['f']!.x < pos['o1']!.x);
  assert.ok(pos['o1']!.x < pos['p']!.x);
  assert.ok(pos['p']!.x < pos['m']!.x);
  assert.ok(pos['m']!.x < pos['s']!.x);
  // 5 分支宽扇出层距自动大于窄分支基准 52px
  assert.ok(pos['o1']!.y > CARD_HEIGHT + 52);
});

test('BUG-02d01b-R4-2: pinnedPositions 按布局模式隔离，纵向拖拽锁定后切横向/放射不倒挂且零重叠，切回纵向仍保留原坐标', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '本地知识图谱检索系统选型', parent_id: null },
      { id: 'n2', kind: 'option', label: '方案 A：SQLite FTS5 + 向量库', parent_id: 'n1' },
      { id: 'n3', kind: 'option', label: '方案 B：图谱混合索引', parent_id: 'n1' },
      { id: 'n4', kind: 'pro', label: '冷启动快', parent_id: 'n2' },
      { id: 'n5', kind: 'con', label: '跨文档关联弱', parent_id: 'n2' },
      { id: 'n6', kind: 'conclusion', label: '优先方案 A', parent_id: 'n1' },
      { id: 'n7', kind: 'pro', label: '多跳推理强', parent_id: 'n3' },
      { id: 'n8', kind: 'con', label: '部署复杂', parent_id: 'n3' },
      { id: 'n9', kind: 'action', label: '本周进行混合检索离线评测', parent_id: 'n1' },
      { id: 'n10', kind: 'action', label: '下周决定是否引入图谱重排模块', parent_id: 'n1' },
      { id: 'n11', kind: 'pro', label: '推理优势', parent_id: 'n3' },
      { id: 'n12', kind: 'con', label: '部署复杂度', parent_id: 'n3' },
    ],
    edges: [
      { id: 'e1_2', from: 'n1', to: 'n2', relation: '备选方案' },
      { id: 'e1_3', from: 'n1', to: 'n3', relation: '备选方案' },
      { id: 'e2_4', from: 'n2', to: 'n4', relation: '优势' },
      { id: 'e2_5', from: 'n2', to: 'n5', relation: '局限' },
      { id: 'e1_6', from: 'n1', to: 'n6', relation: '结论' },
      { id: 'e3_7', from: 'n3', to: 'n7', relation: '优势' },
      { id: 'e3_8', from: 'n3', to: 'n8', relation: '局限' },
      { id: 'e1_9', from: 'n1', to: 'n9', relation: '行动' },
      { id: 'e1_10', from: 'n1', to: 'n10', relation: '行动' },
      { id: 'e3_11', from: 'n3', to: 'n11', relation: '优势' },
      { id: 'e3_12', from: 'n3', to: 'n12', relation: '局限' },
    ],
  };

  let byLayout = createEmptyPinnedPositionsByLayout();
  byLayout = setPinnedPositionInLayout(byLayout, 'vertical', 'n2', { x: -594.9, y: 156.9 });
  byLayout = setPinnedPositionInLayout(byLayout, 'vertical', 'n3', { x: 86.8, y: 280.8 });

  // 1) 纵向下严格锁定 n2/n3
  const verticalPos = computeTargetPositions(
    graph,
    'vertical',
    getPinnedPositionsForLayout(byLayout, 'vertical'),
  );
  assert.deepEqual(verticalPos['n2'], { x: -594.9, y: 156.9 });
  assert.deepEqual(verticalPos['n3'], { x: 86.8, y: 280.8 });

  // 2) 切到横向：隔离纵向坐标系，n2/n3 不再倒挂到根节点左侧，全图零重叠
  const horizontalPins = getPinnedPositionsForLayout(byLayout, 'horizontal');
  assert.deepEqual(horizontalPins, {});
  const horizontalPos = computeTargetPositions(graph, 'horizontal', horizontalPins);
  assert.ok(
    horizontalPos['n2']!.x > horizontalPos['n1']!.x,
    `expected n2 (${horizontalPos['n2']!.x}) to stay right of root n1 (${horizontalPos['n1']!.x}) in horizontal layout`,
  );
  assert.ok(
    horizontalPos['n4']!.x > horizontalPos['n2']!.x,
    `expected child n4 (${horizontalPos['n4']!.x}) right of n2 (${horizontalPos['n2']!.x})`,
  );
  assertNoCardOverlap(
    horizontalPos,
    graph.nodes.map((n) => n.id),
  );

  // 3) 切到放射：同样隔离旧坐标，全图零重叠
  const radialPins = getPinnedPositionsForLayout(byLayout, 'radial');
  assert.deepEqual(radialPins, {});
  const radialPos = computeTargetPositions(graph, 'radial', radialPins);
  assertNoCardOverlap(
    radialPos,
    graph.nodes.map((n) => n.id),
  );

  // 4) 在横向独立微调 n6 并整理（仅清空横向），切回纵向时 n2/n3 仍保留原锁定坐标
  byLayout = setPinnedPositionInLayout(byLayout, 'horizontal', 'n6', { x: 410, y: 90 });
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'horizontal'), { n6: { x: 410, y: 90 } });
  byLayout = clearPinsInLayout(byLayout, 'horizontal');
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'horizontal'), {});
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'vertical'), {
    n2: { x: -594.9, y: 156.9 },
    n3: { x: 86.8, y: 280.8 },
  });

  // 5) 解锁与跨布局删除/撤销恢复：删除 n3 时跨布局提取并清理，撤销后恢复
  byLayout = unlockPinInLayout(byLayout, 'vertical', 'n2');
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'vertical'), {
    n3: { x: 86.8, y: 280.8 },
  });
  const aliveAfterDelete = new Set(graph.nodes.filter((n) => n.id !== 'n3').map((n) => n.id));
  const removedPatch = extractRemovedPinsByLayout(byLayout, aliveAfterDelete);
  byLayout = prunePinnedPositionsByLayout(byLayout, aliveAfterDelete);
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'vertical'), {});
  byLayout = mergePinnedPositionsByLayout(byLayout, removedPatch);
  assert.deepEqual(getPinnedPositionsForLayout(byLayout, 'vertical'), {
    n3: { x: 86.8, y: 280.8 },
  });
});

test('BUG-299cb0-R1-4: safe fit-all viewport keeps 8-card and 11-card trees clear of left floating pod and right edge', () => {
  // 模拟 1440×900 视口下「居左」悬浮写作舱（x=16..416, y=116..642）对应的安全边距
  const container = { width: 1440, height: 900 };
  const safeInsets = { top: 116, right: 36, bottom: 108, left: 440 };
  const podRight = 416;

  // 11 卡宽树（S2/S3 场景：n1 根 -> 4 个方案 -> 7 个底层叶卡，横向跨越 ~1900px）
  const graph11: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '数据库锁竞争与 Kafka 削峰方案', parent_id: null },
      { id: 'n11', kind: 'fact', label: '记录 P99 写延迟', parent_id: 'n1' },
      { id: 'n2', kind: 'option', label: '直接引入 Kafka 削峰', parent_id: 'n1' },
      { id: 'n4', kind: 'option', label: '放开异步消费并发', parent_id: 'n1' },
      { id: 'n8', kind: 'action', label: '按租户维度令牌桶限流', parent_id: 'n1' },
      { id: 'n3', kind: 'pro', label: '削峰效果明显', parent_id: 'n2' },
      { id: 'n3b', kind: 'pro', label: '削峰效果明显（二）', parent_id: 'n2' },
      { id: 'n5', kind: 'con', label: '可能引入延迟瓶颈', parent_id: 'n2' },
      { id: 'n6', kind: 'con', label: '延迟瓶颈风险', parent_id: 'n2' },
      { id: 'n7', kind: 'con', label: '瞬时写穿风险', parent_id: 'n4' },
      { id: 'n9', kind: 'con', label: '瞬时写穿风险（二）', parent_id: 'n4' },
      { id: 'n10', kind: 'action', label: '触发本地降级缓冲', parent_id: 'n8' },
    ],
    edges: [],
  };
  const targets = computeTargetPositions(graph11, 'vertical', {});
  const allIds = graph11.nodes.map((n) => n.id);

  // 通过导出 helper（流式结束后自动适配全图到安全视口）
  assert.equal(
    shouldAutoSettleFitAfterGeneration({
      wasGenerating: true,
      isGenerating: false,
      autoFocusGeneration: true,
      nodeCount: allIds.length,
      pinnedCount: 0,
      userPannedCurrentBatch: false,
      explicitNodeAction: false,
      tourActive: false,
    }),
    true,
  );
  assert.equal(
    shouldAutoSettleFitAfterGeneration({
      wasGenerating: true,
      isGenerating: false,
      autoFocusGeneration: false,
      nodeCount: allIds.length,
      pinnedCount: 0,
      userPannedCurrentBatch: false,
      explicitNodeAction: false,
      tourActive: false,
    }),
    false,
  );
  assert.equal(
    shouldAutoSettleFitAfterGeneration({
      wasGenerating: true,
      isGenerating: false,
      autoFocusGeneration: true,
      nodeCount: 30,
      pinnedCount: 0,
      userPannedCurrentBatch: false,
      explicitNodeAction: false,
      tourActive: false,
    }),
    false,
  );
  assert.equal(
    shouldAutoSettleFitAfterGeneration({
      wasGenerating: true,
      isGenerating: false,
      autoFocusGeneration: true,
      nodeCount: allIds.length,
      pinnedCount: 1,
      userPannedCurrentBatch: false,
      explicitNodeAction: false,
      tourActive: false,
    }),
    false,
  );
  assert.equal(
    shouldAutoSettleFitAfterGeneration({
      wasGenerating: true,
      isGenerating: false,
      autoFocusGeneration: true,
      nodeCount: allIds.length,
      pinnedCount: 0,
      userPannedCurrentBatch: true,
      explicitNodeAction: false,
      tourActive: false,
    }),
    false,
  );
  const vp = computeSafeFitAllViewport(allIds, targets, undefined, container, safeInsets);
  assert.ok(vp, 'expected valid settle viewport');
  assert.equal(
    areNodesReadableInSafeViewport(allIds, targets, undefined, vp, container, safeInsets, 0.12, 0),
    true,
  );
  for (const id of allIds) {
    const pos = targets[id]!;
    const leftScreen: number = pos.x * vp.zoom + vp.x;
    const rightScreen: number = (pos.x + CARD_WIDTH) * vp.zoom + vp.x;
    assert.ok(
      leftScreen >= podRight + 16,
      `card ${id} overlaps left floating pod (leftScreen=${leftScreen.toFixed(1)}, podRight=${podRight})`,
    );
    assert.ok(
      rightScreen <= container.width - 16,
      `card ${id} clips past right viewport edge (rightScreen=${rightScreen.toFixed(1)})`,
    );
  }
});

test('BUG-299cb0-R3-7: radial layout spreads 3-root heterogeneous forest in 2D and avoids single-row collapse', () => {
  const forest3: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '消息总线选型权衡', parent_id: null },
      { id: 'n2', kind: 'option', label: 'Kafka: 核心订单流', parent_id: 'n1' },
      { id: 'n3', kind: 'con', label: '扩容需重平衡分区', parent_id: 'n2' },
      { id: 'n4', kind: 'option', label: 'Pulsar: 离线日志接入', parent_id: 'n1' },
      { id: 'n5', kind: 'pro', label: '存算分离扩容快', parent_id: 'n4' },
      { id: 'n6', kind: 'fact', label: '听雨品茶时刻', parent_id: null },
      { id: 'n7', kind: 'formula', label: '吞吐与排队延迟推导', parent_id: null },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n2', relation: '' },
      { id: 'e2', from: 'n2', to: 'n3', relation: '' },
      { id: 'e3', from: 'n1', to: 'n4', relation: '' },
      { id: 'e4', from: 'n4', to: 'n5', relation: '' },
    ],
  };
  const measured = Object.fromEntries(
    forest3.nodes.map((n) => [n.id, { width: CARD_WIDTH, height: 152 }]),
  );
  const allIds = forest3.nodes.map((n) => n.id);
  const pos = computeTargetPositions(forest3, 'radial', {}, measured);

  assertNoCardOverlap(pos, allIds, measured, 16);

  // 1) 主 2 分支树自身不得退化为单行水平直线
  const t1Ys = ['n1', 'n2', 'n3', 'n4', 'n5'].map((id) => pos[id]!.y);
  const t1SpanY = Math.max(...t1Ys) + 152 - Math.min(...t1Ys);
  assert.ok(t1SpanY >= 320, `expected 2-branch radial tree vertical span >= 320px, got ${t1SpanY.toFixed(1)}`);

  // 2) 3 根森林应在二维平面分排展示（至少 3 层不同的 Y），而非一字长蛇
  const distinctYs = new Set(allIds.map((id) => Math.round(pos[id]!.y / 10)));
  assert.ok(distinctYs.size >= 3, `expected >= 3 distinct Y bands in 3-root radial forest, got ${distinctYs.size}`);

  // 3) 1440×900 居左悬浮写作舱安全视口内，缩放倍率应显著高于原 43%（>= 0.72）
  const container = { width: 1440, height: 900 };
  const safeInsets = { top: 116, right: 36, bottom: 108, left: 440 };
  const vp = computeSafeFitAllViewport(allIds, pos, measured, container, safeInsets);
  assert.ok(vp, 'expected valid safe viewport for 3-root radial forest');
  assert.ok(vp.zoom >= 0.72, `expected radial forest zoom >= 0.72, got ${vp.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(allIds, pos, measured, vp, container, safeInsets, 0.72, 1),
    true,
  );

  // 4) 3 个独立单根也应排布为二维三角构型且零重叠
  const threeSolo: ThinkingGraphState = {
    nodes: [
      { id: 'r1', kind: 'issue', label: '主题一', parent_id: null },
      { id: 'r2', kind: 'fact', label: '主题二', parent_id: null },
      { id: 'r3', kind: 'formula', label: '主题三', parent_id: null },
    ],
    edges: [],
  };
  const soloIds = threeSolo.nodes.map((n) => n.id);
  const soloPos = computeTargetPositions(threeSolo, 'radial', {});
  assertNoCardOverlap(soloPos, soloIds, undefined, 16);
  const soloYs = new Set(soloIds.map((id) => Math.round(soloPos[id]!.y)));
  assert.ok(soloYs.size >= 2, `expected 3 solo roots in >= 2 rows under radial layout, got ${soloYs.size}`);

  // 5) 4 根异构森林同样保持二维分布、确定性与零重叠
  const forest4: ThinkingGraphState = {
    nodes: [
      ...forest3.nodes,
      { id: 'n8', kind: 'issue', label: '补充主题', parent_id: null },
      { id: 'n9', kind: 'action', label: '行动 1', parent_id: 'n8' },
      { id: 'n10', kind: 'action', label: '行动 2', parent_id: 'n8' },
    ],
    edges: [
      ...forest3.edges,
      { id: 'e8', from: 'n8', to: 'n9', relation: '' },
      { id: 'e9', from: 'n8', to: 'n10', relation: '' },
    ],
  };
  const f4Ids = forest4.nodes.map((n) => n.id);
  const f4Pos = computeTargetPositions(forest4, 'radial', {}, measured);
  assertNoCardOverlap(f4Pos, f4Ids, measured, 16);
  assert.deepEqual(computeTargetPositions(forest4, 'radial', {}, measured), f4Pos);
});

test('BUG-02d01b-R4-3: newly streamed unpinned cards avoid pinned card bounding boxes without moving pinned cards', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '本地知识图谱检索系统选型', parent_id: null },
      { id: 'n2', kind: 'option', label: '方案 A：SQLite FTS5 + 向量库', parent_id: 'n1' },
      { id: 'n3', kind: 'option', label: '方案 B：图谱混合索引', parent_id: 'n1' },
      { id: 'n4', kind: 'pro', label: '冷启动快', parent_id: 'n2' },
      { id: 'n5', kind: 'con', label: '跨文档关联弱', parent_id: 'n2' },
      { id: 'n6', kind: 'conclusion', label: '优先方案 A', parent_id: 'n1' },
      { id: 'n7', kind: 'pro', label: '多跳推理强', parent_id: 'n3' },
      { id: 'n8', kind: 'con', label: '部署复杂', parent_id: 'n3' },
      { id: 'n9', kind: 'action', label: '实验计划：本周进行混合检索离线评测', parent_id: 'n1' },
      { id: 'n10', kind: 'action', label: '实验计划：下周决定是否引入图谱重排模块', parent_id: 'n1' },
      { id: 'n11', kind: 'pro', label: '推理优势', parent_id: 'n3' },
      { id: 'n12', kind: 'con', label: '部署复杂度', parent_id: 'n3' },
    ],
    edges: [
      { id: 'e1_2', from: 'n1', to: 'n2', relation: '备选方案' },
      { id: 'e1_3', from: 'n1', to: 'n3', relation: '备选方案' },
      { id: 'e2_4', from: 'n2', to: 'n4', relation: '优势' },
      { id: 'e2_5', from: 'n2', to: 'n5', relation: '局限' },
      { id: 'e1_6', from: 'n1', to: 'n6', relation: '结论' },
      { id: 'e3_7', from: 'n3', to: 'n7', relation: '优势' },
      { id: 'e3_8', from: 'n3', to: 'n8', relation: '局限' },
      { id: 'e1_9', from: 'n1', to: 'n9', relation: '行动' },
      { id: 'e1_10', from: 'n1', to: 'n10', relation: '行动' },
      { id: 'e3_11', from: 'n3', to: 'n11', relation: '优势' },
      { id: 'e3_12', from: 'n3', to: 'n12', relation: '局限' },
    ],
  };
  const allIds = graph.nodes.map((n) => n.id);
  const pinned = {
    n2: { x: -522.2, y: 278.5 },
    n3: { x: 569.9, y: 170.8 },
  };
  const measured = Object.fromEntries(
    graph.nodes.map((n) => [
      n.id,
      {
        width: CARD_WIDTH,
        height: n.id === 'n3' || n.id === 'n9' ? 156 : n.id === 'n10' ? 148 : 140,
      },
    ]),
  );

  // 1) 纵向模式：流式新卡 n9 / n10 与已锁定 n3 的真实测量包围盒零重叠，且 n2 / n3 严格零回弹
  const autoBaseline = computeTargetPositions(graph, 'vertical', {}, measured);
  const pos = computeTargetPositions(graph, 'vertical', pinned, measured);
  assert.deepEqual(pos['n2'], pinned.n2);
  assert.deepEqual(pos['n3'], pinned.n3);
  assertNoCardOverlap(pos, allIds, measured, 16);
  // 与 n3 无碰撞的未锁定节点保持原位不漂移
  assert.deepEqual(pos['n1'], autoBaseline['n1']);
  assert.deepEqual(pos['n6'], autoBaseline['n6']);
  // 新卡 n9 / n10 留在第 1 层水平行，不跳到根节点 n1 上方
  assert.ok(pos['n9']!.y >= autoBaseline['n1']!.y + measured['n1']!.height);
  assert.ok(pos['n10']!.y >= autoBaseline['n1']!.y + measured['n1']!.height);
  assert.deepEqual(computeTargetPositions(graph, 'vertical', pinned, measured), pos);

  // 2) 首帧尚未测量新卡 n9 / n10 高度（undefined）时，同样避让已测量的 n3 包围盒
  const partialMeasured = { ...measured };
  delete partialMeasured['n9'];
  delete partialMeasured['n10'];
  const firstFramePos = computeTargetPositions(graph, 'vertical', pinned, partialMeasured);
  assert.deepEqual(firstFramePos['n2'], pinned.n2);
  assert.deepEqual(firstFramePos['n3'], pinned.n3);
  assertNoCardOverlap(firstFramePos, allIds, partialMeasured, 16);

  // 3) 横向与放射模式同样保持锁定卡零回弹且新卡零重叠
  for (const mode of ['horizontal', 'radial'] as const) {
    const modeAuto = computeTargetPositions(graph, mode, {}, measured);
    const modePin = { n3: { x: modeAuto['n9']!.x + 40, y: modeAuto['n9']!.y + 20 } };
    const modePos = computeTargetPositions(graph, mode, modePin, measured);
    assert.deepEqual(modePos['n3'], modePin.n3);
    assertNoCardOverlap(modePos, allIds, measured, 16);
  }

  // 4) 双锁定卡并排成墙 + 级联避让：未锁定卡跨越整堵锁定墙且不与邻近未锁定卡重叠
  const wallGraph: ThinkingGraphState = {
    nodes: [
      { id: 'r', kind: 'issue', label: '根', parent_id: null },
      { id: 'p1', kind: 'option', label: '锁1', parent_id: 'r' },
      { id: 'p2', kind: 'option', label: '锁2', parent_id: 'r' },
      { id: 'u1', kind: 'action', label: '新卡1', parent_id: 'r' },
      { id: 'u2', kind: 'action', label: '新卡2', parent_id: 'r' },
    ],
    edges: [],
  };
  const wallAuto = computeTargetPositions(wallGraph, 'vertical', {});
  const wallPins = {
    p1: { x: wallAuto['u1']!.x, y: wallAuto['u1']!.y },
    p2: { x: wallAuto['u1']!.x + CARD_WIDTH + 12, y: wallAuto['u1']!.y },
  };
  const wallPos = computeTargetPositions(wallGraph, 'vertical', wallPins);
  assert.deepEqual(wallPos['p1'], wallPins.p1);
  assert.deepEqual(wallPos['p2'], wallPins.p2);
  // p1 与 p2 人为仅间隔 12px（无法塞入新卡），锁定卡本身保持原坐标，所有未锁定卡必须与任意卡片保持 >=16px 净距
  const wallIds = wallGraph.nodes.map((n) => n.id);
  for (let i = 0; i < wallIds.length; i += 1) {
    const idA = wallIds[i]!;
    for (let j = i + 1; j < wallIds.length; j += 1) {
      const idB = wallIds[j]!;
      if (idA in wallPins && idB in wallPins) continue;
      assertNoCardOverlap(wallPos, [idA, idB], undefined, 16);
    }
  }
});

test('BUG-20a4e0-R1-3: clampWheelAnchor clears top toolbar and effect pill when outer sub-ring opens', () => {
  // 1440x900 视口中 .tg-pane 高度约 847px，.tg-header 底边位于容器内 53px
  const band = computeWheelSafeBand({
    containerWidth: 1440,
    containerHeight: 847,
    headerBottomInContainer: 53,
    hasOuterRing: true,
  });
  // 顶部效果胶囊需避开顶栏及 3 层堆叠上浮（-20px）
  assert.ok(band.effectStageTop - 20 >= 53, `stacked pill would overlap header: top=${band.effectStageTop}`);
  assert.ok(band.topInset >= band.pillClearBottom);

  // 点击顶部节点 n1（靠近工具栏）时，夹紧后的外环顶端仍严格位于效果胶囊底边之下
  const anchored = clampWheelAnchor(650, 210, 1440, 847, true, band.topInset);
  assert.ok(
    anchored.y - WHEEL_R2_OUT > band.pillClearBottom,
    `outer ring top ${anchored.y - WHEEL_R2_OUT} overlaps pillClearBottom ${band.pillClearBottom}`,
  );
  assert.ok(
    anchored.y - WHEEL_OUTER_CLAMP_MARGIN >= band.pillClearBottom,
    `popped outer ring top ${anchored.y - WHEEL_OUTER_CLAMP_MARGIN} overlaps pillClearBottom ${band.pillClearBottom}`,
  );

  // 矮屏容器（如 420px，marginY=min(196, 420*0.45)=189）不得导致 minY > maxY 越界反转
  const shortMarginY = Math.min(196, 420 * 0.45);
  const shortAnchored = clampWheelAnchor(650, 80, 1440, 420, true, band.topInset);
  assert.ok(Number.isFinite(shortAnchored.y));
  assert.ok(shortAnchored.y >= shortMarginY && shortAnchored.y <= 420 - shortMarginY);

  // 若因容器极矮或顶栏很高导致外环仍侵入顶部胶囊带，而下方仍有空间，则自动把效果胶囊翻转到底部
  const flippedBand = computeWheelSafeBand({
    containerWidth: 1440,
    containerHeight: 620,
    headerBottomInContainer: 120,
    hasOuterRing: true,
    anchorY: 320,
  });
  assert.equal(flippedBand.flipEffectBottom, true);
});

test('BUG-20a4e0-R1-5: radar minimap exclusion rect keeps 12-node candidate cards completely uncovered', () => {
  const container = { width: 1440, height: 847 };
  const safeInsets = { top: 82, right: 36, bottom: 108, left: 416 };

  // <12 节点 / 折叠 / 窄屏不产生雷达避让区
  assert.equal(computeRadarExclusionRect(container, 11, false), null);
  assert.equal(computeRadarExclusionRect(container, 12, true), null);
  assert.equal(computeRadarExclusionRect({ width: 640, height: 800 }, 12, false), null);

  const radarRect = computeRadarExclusionRect(container, 12, false);
  assert.ok(radarRect);
  assert.ok(radarRect.left < 1258 && radarRect.top < 660);

  // 复现 2 棵宽树共 12 节点（d_c763b2_2 位于树 1 最右侧，底部 ✕ 按钮曾被 12 节点雷达覆盖）
  const graph12: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '核心订单服务架构选型', parent_id: null },
      { id: 'n2', kind: 'option', label: 'CockroachDB 分布式数据库', parent_id: 'n1' },
      { id: 'n4', kind: 'fact', label: '跨机房延迟预算', parent_id: 'n2' },
      { id: 'n_manual', kind: 'fact', label: '云厂商锁态风险提示', parent_id: 'n1', origin: 'node_input' },
      { id: 'd_c763b2_1', kind: 'option', label: 'AWS Aurora全局数据库集群', parent_id: 'n1', stage: 'candidate' },
      { id: 'd_c763b2_2', kind: 'option', label: 'Cassandra分布式存储方案', parent_id: 'n1', stage: 'candidate' },
      { id: 't2', kind: 'issue', label: '前端工程微前端架构选型', parent_id: null },
      { id: 't2_opt', kind: 'option', label: '微前端架构迁移', parent_id: 't2' },
      { id: 't2_c1', kind: 'fact', label: '构建耗时下降 40%', parent_id: 't2_opt' },
      { id: 't2_c2', kind: 'fact', label: 'PR 合并周期缩短', parent_id: 't2_opt' },
      { id: 't2_c3', kind: 'fact', label: '独立发布频次翻倍', parent_id: 't2_opt' },
      { id: 't2_g', kind: 'ghost_question', label: '迁移后效率提升证明', parent_id: 't2_opt' },
    ],
    edges: [],
  };
  const measured = Object.fromEntries(
    graph12.nodes.map((n) => [
      n.id,
      { width: CARD_WIDTH, height: n.stage === 'candidate' ? 210 : 128 },
    ]),
  );
  const targets = computeTargetPositions(graph12, 'vertical', {}, measured);
  const tree1Ids = ['n1', 'n2', 'n4', 'n_manual', 'd_c763b2_1', 'd_c763b2_2'];

  // 故意构造一个把 d_c763b2_2 压在雷达底下的旧视口，验证 areNodesReadableInSafeViewport 能准确判为不可读
  const d2 = targets['d_c763b2_2']!;
  const overlappingVp = {
    x: 1320 - (d2.x + CARD_WIDTH / 2) * 0.86,
    y: 740 - (d2.y + 180) * 0.86,
    zoom: 0.86,
  };
  assert.equal(
    areNodesReadableInSafeViewport(
      ['d_c763b2_2'],
      targets,
      measured,
      overlappingVp,
      container,
      safeInsets,
      0.6,
      0,
      [radarRect],
    ),
    false,
  );

  // 传入 exclusionRects 后，computeFocusViewport 必须保持树 1 全部卡片（含 d_c763b2_2）无遮挡且可读（>= 0.60）
  const vp = computeFocusViewport(tree1Ids, targets, measured, container, safeInsets, {
    anchorNodeId: 'n1',
    latestNodeId: 'd_c763b2_2',
    minZoom: 0.6,
    maxZoom: 1.04,
    readableMinZoom: 0.6,
    exclusionRects: [radarRect],
  });
  assert.ok(vp);
  assert.ok(vp.zoom >= 0.6 && vp.zoom <= 1.04, `expected readable zoom, got ${vp.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(
      tree1Ids,
      targets,
      measured,
      vp,
      container,
      safeInsets,
      0.6,
      0,
      [radarRect],
    ),
    true,
  );
});

test('BUG-20a4e0-R1-6: balanced auto viewport prevents right-edge clipping, 41% micro-zoom, and post-prune overflow', () => {
  const container = { width: 1440, height: 847 };
  const safeInsets = { top: 82, right: 36, bottom: 108, left: 416 };

  // 子场景 (1)：n3 抢跑生成 n5 后（共 7 节点），整图可在一屏 60%-106% 内无裁切呈现
  const graph7: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '核心订单服务架构选型', parent_id: null },
      { id: 'n2', kind: 'option', label: 'CockroachDB 分布式数据库', parent_id: 'n1' },
      { id: 'n4', kind: 'fact', label: '跨机房延迟预算', parent_id: 'n2' },
      { id: 't2', kind: 'issue', label: '前端工程微前端架构选型', parent_id: null },
      { id: 't2_opt', kind: 'option', label: '微前端架构迁移', parent_id: 't2' },
      { id: 'n5', kind: 'fact', label: '研发效率量化指标', parent_id: 't2_opt' },
      { id: 'n3', kind: 'ghost_question', label: '迁移后效率提升证明', parent_id: 't2_opt' },
    ],
    edges: [],
  };
  const targets7 = computeTargetPositions(graph7, 'vertical', {});
  const ids7 = graph7.nodes.map((n) => n.id);
  const vp7 = computeBalancedAutoViewport({
    graph: graph7,
    allNodeIds: ids7,
    targetPositions: targets7,
    measuredSizes: undefined,
    containerSize: container,
    safeInsets,
    focusAnchorIds: ['n5', 'n3'],
  });
  assert.ok(vp7);
  assert.ok(vp7.zoom >= 0.6 && vp7.zoom <= 1.06, `expected 0.60-1.06 zoom, got ${vp7.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(ids7, targets7, undefined, vp7, container, safeInsets, 0.6, 0),
    true,
  );

  // 子场景 (2)：12 节点超宽双树（2232px 宽），full-fit 会缩到 ~41%，balanced auto viewport 应聚焦当前树并保持 >=60%
  const graph12: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '核心订单服务架构选型', parent_id: null },
      { id: 'n2', kind: 'option', label: 'CockroachDB 分布式数据库', parent_id: 'n1' },
      { id: 'n4', kind: 'fact', label: '跨机房延迟预算', parent_id: 'n2' },
      { id: 'n_manual', kind: 'fact', label: '云厂商锁态风险提示', parent_id: 'n1', origin: 'node_input' },
      { id: 'd_c763b2_1', kind: 'option', label: 'AWS Aurora全局数据库集群', parent_id: 'n1' },
      { id: 'd_c763b2_2', kind: 'option', label: 'Cassandra分布式存储方案', parent_id: 'n1', stage: 'candidate' },
      { id: 't2', kind: 'issue', label: '前端工程微前端架构选型', parent_id: null },
      { id: 't2_opt', kind: 'option', label: '微前端架构迁移', parent_id: 't2' },
      { id: 't2_c1', kind: 'fact', label: '构建耗时下降 40%', parent_id: 't2_opt' },
      { id: 't2_c2', kind: 'fact', label: 'PR 合并周期缩短', parent_id: 't2_opt' },
      { id: 't2_c3', kind: 'fact', label: '独立发布频次翻倍', parent_id: 't2_opt' },
      { id: 't2_g', kind: 'ghost_question', label: '迁移后效率提升证明', parent_id: 't2_opt' },
    ],
    edges: [],
  };
  const targets12 = computeTargetPositions(graph12, 'vertical', {});
  const ids12 = graph12.nodes.map((n) => n.id);
  const fullFit12 = computeSafeFitAllViewport(ids12, targets12, undefined, container, safeInsets);
  assert.ok(fullFit12 && fullFit12.zoom < 0.5, `expected ultra-wide full fit < 0.50, got ${fullFit12?.zoom}`);

  const radar12 = computeRadarExclusionRect(container, 12, false)!;
  const vp12 = computeBalancedAutoViewport({
    graph: graph12,
    allNodeIds: ids12,
    targetPositions: targets12,
    measuredSizes: undefined,
    containerSize: container,
    safeInsets,
    focusAnchorIds: ['d_c763b2_1', 'n1'],
    exclusionRects: [radar12],
  });
  assert.ok(vp12);
  assert.ok(vp12.zoom >= 0.6 && vp12.zoom <= 1.06, `expected balanced zoom >= 0.60, got ${vp12.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(
      ['n1', 'n2', 'n4', 'n_manual', 'd_c763b2_1', 'd_c763b2_2'],
      targets12,
      undefined,
      vp12,
      container,
      safeInsets,
      0.6,
      0,
      [radar12],
    ),
    true,
  );

  // 子场景 (3)：修改第 1 格剪枝为 3 张孤立卡片，全部卡片须落在未遮挡安全区内且不溢出 1440px 右界
  const graph3: ThinkingGraphState = {
    nodes: [
      { id: 'd_c763b2_1', kind: 'option', label: 'AWS Aurora全局数据库集群', parent_id: null, origin: 'ai_diverged' },
      { id: 'd_c763b2_3', kind: 'option', label: '自建 MySQL 分库分表过渡方案', parent_id: null, origin: 'ai_diverged' },
      { id: 'n_manual_my4ph20r_886z', kind: 'fact', label: '云厂商锁态风险提示', parent_id: null, origin: 'node_input' },
    ],
    edges: [],
  };
  const targets3 = computeTargetPositions(graph3, 'vertical', {});
  const ids3 = graph3.nodes.map((n) => n.id);
  const vp3 = computeBalancedAutoViewport({
    graph: graph3,
    allNodeIds: ids3,
    targetPositions: targets3,
    measuredSizes: undefined,
    containerSize: container,
    safeInsets,
    focusAnchorIds: [],
  });
  assert.ok(vp3);
  assert.ok(vp3.zoom >= 0.6 && vp3.zoom <= 1.06, `expected readable zoom for 3 orphan cards, got ${vp3.zoom}`);
  assert.equal(
    areNodesReadableInSafeViewport(ids3, targets3, undefined, vp3, container, safeInsets, 0.6, 0),
    true,
  );
  for (const id of ids3) {
    const pos = targets3[id]!;
    const rightScreen: number = (pos.x + CARD_WIDTH) * vp3.zoom + vp3.x;
    assert.ok(rightScreen <= container.width - 16, `orphan card ${id} overflows right edge: ${rightScreen}`);
  }
});

test('BUG-oop3wb-R2-4: fullscreen safe insets clear floating top chrome and bottom dock at 1440x900 and 1024x768', () => {
  assert.ok(DEFAULT_FULLSCREEN_SAFE_INSETS.top >= 64);
  assert.ok(DEFAULT_FULLSCREEN_SAFE_INSETS.bottom >= 52);

  // 实测 MCP 画板全屏画布几何：chrome bottom 在容器内 58px，dock top 距底 42px
  const measured = computeFullscreenSafeInsets({
    paneTop: 87,
    paneBottom: 847,
    chromeBottom: 145,
    chromeHeight: 46,
    dockTop: 805,
    dockHeight: 30,
  });
  assert.equal(measured.top, 68);
  assert.equal(measured.bottom, 52);
  assert.equal(measured.left, 24);
  assert.equal(measured.right, 24);

  // 窄屏换行后顶栏增高到 104px（paneTop=87 -> chromeBottom=191），必须动态抬高 top
  const wrapped = computeFullscreenSafeInsets({
    paneTop: 87,
    paneBottom: 847,
    chromeBottom: 191,
    chromeHeight: 96,
    dockTop: 805,
    dockHeight: 30,
  });
  assert.equal(wrapped.top, 114);

  // 合成 7 张卡片三层竖向图谱，验证 1440x760 与 1024x628 下根节点顶边不进入顶栏、末行底边不进入底栏
  const nodes: ThinkingGraphState['nodes'] = [
    { id: 'dbg_root', kind: 'issue', label: '线上卡点', parent_id: null, stage: 'committed' },
    { id: 'dbg_h1', kind: 'option', label: '根因分支 A', parent_id: 'dbg_root', stage: 'committed' },
    { id: 'dbg_pitfall', kind: 'con', label: '高频踩坑', parent_id: 'dbg_root', stage: 'committed' },
    { id: 'dbg_source_doc', kind: 'source', label: '新知识文献', parent_id: 'dbg_root', stage: 'committed' },
    { id: 'dbg_cand', kind: 'conclusion', label: '回归结论', parent_id: 'dbg_root', stage: 'candidate' },
    { id: 'dbg_formula', kind: 'formula', label: '复杂度对比', parent_id: 'dbg_h1', stage: 'committed' },
    { id: 'dbg_fix', kind: 'action', label: '修复补丁', parent_id: 'dbg_h1', stage: 'committed' },
  ];
  const measuredSizes = {
    dbg_root: { width: 248, height: 199 },
    dbg_h1: { width: 248, height: 220 },
    dbg_pitfall: { width: 248, height: 198 },
    dbg_source_doc: { width: 248, height: 201 },
    dbg_cand: { width: 248, height: 255 },
    dbg_formula: { width: 248, height: 219 },
    dbg_fix: { width: 248, height: 241 },
  };
  const graph: ThinkingGraphState = { nodes, edges: [] };
  const targets = computeTargetPositions(graph, 'vertical', {}, measuredSizes);
  const allIds = nodes.map((n) => n.id);

  for (const container of [
    { width: 1440, height: 760 },
    { width: 1024, height: 628 },
  ]) {
    const vp = computeSafeFitAllViewport(allIds, targets, measuredSizes, container, measured);
    assert.ok(vp, `expected viewport for ${container.width}x${container.height}`);
    const rootTop = targets.dbg_root!.y * vp.zoom + vp.y;
    const fixBottom = (targets.dbg_fix!.y + measuredSizes.dbg_fix.height) * vp.zoom + vp.y;
    assert.ok(
      rootTop >= 58 + 12,
      `root top ${rootTop.toFixed(1)} must clear 58px top chrome in ${container.width}x${container.height}`,
    );
    assert.ok(
      fixBottom <= container.height - 42 - 12,
      `fix bottom ${fixBottom.toFixed(1)} must clear 42px bottom dock in ${container.width}x${container.height}`,
    );
  }
});

test('BUG-36f765-R4-3: single wide 8-10 card tree stays fully inside left-docked safe viewport instead of zooming to 86%-104%', () => {
  const container = { width: 1440, height: 900 };
  const safeInsets = { top: 82, right: 36, bottom: 108, left: 416 };
  const safeInsetsInitial = { top: 76, right: 36, bottom: 108, left: 440 };

  const makeStarTree = (childCount: number): ThinkingGraphState => {
    const nodes: ThinkingGraphState['nodes'] = [
      { id: 'n1', kind: 'issue', label: '首屏延迟优化与状态机设计', parent_id: null },
    ];
    const edges: ThinkingGraphState['edges'] = [];
    for (let i = 0; i < childCount; i += 1) {
      const id = `n${i + 2}`;
      nodes.push({ id, kind: i === 4 ? 'con' : 'fact', label: `子卡片 ${i + 2}`, parent_id: 'n1' });
      edges.push({ id: `e_n1_${id}`, from: 'n1', to: id, relation: '' });
    }
    return { nodes, edges };
  };

  for (const [label, childCount, focusAnchors, insets] of [
    ['8 cards manual sync', 7, ['n1', 'n8'], safeInsets],
    ['8 cards post-reload safeInsets update', 7, [], safeInsetsInitial],
    ['10 cards auto stream settle', 9, ['n1', 'n10'], safeInsets],
  ] as const) {
    const graph = makeStarTree(childCount);
    const targets = computeTargetPositions(graph, 'vertical', {});
    const allIds = graph.nodes.map((n) => n.id);
    const vp = computeBalancedAutoViewport({
      graph,
      allNodeIds: allIds,
      targetPositions: targets,
      measuredSizes: undefined,
      containerSize: container,
      safeInsets: insets,
      focusAnchorIds: focusAnchors,
    });
    assert.ok(vp, `${label}: expected viewport`);
    assert.ok(
      vp.zoom < 0.65,
      `${label}: expected zoomed-out safe fit (< 0.65) so all cards fit, got ${vp.zoom}`,
    );
    assert.equal(
      areNodesReadableInSafeViewport(allIds, targets, undefined, vp, container, insets, 0.12, 0),
      true,
      `${label}: all cards must lie inside the left-docked safe viewport`,
    );
    for (const id of allIds) {
      const pos = targets[id]!;
      const leftScreen: number = pos.x * vp.zoom + vp.x;
      const rightScreen: number = (pos.x + CARD_WIDTH) * vp.zoom + vp.x;
      assert.ok(
        leftScreen >= insets.left,
        `${label}: card ${id} left ${leftScreen.toFixed(1)} occluded by left pod (${insets.left})`,
      );
      assert.ok(
        rightScreen <= container.width - insets.right,
        `${label}: card ${id} right ${rightScreen.toFixed(1)} clips viewport right edge`,
      );
    }
  }
});

test('BUG-17fbf1-R1-2: resolveSiblingSpringClearance prevents mid-flight sibling overlap between conclusion and ghost_question', () => {
  const nodes: ThinkingNode[] = [
    { id: 'n_root', kind: 'issue', label: '选型议题', parent_id: null, origin: 'body', stage: 'committed' },
    { id: 'n_conclusion_aa010e', kind: 'conclusion', label: '核心主张', parent_id: 'n_root', origin: 'body', stage: 'committed' },
    { id: 'g_21aa36', kind: 'ghost_question', label: '思考盲点', parent_id: 'n_root', origin: 'body', stage: 'committed' },
  ];
  const targets = {
    n_root: { x: 0, y: 0 },
    n_conclusion_aa010e: { x: -138.7, y: 164 },
    g_21aa36: { x: 138.7, y: 164 },
  };
  const measuredSizes = {
    n_root: { width: 248, height: 112 },
    n_conclusion_aa010e: { width: 248, height: 164 },
    g_21aa36: { width: 248, height: 130 },
  };

  // Frame 0 (n_conclusion still at x=0, ghost at target x=138.7) & mid-flight (t=0.10s: cX=-77.3, gX=105.9, gY=125.9)
  const frames = [
    { n_root: { x: 0, y: 0 }, n_conclusion_aa010e: { x: 0, y: 164 }, g_21aa36: { x: 138.7, y: 164 } },
    { n_root: { x: 0, y: 0 }, n_conclusion_aa010e: { x: 0, y: 164 }, g_21aa36: { x: 61, y: 74 } },
    { n_root: { x: 0, y: 0 }, n_conclusion_aa010e: { x: -77.3, y: 164 }, g_21aa36: { x: 105.9, y: 125.9 } },
  ];
  for (const frame of frames) {
    const resolved = resolveSiblingSpringClearance(nodes, frame, targets, measuredSizes, 'vertical');
    const cPos = resolved.n_conclusion_aa010e!;
    const gPos = resolved.g_21aa36!;
    const gap = gPos.x - (cPos.x + CARD_WIDTH);
    assert.ok(
      gap >= 23.9,
      `expected >=24px horizontal clearance between DEC and GAP, got ${gap.toFixed(2)} (cX=${cPos.x}, gX=${gPos.x})`,
    );
  }

  // Pinned sibling must stay fixed (dx=0, dy=0) while unpinned sibling shifts clear
  const pinnedFrame = {
    n_root: { x: 0, y: 0 },
    n_conclusion_aa010e: { x: -20, y: 164 },
    g_21aa36: { x: 100, y: 164 },
  };
  const withPin = resolveSiblingSpringClearance(
    nodes,
    pinnedFrame,
    targets,
    measuredSizes,
    'vertical',
    new Set(['n_conclusion_aa010e']),
  );
  assert.deepEqual(withPin.n_conclusion_aa010e, pinnedFrame.n_conclusion_aa010e);
  assert.ok(withPin.g_21aa36!.x >= pinnedFrame.n_conclusion_aa010e.x + CARD_WIDTH + 23.9);

  // Overlapping targets (e.g. collapsing/folding into parent) must be left untouched
  const foldingTargets = {
    n_root: { x: 0, y: 0 },
    n_conclusion_aa010e: { x: 0, y: 40 },
    g_21aa36: { x: 0, y: 40 },
  };
  const foldingFrame = {
    n_root: { x: 0, y: 0 },
    n_conclusion_aa010e: { x: -10, y: 80 },
    g_21aa36: { x: 10, y: 80 },
  };
  const foldingOut = resolveSiblingSpringClearance(nodes, foldingFrame, foldingTargets, measuredSizes, 'vertical');
  assert.equal(foldingOut, foldingFrame);

  // Already separated settled siblings return the exact input reference (zero allocations)
  const settledFrame = {
    n_root: { x: 0, y: 0 },
    n_conclusion_aa010e: { x: -138.7, y: 164 },
    g_21aa36: { x: 138.7, y: 164 },
  };
  const settledOut = resolveSiblingSpringClearance(nodes, settledFrame, targets, measuredSizes, 'vertical');
  assert.equal(settledOut, settledFrame);
});
