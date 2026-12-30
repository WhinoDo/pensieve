import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { CARD_HEIGHT, CARD_WIDTH } from './layout.ts';
import {
  buildDotRoamScene,
  CARD_CORNER_RADIUS,
  clampPointInsideCard,
  computeFreeFlightEdgePanViewport,
  computeOrbSurfaceVisual,
  computeRailTravelDurationMs,
  computeRoamArrivalViewport,
  computeWaterRippleRings,
  createInitialDotRoamState,
  DOT_CONFINEMENT_INSET,
  DOT_EMERGE_DURATION_MS,
  DOT_EMERGE_PORT_GRACE_MS,
  DOT_IDLE_SUBMERGE_DELAY_MS,
  DOT_SUBMERGE_DURATION_MS,
  evalCubicBezier,
  PORT_NORMAL_DEPTH,
  resolveRailTravelDirection,
  segmentToSegmentDistance,
  stepDotRoamPhysics,
} from './dotRoam.ts';
import type { Point2D, ThinkingEdge, ThinkingNode } from './types.ts';

function makeNode(id: string, parentId: string | null, kind: ThinkingNode['kind'] = 'issue'): ThinkingNode {
  return {
    id,
    kind,
    label: `节点-${id}`,
    parent_id: parentId,
  };
}

function makeEdge(id: string, from: string, to: string): ThinkingEdge {
  return {
    id,
    from,
    to,
    relation: '拆解',
  };
}

test('segmentToSegmentDistance 精确检测二维线段交叉', () => {
  const hit = segmentToSegmentDistance(
    { x: 80, y: 120 },
    { x: 170, y: 120 },
    { x: 124, y: 96 },
    { x: 124, y: 148 },
  );
  assert.ok(hit.distance < 1e-6);
  assert.ok(Math.abs(hit.pointOnB.x - 124) < 1e-4);
  assert.ok(Math.abs(hit.pointOnB.y - 120) < 1e-4);
});

test('严格卡内约束：持续按住无连线方向键（四边与四角）绝不飞出当前卡片，且卡片平移时光点随行', () => {
  const nodes: ThinkingNode[] = [makeNode('solo', null, 'issue')];
  const positions: Record<string, Point2D> = { solo: { x: 100, y: 200 } };
  const scene = buildDotRoamScene(nodes, [], positions, undefined, 'vertical');
  const card = scene.cardsById.get('solo')!;

  const dirs: Point2D[] = [
    { x: -1, y: 0 },
    { x: 1, y: 0 },
    { x: 0, y: -1 },
    { x: 0, y: 1 },
    { x: -1, y: -1 },
    { x: 1, y: 1 },
  ];

  for (const dir of dirs) {
    let st = createInitialDotRoamState({ x: card.centerX, y: card.centerY }, 'solo');
    let now = 100;
    for (let f = 0; f < 140; f += 1) {
      now += 16;
      const res = stepDotRoamPhysics(st, dir, scene, 0.016, now, 0.5, { boost: true });
      st = res.state;
      assert.equal(st.phase, 'free');
      assert.ok(st.pos.x >= card.x + DOT_CONFINEMENT_INSET - 1e-4);
      assert.ok(st.pos.x <= card.x + card.width - DOT_CONFINEMENT_INSET + 1e-4);
      assert.ok(st.pos.y >= card.y + DOT_CONFINEMENT_INSET - 1e-4);
      assert.ok(st.pos.y <= card.y + card.height - DOT_CONFINEMENT_INSET + 1e-4);
    }
  }

  // 四角圆弧精确裁切校验：
  // 1) 默认光点半径（DOT_CONFINEMENT_INSET = 8.5）压向左上角 (100, 200) 时，光点外沿最靠角点仍严格落在 8px 圆角内
  const cornerClamped = clampPointInsideCard({ x: 90, y: 190 }, card);
  const cx = card.x + CARD_CORNER_RADIUS;
  const cy = card.y + CARD_CORNER_RADIUS;
  const diagOffset = DOT_CONFINEMENT_INSET / Math.SQRT2;
  const orbOuterCornerX = cornerClamped.point.x - diagOffset;
  const orbOuterCornerY = cornerClamped.point.y - diagOffset;
  assert.ok(
    Math.hypot(orbOuterCornerX - cx, orbOuterCornerY - cy) <= CARD_CORNER_RADIUS + 1e-4,
    `expected orb outer rim inside ${CARD_CORNER_RADIUS}px rounded corner`,
  );

  // 2) 当传入更小内缩（inset < CARD_CORNER_RADIUS）时，圆心被严格裁切在 R - inset 同心圆弧内
  const smallInset = 4;
  const smallInsetClamped = clampPointInsideCard({ x: 90, y: 190 }, card, smallInset);
  const smallInnerRadius = CARD_CORNER_RADIUS - smallInset;
  assert.ok(
    Math.hypot(smallInsetClamped.point.x - cx, smallInsetClamped.point.y - cy) <=
      smallInnerRadius + 1e-4,
  );

  // 卡片发生布局平移（如切换方向/拖拽）时光点保持在平移后的卡片内相对偏移处，不滞留原坐标
  const tracked = createInitialDotRoamState(
    { x: card.centerX + 20, y: card.centerY },
    'solo',
    { x: card.centerX, y: card.centerY },
  );
  const movedScene = buildDotRoamScene(nodes, [], { solo: { x: 460, y: 520 } }, undefined, 'vertical');
  const movedCard = movedScene.cardsById.get('solo')!;
  const afterMove = stepDotRoamPhysics(tracked, { x: 0, y: 0 }, movedScene, 0.016, 500, 1);
  assert.ok(Math.abs(afterMove.state.pos.x - (movedCard.centerX + 20)) < 0.5);
  assert.ok(Math.abs(afterMove.state.pos.y - movedCard.centerY) < 0.5);
});

