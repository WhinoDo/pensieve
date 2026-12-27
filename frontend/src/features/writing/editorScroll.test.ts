import assert from 'node:assert/strict';
import test from 'node:test';
import { computeScrollEdgeState, computeScrollTopToRevealRect } from './editorScroll.ts';

test('BUG-299cb0-R4-6: computeScrollTopToRevealRect scrolls out-of-view marks into viewport without jittering visible ones', () => {
  // 目标在容器视口下方（如 .tg-cell-stack scrollTop=10, 容器 100..577, 目标 603..630）→ 平滑滚动居中入镜
  const below = computeScrollTopToRevealRect({
    containerTop: 100,
    containerHeight: 477,
    scrollTop: 10,
    scrollHeight: 900,
    targetTop: 603.2,
    targetHeight: 26,
    padding: 28,
  });
  assert.ok(below !== null);
  assert.ok(below > 10);
  // 验证滚动后目标落在容器可视带内
  const newTargetTopBelow = 603.2 - (below - 10);
  assert.ok(newTargetTopBelow >= 128 && newTargetTopBelow + 26 <= 549);

  // 目标在容器视口上方 → 向上滚动入镜
  const above = computeScrollTopToRevealRect({
    containerTop: 100,
    containerHeight: 400,
    scrollTop: 420,
    scrollHeight: 1000,
    targetTop: 20,
    targetHeight: 24,
    padding: 28,
  });
  assert.ok(above !== null);
  assert.ok(above < 420);
  const newTargetTopAbove = 20 - (above - 420);
  assert.ok(newTargetTopAbove >= 128 && newTargetTopAbove + 24 <= 472);

  // 目标已完整位于可视区内 → 返回 null，不触发抖动滚动
  const visible = computeScrollTopToRevealRect({
    containerTop: 100,
    containerHeight: 477,
    scrollTop: 200,
    scrollHeight: 1000,
    targetTop: 260,
    targetHeight: 28,
    padding: 28,
  });
  assert.equal(visible, null);

  // 目标高度大于可视区时 → 顶部对齐留白，并严格钳位在 [0, maxScrollTop]
  const tall = computeScrollTopToRevealRect({
    containerTop: 100,
    containerHeight: 300,
    scrollTop: 0,
    scrollHeight: 800,
    targetTop: 450,
    targetHeight: 380,
    padding: 28,
  });
  assert.equal(tall, 322);

  // 超过底部最大滚动距离时自动钳位
  const clampedBottom = computeScrollTopToRevealRect({
    containerTop: 100,
    containerHeight: 400,
    scrollTop: 100,
    scrollHeight: 600,
    targetTop: 800,
    targetHeight: 30,
    padding: 28,
  });
  assert.equal(clampedBottom, 200);
});

test('BUG-20a4e0-R1-11: computeScrollEdgeState accurately tracks top and bottom overflow edges', () => {
  // 内容未溢出
  assert.deepEqual(computeScrollEdgeState(0, 320, 300), {
    hasTopOverflow: false,
    hasBottomOverflow: false,
  });
  // 溢出但处于阈值内（<= 4px）不闪烁
  assert.deepEqual(computeScrollEdgeState(0, 320, 324), {
    hasTopOverflow: false,
    hasBottomOverflow: false,
  });
  // 位于顶部且底部有溢出
  assert.deepEqual(computeScrollEdgeState(0, 320, 540), {
    hasTopOverflow: false,
    hasBottomOverflow: true,
  });
  // 位于中部，上下均溢出
  assert.deepEqual(computeScrollEdgeState(100, 320, 540), {
    hasTopOverflow: true,
    hasBottomOverflow: true,
  });
  // 已滚至底部（距底 <= 4px）
  assert.deepEqual(computeScrollEdgeState(218, 320, 540), {
    hasTopOverflow: true,
    hasBottomOverflow: false,
  });
});
