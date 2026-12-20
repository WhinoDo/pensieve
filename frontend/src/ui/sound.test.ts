import assert from 'node:assert/strict';
import test from 'node:test';
import {
  checkSoundCooldown,
  computeCheckpointTickFreq,
  computeWheelHoverFreq,
  isSoundEnabled,
  playCheckpointTickSound,
  playUiSound,
  playWheelHoverSound,
  resetSoundEngineStateForTests,
  setSoundEnabled,
  WOOD_PENTATONIC_HZ,
} from './sound.ts';

test('时间轴刻度音高在短链与超长链下均保持单调非减且封顶于温润木琴上限', () => {
  const shortFreqs = [0, 1, 2, 3, 4, 5].map((idx) => computeCheckpointTickFreq(idx, 6));
  for (let i = 1; i < shortFreqs.length; i += 1) {
    assert.ok((shortFreqs[i] ?? 0) > (shortFreqs[i - 1] ?? 0));
  }
  assert.equal(shortFreqs[0], WOOD_PENTATONIC_HZ[0]);

  const maxAllowed = WOOD_PENTATONIC_HZ[WOOD_PENTATONIC_HZ.length - 1] ?? 880;
  const longChainEnd = computeCheckpointTickFreq(49, 50);
  assert.equal(longChainEnd, maxAllowed);
  assert.ok(computeCheckpointTickFreq(20, 50) <= maxAllowed);
});

test('轮盘扇区掠过音高区分高危删除预警与常规动作扇区', () => {
  const danger = computeWheelHoverFreq(4, true);
  const normal0 = computeWheelHoverFreq(0, false);
  const normal2 = computeWheelHoverFreq(2, false);
  assert.ok(danger < normal0);
  assert.ok(normal2 > normal0);
});

test('音效冷却门控阻止高频突发重叠并在冷却窗口后恢复放行', () => {
  resetSoundEngineStateForTests();
  assert.equal(checkSoundCooldown('card_spawn', 72, 1000), true);
  assert.equal(checkSoundCooldown('card_spawn', 72, 1035), false);
  assert.equal(checkSoundCooldown('card_spawn', 72, 1075), true);
});

test('无浏览器 AudioContext 环境下开关切换与播放调用安全静默不抛错', () => {
  resetSoundEngineStateForTests();
  assert.equal(isSoundEnabled(), true);
  setSoundEnabled(false);
  assert.equal(isSoundEnabled(), false);
  playUiSound('milestone');
  playCheckpointTickSound(2, 6);
  playWheelHoverSound(1, false);
  setSoundEnabled(true);
  assert.equal(isSoundEnabled(), true);
  playUiSound('card_spawn', { passive: true });
});