test('单次点按方向键步长精细受控（约 4~9px），且不受画布缩小缩放倍数放大', () => {
  const nodes: ThinkingNode[] = [makeNode('solo', null, 'issue')];
  const scene = buildDotRoamScene(nodes, [], { solo: { x: 0, y: 0 } }, undefined, 'vertical');
  const card = scene.cardsById.get('solo')!;

  const measureTapStep = (holdFrames: number, zoom: number): number => {
    let st = createInitialDotRoamState({ x: card.centerX, y: card.centerY }, 'solo');
    let now = 100;
    for (let f = 0; f < holdFrames; f += 1) {
      now += 16;
      st = stepDotRoamPhysics(st, { x: 1, y: 0 }, scene, 0.016, now, zoom).state;
    }
    // 松开方向键后让阻尼刹停
    for (let f = 0; f < 15; f += 1) {
      now += 16;
      st = stepDotRoamPhysics(st, { x: 0, y: 0 }, scene, 0.016, now, zoom).state;
    }
    return st.pos.x - card.centerX;
  };

  // 64ms（4 帧）短按步长约 4~6px，96ms（6 帧）常按步长约 7~10px
  const tapShortZoom1 = measureTapStep(4, 1.0);
  const tapShortZoomHalf = measureTapStep(4, 0.5);
  const tapMediumZoom1 = measureTapStep(6, 1.0);

  assert.ok(tapShortZoom1 >= 2.5 && tapShortZoom1 <= 8, `unexpected short tap: ${tapShortZoom1}`);
  assert.ok(Math.abs(tapShortZoom1 - tapShortZoomHalf) < 0.05);
  assert.ok(tapMediumZoom1 >= 5.5 && tapMediumZoom1 <= 11.5, `unexpected medium tap: ${tapMediumZoom1}`);
});

test('纵向图谱：光点在父卡内向下贴近底边连线端口自动滑索穿梭至子卡，并可反向滑回父卡', () => {
  const nodes: ThinkingNode[] = [makeNode('root', null, 'issue'), makeNode('child', 'root', 'option')];
  const edges: ThinkingEdge[] = [makeEdge('e_root_child', 'root', 'child')];
  const positions: Record<string, Point2D> = {
    root: { x: 0, y: 0 },
    child: { x: 0, y: 148 },
  };
  const scene = buildDotRoamScene(nodes, edges, positions, undefined, 'vertical');
  assert.equal(scene.edges.length, 1);

  const rootCard = scene.cardsById.get('root')!;
  const childCard = scene.cardsById.get('child')!;
  let state = createInitialDotRoamState({ x: rootCard.centerX, y: rootCard.centerY }, 'root');

  let enteredEdgeId: string | null = null;
  let arrivedNodeId: string | null = null;
  let now = 1000;

  // 持续按住向下方向键：卡内平稳移到底边端口 -> 进入 rail -> 自动滑达子卡中心
  for (let frame = 0; frame < 90; frame += 1) {
    now += 16;
    const res = stepDotRoamPhysics(state, { x: 0, y: 1 }, scene, 0.016, now, 1);
    state = res.state;
    for (const ev of res.events) {
      if (ev.type === 'rail_enter') {
        enteredEdgeId = ev.edgeId;
        assert.equal(ev.targetNodeId, 'child');
      } else if (ev.type === 'rail_arrive') {
        arrivedNodeId = ev.targetNodeId;
      }
    }
    if (arrivedNodeId) break;
  }

  assert.equal(enteredEdgeId, 'e_root_child');
  assert.equal(arrivedNodeId, 'child');
  assert.equal(state.phase, 'free');
  assert.equal(state.activeCardId, 'child');
  assert.equal(state.disarmedEdgeId, 'e_root_child');
  assert.ok(Math.abs(state.pos.x - childCard.centerX) < 0.5);
  assert.ok(Math.abs(state.pos.y - childCard.centerY) < 0.5);

  // 抵达瞬间（130ms 落位保护窗口内）保持稳泊不越站；且反方向远离端口时不误吸
  const settleStep = stepDotRoamPhysics(state, { x: 0, y: 1 }, scene, 0.016, now + 40, 1);
  assert.equal(settleStep.state.phase, 'free');
  assert.equal(settleStep.events.length, 0);

  // 落位保护与冷却过后，按向上方向键触碰子卡顶边端口可沿原连线滑回父卡
  now += 280;
  let returnedToRoot = false;
  for (let frame = 0; frame < 90; frame += 1) {
    now += 16;
    const res = stepDotRoamPhysics(state, { x: 0, y: -1 }, scene, 0.016, now, 1);
    state = res.state;
    for (const ev of res.events) {
      if (ev.type === 'rail_arrive' && ev.targetNodeId === 'root') {
        returnedToRoot = true;
      }
    }
    if (returnedToRoot) break;
  }
  assert.equal(returnedToRoot, true);
  assert.equal(state.activeCardId, 'root');
});

