import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import katex from 'katex';
import {
  normalizeLatexInput,
  shouldIsolateFormulaWheel,
} from './types.ts';

test('BUG-4048cb-R3-1: normalizeLatexInput cleans mixed $...$ prose and missing backslashes for KaTeX', () => {
  const raw =
    '$L <= sqrt(2 M_{kv}/(d_h cdot n_{layers}))$ 且 $alpha = 1/\\sqrt{d_k}$ 时，$M_{total} = (2 b s h l)/(1024^3) + \\sqrt{d_k cdot epsilon} leq 48 text{ GB}$';

  const cleaned = normalizeLatexInput(raw);
  assert.equal(cleaned.includes('$'), false);
  assert.equal(/[\u4e00-\u9fff]/.test(cleaned), false);
  assert.match(cleaned, /\\le\b/);
  assert.match(cleaned, /\\leq\b/);
  assert.match(cleaned, /\\sqrt\{2 M_\{kv\}\/\(d_h \\cdot n_\{layers\}\)\}/);
  assert.match(cleaned, /\\alpha = 1\/\\sqrt\{d_k\}/);
  assert.match(cleaned, /\\sqrt\{d_k \\cdot \\epsilon\}/);
  assert.match(cleaned, /\\text\{ GB\}/);
  assert.match(cleaned, /\\quad/);

  const html = katex.renderToString(cleaned, {
    displayMode: true,
    throwOnError: false,
    strict: 'ignore',
    trust: false,
    output: 'htmlAndMathml',
    maxSize: 12,
    maxExpand: 200,
  });
  assert.equal(html.includes('katex-error'), false, `Unexpected KaTeX error in: ${cleaned}`);
});

test('normalizeLatexInput restores JSON control-escaped commands and strips surrounding prose for single $...$', () => {
  const singleWrapped = '当平均响应时间满足 $W = \\frac{1}{\\mu - \\lambda}$ 时。';
  assert.equal(normalizeLatexInput(singleWrapped), 'W = \\frac{1}{\\mu - \\lambda}');

  const ctrlCorrupted = 'W = \frac{1}{\\mu - \\lambda}, M \beta = \rho \times 48 \text{ GB}, a \neq b';
  const recovered = normalizeLatexInput(ctrlCorrupted);
  assert.match(recovered, /\\frac\{1\}/);
  assert.match(recovered, /\\beta/);
  assert.match(recovered, /\\rho/);
  assert.match(recovered, /\\times/);
  assert.match(recovered, /\\text\{ GB\}/);
  assert.match(recovered, /\\neq/);
  assert.equal(/[\u0008\u000c\t\r]/.test(recovered), false);

  // \text{} 内部文本不被误改写
  assert.equal(
    normalizeLatexInput('y = \\text{softmax(x) and sqrt(z) and alpha}'),
    'y = \\text{softmax(x) and sqrt(z) and alpha}',
  );

  // 嵌套 sqrt 与安全截断
  assert.equal(normalizeLatexInput('sqrt(a + sqrt(b + (c)))'), '\\sqrt{a + \\sqrt{b + (c)}}');
  assert.equal(normalizeLatexInput('a + softmax(x)', ).includes('\\operatorname{softmax}('), true);
  assert.equal(normalizeLatexInput('$$\n\\begin{aligned}\na &= 1 \\\\\nb &= 2\n\\end{aligned}\n$$'), '\\begin{aligned}\na &= 1 \\\\\nb &= 2\n\\end{aligned}');
});

