import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  CANVAS_MAX_ZOOM,
  CANVAS_MIN_ZOOM,
  clampZoom,
  computeNextZoomLevel,
  createZoomControlBus,
  formatZoomPercent,
} from './zoomControl.ts';

test('clampZoom 约束上下界并处理非法浮点值', () => {
  assert.equal(clampZoom(0.01), CANVAS_MIN_ZOOM);
  assert.equal(clampZoom(4.5), CANVAS_MAX_ZOOM);
  assert.equal(clampZoom(Number.NaN), 1.0);
  assert.equal(clampZoom(Number.POSITIVE_INFINITY), 1.0);
  assert.equal(clampZoom(0.875), 0.875);
});

test('formatZoomPercent 输出稳定整数百分比', () => {
  assert.equal(formatZoomPercent(0.12), 12);
  assert.equal(formatZoomPercent(0.6666), 67);
  assert.equal(formatZoomPercent(1.0), 100);
  assert.equal(formatZoomPercent(2.0), 200);
});

test('computeNextZoomLevel 从任意中间缩放平稳吸附到标准档位', () => {
  assert.equal(computeNextZoomLevel(0.63, 'in'), 0.67);
  assert.equal(computeNextZoomLevel(0.67, 'in'), 0.75);
  assert.equal(computeNextZoomLevel(0.998, 'in'), 1.1);
  assert.equal(computeNextZoomLevel(1.999, 'in'), 2.0);
  assert.equal(computeNextZoomLevel(2.0, 'in'), 2.0);

  assert.equal(computeNextZoomLevel(1.0, 'out'), 0.9);
  assert.equal(computeNextZoomLevel(1.003, 'out'), 0.9);
  assert.equal(computeNextZoomLevel(0.63, 'out'), 0.5);
  assert.equal(computeNextZoomLevel(0.121, 'out'), 0.12);
  assert.equal(computeNextZoomLevel(0.12, 'out'), 0.12);
});

test('createZoomControlBus 仅在整型百分比变化时通知订阅者并正确派发动作', () => {
  const bus = createZoomControlBus(1.0);
  let notifyCount = 0;
  const unsub = bus.subscribe(() => {
    notifyCount += 1;
  });

  // 同一整数百分比内的亚像素波动不触发 UI 重渲染
  bus.setZoom(1.002);
  bus.setZoom(0.997);
  assert.equal(notifyCount, 0);
  assert.equal(bus.getPercentSnapshot(), 100);

  // 跨越整数百分比边界后触发一次通知
  bus.setZoom(1.25);
  assert.equal(notifyCount, 1);
  assert.equal(bus.getPercentSnapshot(), 125);

  const calls: Array<{ kind: string; value?: number; immediate?: boolean }> = [];
  bus.bindActions({
    zoomTo: (zoomLevel, options) => {
      calls.push({ kind: 'zoomTo', value: zoomLevel, immediate: options?.immediate });
    },
    fitView: () => {
      calls.push({ kind: 'fitView' });
    },
  });

  const next = bus.stepZoom('in');
  assert.equal(next, 1.5);
  bus.zoomTo(0.75, { immediate: true });
  bus.fitView();

  assert.deepEqual(calls, [
    { kind: 'zoomTo', value: 1.5, immediate: undefined },
    { kind: 'zoomTo', value: 0.75, immediate: true },
    { kind: 'fitView' },
  ]);

  unsub();
  bus.setZoom(0.5);
  assert.equal(notifyCount, 1);
});

test('createZoomControlBus 在连续快速点击 +/- 时按预期连续推进档位', () => {
  const bus = createZoomControlBus(1.0);
  const targets: number[] = [];
  bus.bindActions({
    zoomTo: (zoomLevel) => targets.push(zoomLevel),
    fitView: () => {},
  });

  // 模拟首帧过渡动画中（currentZoom 刚走到 1.03）再次点击放大
  assert.equal(bus.stepZoom('in'), 1.1);
  bus.setZoom(1.03);
  assert.equal(bus.stepZoom('in'), 1.25);
  assert.deepEqual(targets, [1.1, 1.25]);
});

function extractCssZIndex(css: string, selectorRegex: RegExp): number[] {
  const matches: number[] = [];
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  let m: RegExpExecArray | null;
  while ((m = blockRegex.exec(css)) !== null) {
    const selector = m[1]!.trim();
    const body = m[2]!;
    if (!selectorRegex.test(selector)) continue;
    const zMatch = /\bz-index\s*:\s*(\d+)\s*;/.exec(body);
    if (zMatch) {
      matches.push(Number(zMatch[1]));
    }
  }
  return matches;
}

test('BUG-02d01b-R4-1: .tg-zoom-popover 展开时突破 z-index:12 层叠上下文压在判断草稿悬浮条之上', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const zoomBarTsx = fs.readFileSync(new URL('./ZoomControlBar.tsx', import.meta.url), 'utf8');

  const foregroundZ = Math.max(...extractCssZIndex(css, /^\.thinking-stage-foreground$/), 0);
  const judgmentDockZ = Math.max(...extractCssZIndex(css, /^\.floating-judgment-dock$/), 0);
  const minRequiredZ = Math.max(foregroundZ, judgmentDockZ);
  assert.ok(minRequiredZ >= 20, `expected judgment dock stacking >= 20, got ${minRequiredZ}`);

  // 全幅模式底栏容器在缩放弹出层展开时必须突破 z-index: 12，高于 .thinking-stage-foreground / .floating-judgment-dock
  const fullscreenOpenZ = extractCssZIndex(
    css,
    /\.tg-pane--fullscreen\s+\.tg-bottom-right-dock(?::has\(\.tg-zoom-popover\)|\.is-zoom-open)/,
  );
  assert.ok(
    fullscreenOpenZ.some((z) => z > minRequiredZ),
    `expected fullscreen bottom-right dock open z-index > ${minRequiredZ}, got [${fullscreenOpenZ.join(', ')}]`,
  );

  // 嵌入模式控制条在缩放弹出层展开时同样不能锁死在 z-index: 12
  const embeddedOpenZ = extractCssZIndex(
    css,
    /\.tg-zoom-control--embedded(?::has\(\.tg-zoom-popover\)|\.is-open)/,
  );
  assert.ok(
    embeddedOpenZ.some((z) => z > minRequiredZ),
    `expected embedded zoom control open z-index > ${minRequiredZ}, got [${embeddedOpenZ.join(', ')}]`,
  );

  assert.match(zoomBarTsx, /\bis-open\b/);
});