test('远离端口移动不误吸：即使位于端口捕获半径内，朝卡内反向移动绝不触发滑索', () => {
  const nodes: ThinkingNode[] = [makeNode('root', null, 'issue'), makeNode('child', 'root', 'option')];
  const edges: ThinkingEdge[] = [makeEdge('e_rc', 'root', 'child')];
  const scene = buildDotRoamScene(
    nodes,
    edges,
    { root: { x: 0, y: 0 }, child: { x: 0, y: 148 } },
    undefined,
    'vertical',
  );
  const rootCard = scene.cardsById.get('root')!;
  // 紧贴底边端口内壁（距底边 8.5px < PORT_CAPTURE_RADIUS），但按向上键离开端口
  const nearBottom = createInitialDotRoamState(
    { x: rootCard.centerX, y: rootCard.y + rootCard.height - DOT_CONFINEMENT_INSET },
    'root',
  );
  nearBottom.activeCardAnchor = { x: rootCard.centerX, y: rootCard.centerY };
  const step = stepDotRoamPhysics(nearBottom, { x: 0, y: -1 }, scene, 0.016, 500, 1);
  assert.equal(step.state.phase, 'free');
  assert.equal(step.events.length, 0);
  assert.ok(step.state.pos.y < nearBottom.pos.y);
});

test('纵向多分支宽间隔端口：3 条子连线在底边拉开 ≥ 70px，光点驶向对应端口即精准直达该分支', () => {
  const nodes: ThinkingNode[] = [
    makeNode('root', null, 'issue'),
    makeNode('left_c', 'root', 'pro'),
    makeNode('mid_c', 'root', 'option'),
    makeNode('right_c', 'root', 'con'),
  ];
  const edges: ThinkingEdge[] = [
    makeEdge('e_left', 'root', 'left_c'),
    makeEdge('e_mid', 'root', 'mid_c'),
    makeEdge('e_right', 'root', 'right_c'),
  ];
  const positions: Record<string, Point2D> = {
    root: { x: 0, y: 0 },
    left_c: { x: -300, y: 156 },
    mid_c: { x: 0, y: 156 },
    right_c: { x: 300, y: 156 },
  };
  const scene = buildDotRoamScene(nodes, edges, positions, undefined, 'vertical');
  const rootCard = scene.cardsById.get('root')!;
  const rootPorts = [...(scene.portsByCardId.get('root') ?? [])].sort((a, b) => a.point.x - b.point.x);
  assert.equal(rootPorts.length, 3);
  assert.ok(rootPorts[1]!.point.x - rootPorts[0]!.point.x >= 70);
  assert.ok(rootPorts[2]!.point.x - rootPorts[1]!.point.x >= 70);

  const pickTargetAtPortX = (portX: number): string | null => {
    let st = createInitialDotRoamState(
      { x: portX, y: rootCard.y + rootCard.height - PORT_NORMAL_DEPTH - 6 },
      'root',
      { x: rootCard.centerX, y: rootCard.centerY },
    );
    let now = 500;
    for (let i = 0; i < 60; i += 1) {
      now += 16;
      const step = stepDotRoamPhysics(st, { x: 0, y: 1 }, scene, 0.016, now, 1);
      st = step.state;
      const enter = step.events.find((e) => e.type === 'rail_enter');
      if (enter && enter.type === 'rail_enter') return enter.targetNodeId;
    }
    return null;
  };

  assert.equal(pickTargetAtPortX(rootPorts[0]!.point.x), 'left_c');
  assert.equal(pickTargetAtPortX(rootPorts[1]!.point.x), 'mid_c');
  assert.equal(pickTargetAtPortX(rootPorts[2]!.point.x), 'right_c');
});