test('BUG-4048cb-R3-3: shouldIsolateFormulaWheel isolates overflowing formula scrolling without hijacking canvas zoom', () => {
  // 无溢出：完全交回画布
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 217, clientWidth: 217, scrollHeight: 48, clientHeight: 48 },
      { deltaX: 150, deltaY: 0, shiftKey: false, ctrlKey: false, metaKey: false },
    ),
    false,
  );

  // 横向溢出 + 横向滚轮：隔离事件，优先滚动公式
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 466, clientWidth: 217, scrollHeight: 54, clientHeight: 54 },
      { deltaX: 150, deltaY: 0, shiftKey: false, ctrlKey: false, metaKey: false },
    ),
    true,
  );

  // 横向溢出 + Shift+滚轮：视为横向滚动意图并隔离
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 599, clientWidth: 217, scrollHeight: 54, clientHeight: 54 },
      { deltaX: 0, deltaY: 120, shiftKey: true, ctrlKey: false, metaKey: false },
    ),
    true,
  );

  // 仅横向溢出 + 纯纵向滚轮：不拦截，保留画布纵向平移体感
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 466, clientWidth: 217, scrollHeight: 54, clientHeight: 54 },
      { deltaX: 0, deltaY: 120, shiftKey: false, ctrlKey: false, metaKey: false },
    ),
    false,
  );

  // 纵向溢出 + 纵向滚轮：隔离事件，优先纵向滚动公式
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 217, clientWidth: 217, scrollHeight: 160, clientHeight: 76 },
      { deltaX: 0, deltaY: 80, shiftKey: false, ctrlKey: false, metaKey: false },
    ),
    true,
  );

  // Ctrl/Meta 捏合缩放画布：始终放行给画布缩放
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 599, clientWidth: 217, scrollHeight: 160, clientHeight: 76 },
      { deltaX: 150, deltaY: 20, shiftKey: false, ctrlKey: true, metaKey: false },
    ),
    false,
  );
  assert.equal(
    shouldIsolateFormulaWheel(
      { scrollWidth: 599, clientWidth: 217, scrollHeight: 160, clientHeight: 76 },
      { deltaX: 0, deltaY: -20, shiftKey: false, ctrlKey: false, metaKey: true },
    ),
    false,
  );
});

function readCssDeclarations(css: string, selectorPattern: RegExp): string {
  const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const blocks: string[] = [];
  const regex = /([^{}]+)\{([^{}]*)\}/g;
  for (const match of withoutComments.matchAll(regex)) {
    const rawSelector = match[1];
    const body = match[2];
    if (rawSelector !== undefined && body !== undefined && selectorPattern.test(rawSelector.trim())) {
      blocks.push(body);
    }
  }
  return blocks.join('\n');
}

test('BUG-4048cb-R3-4: tg-formula-mathfield reserves scroll boundary and isolates MathLive toggle buttons', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const editorTsx = fs.readFileSync(new URL('./FormulaFieldEditor.tsx', import.meta.url), 'utf8');

  // 顶栏仍保留显式虚拟键盘按钮，确保隐藏 MathLive 重复图标后功能零丢失
  assert.match(editorTsx, /onClick=\{toggleVirtualKeyboard\}/);

  const shellDecls = readCssDeclarations(css, /^\.tg-formula-mathfield-shell$/);
  assert.doesNotMatch(shellDecls, /overflow-x\s*:\s*auto/);

  const containerDecls = readCssDeclarations(css, /^\.tg-formula-mathfield::part\(container\)$/);
  assert.match(containerDecls, /min-width\s*:\s*0\b/);
  const gapMatch = containerDecls.match(/gap\s*:\s*(\d+)px/);
  assert.ok(gapMatch && Number(gapMatch[1]) >= 6, `expected container gap >= 6px, got: ${containerDecls}`);

  const contentDecls = readCssDeclarations(css, /^\.tg-formula-mathfield::part\(content\)$/);
  assert.match(contentDecls, /min-width\s*:\s*0\b/);
  assert.match(contentDecls, /flex\s*:\s*1\b/);
  assert.match(contentDecls, /overflow-x\s*:\s*auto\b/);
  assert.match(contentDecls, /overscroll-behavior-x\s*:\s*contain\b/);
  const padMatch = contentDecls.match(/padding\s*:\s*[^;]*\s+(\d+)px\s+\d+px\s+\d+px/);
  assert.ok(padMatch && Number(padMatch[1]) >= 8, `expected content padding-right >= 8px, got: ${contentDecls}`);

  const editableContentDecls = readCssDeclarations(
    css,
    /^\.tg-formula-mathfield:not\(\[read-only\]\)::part\(content\)$/,
  );
  assert.match(editableContentDecls, /border-right\s*:/);

  const readOnlyContainerDecls = readCssDeclarations(
    css,
    /^\.tg-formula-mathfield\[read-only\]::part\(container\)$/,
  );
  assert.match(readOnlyContainerDecls, /gap\s*:\s*0\b/);

  const vkDecls = readCssDeclarations(css, /^\.tg-formula-mathfield::part\(virtual-keyboard-toggle\)$/);
  assert.match(vkDecls, /display\s*:\s*none\b/);

  const menuDecls = readCssDeclarations(css, /^\.tg-formula-mathfield::part\(menu-toggle\)$/);
  assert.match(menuDecls, /margin-right\s*:\s*0\b/);
  const menuWidthMatch = menuDecls.match(/width\s*:\s*(\d+)px/);
  assert.ok(menuWidthMatch && Number(menuWidthMatch[1]) <= 30, `expected compact menu-toggle width <= 30px, got: ${menuDecls}`);

  const loadingDecls = readCssDeclarations(css, /^\.tg-formula-mathfield-loading$/);
  assert.match(loadingDecls, /overflow-x\s*:\s*auto\b/);
});

