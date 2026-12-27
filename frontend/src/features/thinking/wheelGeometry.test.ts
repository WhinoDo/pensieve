import assert from 'node:assert/strict';
import test from 'node:test';
import { ARROW_KEY_ANGLE_DEG, formatWheelMenuAriaLabel, pickSectorByArrow } from './wheelGeometry.ts';

// 与 ThinkingGraphPane 构建的 5 扇区轮盘同序：AI 发散(上)、挂载文献(右上)、添加节点(右下)、删除(左下)、检视(左上)
const WHEEL = [{ angleDeg: -90 }, { angleDeg: -18 }, { angleDeg: 54 }, { angleDeg: 126 }, { angleDeg: -162 }];
const angle = (key: string): number => {
  const value = ARROW_KEY_ANGLE_DEG[key];
  assert.equal(typeof value, 'number');
  return value as number;
};

test('pickSectorByArrow 按扇区真实角度匹配方向，← 先到左上「检视」而不是左下「删除」', () => {
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowUp'), -1), 0);
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowRight'), -1), 1);
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowLeft'), -1), 4);
  // ↓ 两侧等距时按扇区顺序取第一个（添加节点），不会直接落在删除上
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowDown'), -1), 2);
});

test('pickSectorByArrow 同向连按在该方向候选间轮换，保证每个扇区都可键盘到达', () => {
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowLeft'), 4), 3);
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowLeft'), 3), 4);
  assert.equal(pickSectorByArrow(WHEEL, angle('ArrowDown'), 2), 3);
  const reachable = new Set<number>();
  for (const key of Object.keys(ARROW_KEY_ANGLE_DEG)) {
    let current = -1;
    for (let i = 0; i < WHEEL.length; i += 1) {
      current = pickSectorByArrow(WHEEL, angle(key), current);
      if (current >= 0) reachable.add(current);
    }
  }
  assert.deepEqual([...reachable].sort(), [0, 1, 2, 3, 4]);
});

test('pickSectorByArrow 在方向半平面内没有扇区时返回 -1', () => {
  assert.equal(pickSectorByArrow([{ angleDeg: -90 }], angle('ArrowDown'), -1), -1);
  assert.equal(pickSectorByArrow([], angle('ArrowUp'), -1), -1);
});

test('BUG-20a4e0-R1-10: formatWheelMenuAriaLabel strips decorative emojis and preserves clean menu labels', () => {
  assert.equal(formatWheelMenuAriaLabel('AI 发散'), 'AI 发散');
  assert.equal(formatWheelMenuAriaLabel('📎 挂载文献'), '挂载文献');
  assert.equal(formatWheelMenuAriaLabel('🗑 删除…'), '删除…');
  assert.equal(formatWheelMenuAriaLabel('🔀 展开方案', '生成对比'), '展开方案 生成对比');
  assert.equal(formatWheelMenuAriaLabel('仅删此卡', '保留子节点并上移'), '仅删此卡 保留子节点并上移');
  assert.equal(formatWheelMenuAriaLabel('✦ AI 发散'), 'AI 发散');
});