test('放射布局：精确计算边框交点端口，卡内向无连线方向移动不越界，向右触碰东侧端口直达目标卡', () => {
  const nodes: ThinkingNode[] = [makeNode('center', null, 'issue'), makeNode('east', 'center', 'fact')];
  const edges: ThinkingEdge[] = [makeEdge('e_east', 'center', 'east')];
  const positions: Record<string, Point2D> = {
    center: { x: -CARD_WIDTH / 2, y: -CARD_HEIGHT / 2 },
    east: { x: 340 - CARD_WIDTH / 2, y: -CARD_HEIGHT / 2 },
  };
  const scene = buildDotRoamScene(nodes, edges, positions, undefined, 'radial');
  const centerCard = scene.cardsById.get('center')!;
  const centerPorts = scene.portsByCardId.get('center') ?? [];
  assert.equal(centerPorts.length, 1);
  // 东侧连线穿出中心卡片右边框 x = +CARD_WIDTH / 2
  assert.ok(Math.abs(centerPorts[0]!.point.x - CARD_WIDTH / 2) < 0.5);

  // 向左推到底也严格留在中心卡片左内壁内，绝不飞出
  let stLeft = createInitialDotRoamState({ x: 0, y: 0 }, 'center');
  let now = 100;
  for (let i = 0; i < 120; i += 1) {
    now += 16;
    stLeft = stepDotRoamPhysics(stLeft, { x: -1, y: 0 }, scene, 0.016, now, 1).state;
    assert.ok(stLeft.pos.x >= centerCard.x + DOT_CONFINEMENT_INSET - 1e-4);
  }

  // 向右移到东侧边框端口即进入滑索直达 east
  let stRight = createInitialDotRoamState({ x: 0, y: 0 }, 'center');
  let capturedTarget: string | null = null;
  now = 100;
  for (let i = 0; i < 120; i += 1) {
    now += 16;
    const step = stepDotRoamPhysics(stRight, { x: 1, y: 0 }, scene, 0.016, now, 1);
    stRight = step.state;
    const enter = step.events.find((e) => e.type === 'rail_enter');
    if (enter && enter.type === 'rail_enter') {
      capturedTarget = enter.targetNodeId;
      break;
    }
  }
  assert.equal(capturedTarget, 'east');
});

test('resolveRailTravelDirection 与 reducedMotion 零延迟直达', () => {
  const nodes: ThinkingNode[] = [makeNode('a', null), makeNode('b', 'a')];
  const edges: ThinkingEdge[] = [makeEdge('eab', 'a', 'b')];
  const positions: Record<string, Point2D> = {
    a: { x: 0, y: 0 },
    b: { x: 0, y: 160 },
  };
  const scene = buildDotRoamScene(nodes, edges, positions, undefined, 'vertical');
  const edge = scene.edges[0]!;
  const aCard = scene.cardsById.get('a')!;
  assert.equal(resolveRailTravelDirection(edge, 0.5, { x: 320, y: 0 }, 'a'), 'forward');
  assert.equal(resolveRailTravelDirection(edge, 0.5, { x: 320, y: 0 }, 'b'), 'backward');
  assert.ok(Number.isFinite(evalCubicBezier(edge, 0.5).x));

  assert.equal(computeRailTravelDurationMs(20, false), 340);
  assert.equal(computeRailTravelDurationMs(200, false), 428);
  assert.equal(computeRailTravelDurationMs(800, false), 640);
  assert.equal(computeRailTravelDurationMs(200, true), 0);

  // reducedMotion 开启时触碰端口同帧完成滑入与抵达事件，不播放高速位移
  const start = createInitialDotRoamState(
    { x: aCard.centerX, y: aCard.y + aCard.height - DOT_CONFINEMENT_INSET },
    'a',
  );
  start.activeCardAnchor = { x: aCard.centerX, y: aCard.centerY };
  const step = stepDotRoamPhysics(start, { x: 0, y: 1 }, scene, 0.016, 200, 1, {
    reducedMotion: true,
  });
  assert.equal(step.events.length, 2);
  assert.equal(step.events[0]?.type, 'rail_enter');
  assert.equal(step.events[1]?.type, 'rail_arrive');
  assert.equal(step.state.phase, 'free');
  assert.equal(step.state.activeCardId, 'b');
});