test('BUG-299cb0-R3-1: normalizeLatexInput rejects pure CJK mismatch, empty dollars, and empty frac denominators', () => {
  assert.equal(normalizeLatexInput('、缺失分母的分式'), '');
  assert.equal(normalizeLatexInput('$、缺失分母的分式$'), '');
  assert.equal(normalizeLatexInput('$ $、缺失分母的分式 $\\frac{a}{}$'), '');
  assert.equal(normalizeLatexInput('$ $'), '');
  assert.equal(normalizeLatexInput('\\frac{a}{}'), '');
  assert.equal(normalizeLatexInput('\\frac{}{b}'), '');
  assert.equal(normalizeLatexInput('\\sqrt{}'), '');

  // 未闭合 $\sqrt{\frac{x + 1}{2}$ 后接合法超长连乘不等式时，不吞掉后者
  const mixed =
    '空公式 $ $、缺失分母的分式 $\\frac{a}{}$、以及未闭合的根号与宏 $\\sqrt{\\frac{x + 1}{2}$，另外检验超长连乘不等式 $\\prod_{i=1}^{n} \\left(1 + \\frac{x_i^2}{\\sqrt{\\alpha_i^2 + \\beta_i^2}}\\right) \\ge \\sum_{k=1}^{m} \\frac{\\ln(1 + k \\cdot \\gamma_k)}{\\sqrt{k^2 + \\epsilon_k}} + \\frac{a_1 + a_2 + a_3 + a_4}{b_1 + b_2 + b_3 + b_4} \\le \\infty$。';
  const expected =
    '\\prod_{i=1}^{n} \\left(1 + \\frac{x_i^2}{\\sqrt{\\alpha_i^2 + \\beta_i^2}}\\right) \\ge \\sum_{k=1}^{m} \\frac{\\ln(1 + k \\cdot \\gamma_k)}{\\sqrt{k^2 + \\epsilon_k}} + \\frac{a_1 + a_2 + a_3 + a_4}{b_1 + b_2 + b_3 + b_4} \\le \\infty';
  assert.equal(normalizeLatexInput(mixed), expected);
});

