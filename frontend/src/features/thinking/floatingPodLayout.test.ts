import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

function extractDeclarationsForSelector(css: string, selectorRegex: RegExp): string[] {
  const uncommented = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const bodies: string[] = [];
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  let match: RegExpExecArray | null;
  while ((match = blockRegex.exec(uncommented)) !== null) {
    const selector = match[1]!.trim();
    if (selectorRegex.test(selector)) {
      bodies.push(match[2]!);
    }
  }
  return bodies;
}

test('BUG-299cb0-R2-2: 居左悬浮写作舱受视口高度约束且节点聚焦时隐藏底层编辑器', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  // 1) .thinking-stage .write-editor[hidden] 必须显式恢复 display: none，防止覆盖浏览器默认 [hidden]
  const hiddenEditorBlocks = extractDeclarationsForSelector(
    css,
    /\.thinking-stage\s+\.write-editor\[hidden\]/,
  );
  assert.ok(
    hiddenEditorBlocks.some((body) => /\bdisplay\s*:\s*none\b/.test(body)),
    'expected .thinking-stage .write-editor[hidden] to declare display: none',
  );

  // 2) 展开态悬浮写作舱必须具备视口高度上限（如 max-height: calc(100% - 80px)）与 flex 纵向约束
  const expandedPodBlocks = extractDeclarationsForSelector(
    css,
    /^\.floating-editor-pod--expanded(?:\.floating-editor-pod--dock-left)?$/,
  );
  assert.ok(
    expandedPodBlocks.some((body) => /\bmax-height\s*:\s*calc\(\s*100%\s*-\s*80px\s*\)/.test(body)),
    'expected .floating-editor-pod--expanded to constrain max-height: calc(100% - 80px)',
  );

  // 3) 玻璃外框与内层容器必须允许纵向收缩，避免子面板撑破视口底部
  const surfaceShrinkBlocks = extractDeclarationsForSelector(
    css,
    /\.floating-editor-pod--expanded\s+\.floating-pod-surface(?::not\(\.is-collapsed\))?/,
  );
  assert.ok(
    surfaceShrinkBlocks.some(
      (body) => /\bmax-height\s*:\s*100%/.test(body) && /\bmin-height\s*:\s*0\b/.test(body),
    ),
    'expected expanded .floating-pod-surface to declare max-height: 100% and min-height: 0',
  );

  // 4) 焦点面板必须在剩余高度内弹性收缩并可纵向滚动
  const focusPanelBlocks = extractDeclarationsForSelector(css, /^\.tg-focus-panel$/);
  assert.ok(
    focusPanelBlocks.some(
      (body) => /\boverflow-y\s*:\s*auto\b/.test(body) && /\bmin-height\s*:\s*0\b/.test(body),
    ),
    'expected .tg-focus-panel to declare min-height: 0 and overflow-y: auto',
  );

  // 5) 窄屏外层容器自身可滚动，必须解除 max-height 上限避免双重裁切
  const mobilePodBlocks = extractDeclarationsForSelector(
    css,
    /\.thinking-stage:not\(\.thinking-stage--pod-minimized\)\s+\.floating-editor-pod\s*,/,
  );
  assert.ok(
    mobilePodBlocks.some((body) => /\bmax-height\s*:\s*none\s*;/.test(body)),
    'expected mobile breakpoint to reset .floating-editor-pod max-height: none',
  );
});

test('BUG-20a4e0-R1-5: 候选卡底部操作栏单行紧凑排布避免 ✕ 孤立折行，且不影响 FocusBar 清空候选按钮', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const actionsBlocks = extractDeclarationsForSelector(css, /^\.tg-candidate-actions$/);
  assert.ok(
    actionsBlocks.some((body) => /\bflex-wrap\s*:\s*nowrap\b/.test(body)),
    'expected .tg-candidate-actions to declare flex-wrap: nowrap so dismiss button stays on row 1',
  );

  const dismissCardBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-candidate-actions\s+\.tg-cand-btn--dismiss$/,
  );
  assert.ok(
    dismissCardBlocks.some((body) => /\bflex\s*:\s*0\s+0\s+\d+px\b/.test(body) && /\bpadding\s*:\s*0\b/.test(body)),
    'expected .tg-candidate-actions .tg-cand-btn--dismiss to use compact fixed-width icon button styling',
  );

  const bareDismissBlocks = extractDeclarationsForSelector(css, /^\.tg-cand-btn--dismiss$/);
  assert.ok(
    bareDismissBlocks.every((body) => !/\bwidth\s*:\s*22px\b/.test(body)),
    'expected bare .tg-cand-btn--dismiss (used by NodeFocusBar 清空候选 text button) to keep auto width',
  );
});