test('镜头牵引与自由漫游边缘跟移严格避让左侧悬浮写作舱安全边距', () => {
  const positions: Record<string, Point2D> = {
    target: { x: 600, y: 400 },
  };
  const container = { width: 1280, height: 800 };
  const insets = { top: 64, right: 24, bottom: 48, left: 420 };

  const vp = computeRoamArrivalViewport(
    'target',
    positions,
    undefined,
    { x: 0, y: 0, zoom: 0.9 },
    container,
    insets,
  );
  assert.ok(vp !== null);
  const cardCenterScreenX = (600 + CARD_WIDTH / 2) * vp.zoom + vp.x;
  assert.ok(cardCenterScreenX > 780 && cardCenterScreenX < 900);

  const centerWorld: Point2D = {
    x: (838 - vp.x) / vp.zoom,
    y: (420 - vp.y) / vp.zoom,
  };
  assert.equal(computeFreeFlightEdgePanViewport(centerWorld, vp, container, insets), null);

  const farRightWorld: Point2D = {
    x: (1260 - vp.x) / vp.zoom,
    y: centerWorld.y,
  };
  const panned = computeFreeFlightEdgePanViewport(farRightWorld, vp, container, insets);
  assert.ok(panned !== null);
  assert.ok(panned.x < vp.x);
});

test('静止停留自动水波沉入与方向键水波浮出：完整沉浸显隐生命周期、涟漪扩散与随卡锚定', () => {
  const nodes: ThinkingNode[] = [makeNode('solo', null, 'issue')];
  const scene = buildDotRoamScene(nodes, [], { solo: { x: 120, y: 180 } }, undefined, 'vertical');
  const card = scene.cardsById.get('solo')!;

  let st = createInitialDotRoamState({ x: card.centerX, y: card.centerY }, 'solo');
  assert.equal(st.presence, 'awake');
  assert.equal(st.visibility, 1);

  // 1) 持续按住方向键顶在无端口内壁上时属于主动操控，绝不误判为静止沉入
  let now = 1000;
  for (let i = 0; i < 160; i += 1) {
    now += 20;
    st = stepDotRoamPhysics(st, { x: -1, y: 0 }, scene, 0.02, now, 1).state;
  }
  assert.equal(st.presence, 'awake');
  assert.equal(st.idleMs, 0);

  // 2) 松开方向键静置阅读超过 DOT_IDLE_SUBMERGE_DELAY_MS -> 触发 dot_submerge 并进入水波沉入
  let submergeTriggered = false;
  let sawMultiRingSubmerge = false;
  const maxWaitFrames = Math.ceil((DOT_IDLE_SUBMERGE_DELAY_MS + DOT_SUBMERGE_DURATION_MS + 200) / 20);
  for (let i = 0; i < maxWaitFrames; i += 1) {
    now += 20;
    const step = stepDotRoamPhysics(st, { x: 0, y: 0 }, scene, 0.02, now, 1);
    st = step.state;
    if (step.events.some((ev) => ev.type === 'dot_submerge')) {
      submergeTriggered = true;
      assert.equal(st.presence, 'submerging');
    }
    if (st.presence === 'submerging') {
      const rings = computeWaterRippleRings(st.waterRipple);
      if (rings.length >= 2) {
        sawMultiRingSubmerge = true;
      }
      const vis = computeOrbSurfaceVisual(st);
      assert.ok(vis.bodyScale <= 1 && vis.bodyScale >= 0.28 - 1e-4);
      assert.ok(vis.haloScale >= 1 && vis.haloScale <= 1.38 + 1e-4);
    }
    if (st.presence === 'submerged') break;
  }

  assert.equal(submergeTriggered, true);
  assert.equal(sawMultiRingSubmerge, true);
  assert.equal(st.presence, 'submerged');
  assert.equal(st.visibility, 0);
  assert.equal(st.waterRipple, null);
  assert.deepEqual(computeOrbSurfaceVisual(st), {
    orbOpacity: 0,
    bodyScale: 0.28,
    haloScale: 1.38,
    haloOpacity: 0,
    ambientOpacity: 0,
  });

  // 3) 沉入隐去期间若卡片因布局平移，沉睡光点静默跟随卡片保持相同卡内相对位置
  const offsetBeforeX = st.pos.x - card.centerX;
  const movedScene = buildDotRoamScene(nodes, [], { solo: { x: 320, y: 420 } }, undefined, 'vertical');
  const movedCard = movedScene.cardsById.get('solo')!;
  now += 20;
  st = stepDotRoamPhysics(st, { x: 0, y: 0 }, movedScene, 0.02, now, 1).state;
  assert.equal(st.presence, 'submerged');
  assert.ok(Math.abs(st.pos.x - (movedCard.centerX + offsetBeforeX)) < 0.5);

  // 4) 下次用户轻敲一下方向键（仅按 1 帧即松手），光点仍完整经历如水波般破水浮出并微移
  const breachOrigin = { ...st.pos };
  now += 20;
  const wakeStep = stepDotRoamPhysics(st, { x: 1, y: 0 }, movedScene, 0.02, now, 1);
  st = wakeStep.state;
  assert.equal(
    wakeStep.events.some((ev) => ev.type === 'dot_emerge'),
    true,
  );
  assert.equal(st.presence, 'emerging');
  assert.equal(st.waterRipple?.mode, 'emerge');
  assert.ok(Math.abs(st.waterRipple!.origin.x - breachOrigin.x) < 0.5);

  let maxBuoyantScale = 0;
  let sawMultiRingEmerge = false;
  const emergeFrames = Math.ceil((DOT_EMERGE_DURATION_MS + 120) / 20);
  for (let i = 0; i < emergeFrames; i += 1) {
    now += 20;
    // 模拟用户仅轻点一下方向键后即松手，浮出水波动画依旧平滑走完至完全显形
    st = stepDotRoamPhysics(st, { x: 0, y: 0 }, movedScene, 0.02, now, 1).state;
    const vis = computeOrbSurfaceVisual(st);
    if (vis.bodyScale > maxBuoyantScale) {
      maxBuoyantScale = vis.bodyScale;
    }
    const rings = computeWaterRippleRings(st.waterRipple);
    if (rings.length >= 2) {
      sawMultiRingEmerge = true;
    }
    if (st.presence === 'awake' && !st.waterRipple) break;
  }

  assert.equal(sawMultiRingEmerge, true);
  // 破水瞬间具有轻微表面张力浮力回弹（> 1.03）并最终精确收敛至 1.0
  assert.ok(maxBuoyantScale > 1.03, `expected buoyant crest > 1.03, got ${maxBuoyantScale}`);
  assert.equal(st.presence, 'awake');
  assert.equal(st.visibility, 1);
  assert.ok(st.pos.x > breachOrigin.x);
});