test('BUG-299cb0-R3-4: normalizeLatexInput wraps bare physical units and replaces bare English when', () => {
  const legacyN6 = String.raw`L \le \sqrt{2 M_{kv}/(d_h \cdot n_{layers})} , \alpha = 1/\sqrt{d_k} , M_{total} = (2 b s h l)/1024^3 + \sqrt{d_k \cdot \epsilon} \le 48 GB`;
  const cleanedN6 = normalizeLatexInput(legacyN6);
  assert.match(cleanedN6, /48\\text\{ GB\}/);
  assert.doesNotMatch(cleanedN6, /48\s+GB\b/);

  const legacyN7 = String.raw`L = \lambda W, when \lambda < \mu (1 - \rho_0), W_q = \rho/(\mu - \lambda) + \sqrt{\sigma_s^2/(2n)}`;
  const cleanedN7 = normalizeLatexInput(legacyN7);
  assert.doesNotMatch(cleanedN7, /\bwhen\b/);
  assert.match(cleanedN7, /;\s*\\quad/);

  for (const expr of [cleanedN6, cleanedN7]) {
    const html = katex.renderToString(expr, {
      displayMode: true,
      throwOnError: false,
      strict: 'ignore',
      trust: false,
      output: 'htmlAndMathml',
      maxSize: 12,
      maxExpand: 200,
    });
    assert.equal(html.includes('katex-error'), false, `Unexpected KaTeX error in: ${expr}`);
  }

  // \text{...} 内部与变量/下标不被误改写
  assert.equal(
    normalizeLatexInput(String.raw`y = \text{when a and b is 48 GB}`),
    String.raw`y = \text{when a and b is 48 GB}`,
  );
  assert.equal(normalizeLatexInput(String.raw`M_{when} = 2 b s h l`), String.raw`M_{when} = 2 b s h l`);
  assert.match(normalizeLatexInput(String.raw`T_{p99} \le 12.5 ms`), /12\.5\\text\{ ms\}/);
});

test('BUG-299cb0-R3-5: formula editor and compute panel compact buttons override global 44px min dimensions', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const selectors = [
    /^\.tg-formula-editor-btn$/,
    /^\.tg-formula-mode-switch button$/,
    /^\.tg-formula-calc-toggle$/,
    /^\.tg-formula-transform-btn$/,
    /^\.tg-formula-derive-btn$/,
  ];
  for (const sel of selectors) {
    const decls = readCssDeclarations(css, sel);
    assert.ok(decls.length > 0, `Missing CSS rule for ${sel}`);
    const minH = decls.match(/min-height\s*:\s*(\d+)(px)?/);
    const minW = decls.match(/min-width\s*:\s*(\d+)(px)?/);
    assert.ok(minH && Number(minH[1]) <= 28, `Expected compact min-height <= 28px for ${sel}, got:\n${decls}`);
    assert.ok(minW && Number(minW[1]) === 0, `Expected min-width: 0 for ${sel}, got:\n${decls}`);
  }
});

test('BUG-36f765-R3-1 & R3-2: normalizeLatexInput converts Unicode math, rejects truncated macros, and FormulaRenderer forbids red #cc0000 errors', () => {
  const unicodeFormula =
    'L \\le √(2 M_{kv}/(d_h \\cdot n_{layers})); α = 1/√d_k; M_{total} = (2 b s h l)/1024³ + √(d_k \\cdot ε) \\le 48\\text{ GB}';
  const normalized = normalizeLatexInput(unicodeFormula);
  assert.doesNotMatch(normalized, /[√αε³]/);
  assert.match(normalized, /\\sqrt\{2 M_\{kv\}\/\(d_h \\cdot n_\{layers\}\)\}/);
  assert.match(normalized, /\\alpha = 1\/\\sqrt\{d_k\}/);
  assert.match(normalized, /1024\^3/);
  assert.match(normalized, /\\epsilon/);

  const html = katex.renderToString(normalized, {
    displayMode: true,
    throwOnError: true,
    strict: 'ignore',
    trust: false,
    output: 'htmlAndMathml',
    maxSize: 12,
    maxExpand: 200,
  });
  assert.equal(html.includes('#cc0000'), false);
  assert.equal(html.includes('katex-error'), false);

  // 截断/未知宏与 JSON 单反斜杠 \fr 均被拒绝
  assert.equal(normalizeLatexInput('E = \\fr'), '');
  assert.equal(normalizeLatexInput('E = \fr'), '');
  assert.equal(normalizeLatexInput('E = \\sq'), '');
  assert.equal(normalizeLatexInput('E = \\al'), '');
  assert.equal(normalizeLatexInput('E = \\lef(x\\righ)'), '');
  assert.equal(normalizeLatexInput('E = \\'), '');

  // FormulaRenderer 必须启用 throwOnError: true 并兜底 #cc0000 / katex-error
  const rendererTsx = fs.readFileSync(new URL('./FormulaRenderer.tsx', import.meta.url), 'utf8');
  assert.match(rendererTsx, /throwOnError\s*:\s*true/);
  assert.match(rendererTsx, /#cc0000/);
});