test('沉入中途按键平滑反转浮出且端口唤醒保护防止单帧盲飞出卡，reducedMotion 零膨胀涟漪', () => {
  const nodes: ThinkingNode[] = [makeNode('root', null, 'issue'), makeNode('child', 'root', 'option')];
  const edges: ThinkingEdge[] = [makeEdge('e_rc', 'root', 'child')];
  const scene = buildDotRoamScene(
    nodes,
    edges,
    { root: { x: 0, y: 0 }, child: { x: 0, y: 156 } },
    undefined,
    'vertical',
  );
  const rootCard = scene.cardsById.get('root')!;

  // 1) 光点停在紧贴底边端口处沉入隐去
  let st = createInitialDotRoamState(
    { x: rootCard.centerX, y: rootCard.y + rootCard.height - DOT_CONFINEMENT_INSET },
    'root',
    { x: rootCard.centerX, y: rootCard.centerY },
  );
  let now = 500;
  st = stepDotRoamPhysics(st, { x: 0, y: 0 }, scene, 0.02, now, 1, {
    idleSubmergeDelayMs: 10,
  }).state;
  assert.equal(st.presence, 'submerging');

  // 推进到沉入一半时按方向键 -> 显隐度连续无跳变地反转为 emerging
  for (let i = 0; i < 14; i += 1) {
    now += 20;
    st = stepDotRoamPhysics(st, { x: 0, y: 0 }, scene, 0.02, now, 1).state;
  }
  assert.equal(st.presence, 'submerging');
  const visBeforeInterrupt = st.visibility;
  now += 16;
  const reverseStep = stepDotRoamPhysics(st, { x: 0, y: -1 }, scene, 0.016, now, 1);
  assert.equal(reverseStep.state.presence, 'emerging');
  assert.ok(Math.abs(reverseStep.state.visibility - visBeforeInterrupt) < 1e-4);

  // 2) 完全沉入在端口旁时：首帧轻按向下先在当前卡浮现（不立即盲飞），持续按住越过保护窗后顺畅入轨穿梭
  let nearPortSubmerged = createInitialDotRoamState(
    { x: rootCard.centerX, y: rootCard.y + rootCard.height - DOT_CONFINEMENT_INSET },
    'root',
    { x: rootCard.centerX, y: rootCard.centerY },
  );
  now = 2000;
  nearPortSubmerged = stepDotRoamPhysics(nearPortSubmerged, { x: 0, y: 0 }, scene, 0.02, now, 1, {
    idleSubmergeDelayMs: 10,
  }).state;
  for (let i = 0; i < 40; i += 1) {
    now += 20;
    nearPortSubmerged = stepDotRoamPhysics(
      nearPortSubmerged,
      { x: 0, y: 0 },
      scene,
      0.02,
      now,
      1,
    ).state;
  }
  assert.equal(nearPortSubmerged.presence, 'submerged');

  now += 16;
  const firstWake = stepDotRoamPhysics(nearPortSubmerged, { x: 0, y: 1 }, scene, 0.016, now, 1);
  assert.equal(firstWake.state.phase, 'free');
  assert.equal(firstWake.state.presence, 'emerging');
  assert.equal(firstWake.state.activeCardId, 'root');

  let stateHold = firstWake.state;
  let enteredRail = false;
  const holdFrames = Math.ceil((DOT_EMERGE_PORT_GRACE_MS + 120) / 16);
  for (let i = 0; i < holdFrames; i += 1) {
    now += 16;
    const res = stepDotRoamPhysics(stateHold, { x: 0, y: 1 }, scene, 0.016, now, 1);
    stateHold = res.state;
    if (res.events.some((ev) => ev.type === 'rail_enter')) {
      enteredRail = true;
      break;
    }
  }
  assert.equal(enteredRail, true);
  assert.equal(stateHold.presence, 'awake');
  assert.equal(stateHold.visibility, 1);

  // 3) reducedMotion 下静置超时直接无水波隐去，按键直接显形
  let rmState = createInitialDotRoamState({ x: rootCard.centerX, y: rootCard.centerY }, 'root');
  rmState = stepDotRoamPhysics(rmState, { x: 0, y: 0 }, scene, 0.02, 5000, 1, {
    reducedMotion: true,
    idleSubmergeDelayMs: 10,
  }).state;
  assert.equal(rmState.presence, 'submerged');
  assert.equal(rmState.visibility, 0);
  assert.equal(computeWaterRippleRings(rmState.waterRipple, true).length, 0);

  rmState = stepDotRoamPhysics(rmState, { x: 1, y: 0 }, scene, 0.02, 5020, 1, {
    reducedMotion: true,
  }).state;
  assert.equal(rmState.presence, 'awake');
  assert.equal(rmState.visibility, 1);
});

test('BUG-20a4e0-R4-7: 纵向 8 子节点树下按住 ArrowDown 穿入底部端口、纯 ArrowRight 不误跳子卡、子节点偏移后按住 ArrowUp 返回父卡', () => {
  const childIds = ['n2', 'n3', 'n7', 'n8', 'n9', 'n10', 'n11', 'n12'];
  const nodes: ThinkingNode[] = [
    makeNode('n1', null, 'issue'),
    ...childIds.map((id) => makeNode(id, 'n1', 'fact')),
  ];
  const edges: ThinkingEdge[] = childIds.map((id) => makeEdge(`e_n1_${id}`, 'n1', id));
  const positions: Record<string, Point2D> = {
    n1: { x: 0, y: 0 },
    ...Object.fromEntries(
      childIds.map((id, idx) => [id, { x: (idx - 3.5) * 280, y: 200 }]),
    ),
  };
  const sizes: Record<string, { width: number; height: number }> = {
    n1: { width: CARD_WIDTH, height: 112 },
    ...Object.fromEntries(
      childIds.map((id) => [id, { width: CARD_WIDTH, height: id === 'n9' ? 68 : 104 }]),
    ),
  };
  const scene = buildDotRoamScene(nodes, edges, positions, sizes, 'vertical');
  const rootCard = scene.cardsById.get('n1')!;
  const n9Card = scene.cardsById.get('n9')!;

  // 1) 8 子节点时中心正下方位于第 4/5 端口死区之间；按住 Shift+ArrowDown 900ms 仍应顺滑漏斗入轨抵达子节点
  let stDown = createInitialDotRoamState({ x: rootCard.centerX, y: rootCard.centerY }, 'n1');
  let now = 1000;
  let arrivedChild: string | null = null;
  for (let i = 0; i < 56; i += 1) {
    now += 16;
    const res = stepDotRoamPhysics(stDown, { x: 0, y: 1 }, scene, 0.016, now, 1, {
      boost: true,
    });
    stDown = res.state;
    const arrive = res.events.find((ev) => ev.type === 'rail_arrive');
    if (arrive && arrive.type === 'rail_arrive') {
      arrivedChild = arrive.targetNodeId;
      break;
    }
  }
  assert.ok(arrivedChild !== null && childIds.includes(arrivedChild), `expected child arrival, got ${arrivedChild}`);

  // 2) 在 n1 底壁纯按 Shift+ArrowRight（无右侧端口），不应被底边端口误吸跳入下方子节点
  let stSide = createInitialDotRoamState(
    { x: rootCard.centerX, y: rootCard.y + rootCard.height - DOT_CONFINEMENT_INSET },
    'n1',
    { x: rootCard.centerX, y: rootCard.centerY },
  );
  now = 3000;
  for (let i = 0; i < 56; i += 1) {
    now += 16;
    const res = stepDotRoamPhysics(stSide, { x: 1, y: 0 }, scene, 0.016, now, 1, {
      boost: true,
    });
    stSide = res.state;
    assert.equal(res.state.phase, 'free', 'pure ArrowRight along bottom wall must not trigger vertical bottom port');
    assert.equal(res.state.activeCardId, 'n1');
  }

  // 3) 在 compact 子节点 n9 内水平偏右（如从右键滑至右壁）后，按住 Shift+ArrowUp 900ms 应回到父节点 n1
  let stUp = createInitialDotRoamState(
    { x: n9Card.x + n9Card.width - DOT_CONFINEMENT_INSET, y: n9Card.centerY },
    'n9',
    { x: n9Card.centerX, y: n9Card.centerY },
  );
  now = 5000;
  let returnedToRoot = false;
  for (let i = 0; i < 56; i += 1) {
    now += 16;
    const res = stepDotRoamPhysics(stUp, { x: 0, y: -1 }, scene, 0.016, now, 1, {
      boost: true,
    });
    stUp = res.state;
    if (res.events.some((ev) => ev.type === 'rail_arrive' && ev.targetNodeId === 'n1')) {
      returnedToRoot = true;
      break;
    }
  }
  assert.equal(returnedToRoot, true, 'expected Shift+ArrowUp from offset position in n9 to return to n1 within 900ms');
  assert.equal(stUp.activeCardId, 'n1');

  // 4) 刚抵达紧凑子节点 n9（height=68px）后持续按住 Shift+ArrowUp 也不应卡死在防回吸门控内
  let stCompact = createInitialDotRoamState({ x: n9Card.centerX, y: n9Card.centerY }, 'n9');
  stCompact.disarmedEdgeId = 'e_n1_n9';
  stCompact.cooldownUntilMs = 7240;
  stCompact.settleUntilMs = 7130;
  now = 7000;
  let escapedCompact = false;
  for (let i = 0; i < 60; i += 1) {
    now += 16;
    const res = stepDotRoamPhysics(stCompact, { x: 0, y: -1 }, scene, 0.016, now, 1, {
      boost: true,
    });
    stCompact = res.state;
    if (res.events.some((ev) => ev.type === 'rail_arrive' && ev.targetNodeId === 'n1')) {
      escapedCompact = true;
      break;
    }
  }
  assert.equal(escapedCompact, true, 'expected compact child n9 to re-arm top port and return to n1 after cooldown');
});

test('瑞士档案新卡契约：ViewportPortal 层叠高于选中卡片抬升（z-index > 1000）且水波圆角与 --tg-card-radius 一致', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const radiusMatch = css.match(/--tg-card-radius\s*:\s*(\d+)px\s*;/);
  assert.ok(radiusMatch, 'expected --tg-card-radius declaration in thinking-graph.css');
  const cssCardRadius = Number(radiusMatch[1]);
  assert.equal(
    CARD_CORNER_RADIUS,
    cssCardRadius,
    `CARD_CORNER_RADIUS (${CARD_CORNER_RADIUS}) must match --tg-card-radius (${cssCardRadius}px)`,
  );

  const portalRuleMatch = css.match(/\.tg-pane\s+\.react-flow__viewport-portal\s*\{([^}]*)\}/);
  assert.ok(portalRuleMatch, 'expected .tg-pane .react-flow__viewport-portal CSS rule');
  const zMatch = portalRuleMatch[1]!.match(/\bz-index\s*:\s*(\d+)\s*;/);
  assert.ok(zMatch, 'expected numeric z-index on .tg-pane .react-flow__viewport-portal');
  const portalZ = Number(zMatch[1]);
  assert.ok(
    portalZ > 1000,
    `expected .tg-pane .react-flow__viewport-portal z-index (${portalZ}) > 1000 so selected .react-flow__node (SELECTED_NODE_Z = 1000) never covers DotRoamOverlay`,
  );
});
