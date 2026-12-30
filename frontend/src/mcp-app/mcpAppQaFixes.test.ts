import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { computeCompactFormulaScale } from '../features/thinking/types.ts';
import { classifyHostConnectError, isStandaloneWindow } from './snapshot.ts';

function extractRuleBodies(css: string, selectorRe: RegExp): string[] {
  const bodies: string[] = [];
  const blockRe = /([^{}]+)\{([^{}]*)\}/g;
  for (const match of css.matchAll(blockRe)) {
    const selector = (match[1] ?? '').trim();
    const body = match[2] ?? '';
    if (selectorRe.test(selector)) {
      bodies.push(body);
    }
  }
  return bodies;
}

function extractMediaBlock(css: string, queryRe: RegExp): string {
  let out = '';
  let idx = 0;
  while (idx < css.length) {
    const at = css.indexOf('@media', idx);
    if (at < 0) break;
    const openBrace = css.indexOf('{', at);
    if (openBrace < 0) break;
    const header = css.slice(at, openBrace).trim();
    let depth = 0;
    let closeBrace = openBrace;
    for (; closeBrace < css.length; closeBrace += 1) {
      if (css[closeBrace] === '{') depth += 1;
      else if (css[closeBrace] === '}') {
        depth -= 1;
        if (depth === 0) break;
      }
    }
    if (queryRe.test(header)) {
      out += css.slice(openBrace + 1, closeBrace) + '\n';
    }
    idx = closeBrace + 1;
  }
  return out;
}

test('BUG-oop3wb-R2-4: ThinkingGraphPane measures fullscreen safe insets and merges with caller safeViewportInsets', () => {
  const paneTsx = fs.readFileSync(
    new URL('../features/thinking/ThinkingGraphPane.tsx', import.meta.url),
    'utf8',
  );
  assert.match(paneTsx, /computeFullscreenSafeInsets/);
  assert.match(paneTsx, /DEFAULT_FULLSCREEN_SAFE_INSETS/);
  assert.match(
    paneTsx,
    /chromeSafeInsets\s*=\s*fullScreenStage\s*\?\s*\(measuredFullscreenInsets\s*\?\?\s*DEFAULT_FULLSCREEN_SAFE_INSETS\)\s*:\s*undefined/,
  );
  assert.match(paneTsx, /Math\.max\(safeViewportInsets\.top,\s*chromeSafeInsets\.top\)/);
  assert.match(paneTsx, /safeViewportInsets=\{effectiveSafeInsets\}/);
  assert.match(paneTsx, /safeInsetsReady=\{safeInsetsReady\}/);
  assert.match(paneTsx, /if\s*\(!safeViewportInsets\s*\|\|\s*!safeInsetsReady\)\s*return;/);
});

test('BUG-oop3wb-R2-5: McpThinkingApp renders reference reader chunks through parseReferenceChunkSegments and FormulaRenderer', () => {
  const appTsx = fs.readFileSync(new URL('./McpThinkingApp.tsx', import.meta.url), 'utf8');
  const css = fs.readFileSync(new URL('./mcp-app.css', import.meta.url), 'utf8');
  assert.match(appTsx, /parseReferenceChunkSegments\(chunk\.chunk_text\)/);
  assert.match(appTsx, /mcp-ref-chunk-formula/);
  assert.match(appTsx, /mcp-ref-inline-math/);
  assert.ok(
    extractRuleBodies(css, /^\.mcp-ref-inline-math$/).some((b) =>
      /display\s*:\s*inline-block/.test(b),
    ),
    'expected .mcp-ref-inline-math to keep inline layout',
  );
});

test('BUG-oop3wb-R2-6: all MCP sheets register useEscapeLayer and status pills prevent narrow vertical wrapping', () => {
  const appTsx = fs.readFileSync(new URL('./McpThinkingApp.tsx', import.meta.url), 'utf8');
  const css = fs.readFileSync(new URL('./mcp-app.css', import.meta.url), 'utf8');

  assert.match(appTsx, /import\s*\{[^}]*useEscapeLayer[^}]*\}\s*from\s*'\.\.\/ui\/escapeLayer'/);
  for (const stateExpr of [
    'boardPickerOpen',
    'composeOpen',
    'refReaderOpen',
    'triageSheetOpen',
    'logicBriefOpen',
    'Boolean\\(inspectorDraft\\)',
  ]) {
    assert.match(
      appTsx,
      new RegExp(`useEscapeLayer\\(${stateExpr},`),
      `expected useEscapeLayer registration for ${stateExpr}`,
    );
  }

  const statusPillBodies = extractRuleBodies(css, /^\.mcp-status-pill$/);
  assert.ok(statusPillBodies.length > 0, 'expected .mcp-status-pill rule');
  assert.ok(
    statusPillBodies.some((b) => /white-space\s*:\s*nowrap/.test(b)),
    'expected .mcp-status-pill to set white-space: nowrap',
  );
  assert.ok(
    statusPillBodies.some((b) => /flex-shrink\s*:\s*0/.test(b)),
    'expected .mcp-status-pill to set flex-shrink: 0',
  );

  const kindPillBodies = extractRuleBodies(css, /^\.mcp-triage-kind-pill$/);
  assert.ok(
    kindPillBodies.some(
      (b) => /white-space\s*:\s*nowrap/.test(b) && /flex-shrink\s*:\s*0/.test(b),
    ),
    'expected .mcp-triage-kind-pill to prevent wrapping',
  );

  const causalBtnBodies = extractRuleBodies(css, /^\.mcp-causal-node-btn$/);
  assert.ok(
    causalBtnBodies.some((b) => /min-width\s*:\s*0/.test(b) && /flex\s*:\s*1\s+1\s+auto/.test(b)),
    'expected .mcp-causal-node-btn to allow label wrapping without crushing pill',
  );

  const causalActionBodies = extractRuleBodies(css, /^\.mcp-causal-step-row\s*>\s*\.mcp-chip$/);
  assert.ok(
    causalActionBodies.some((b) => /flex-shrink\s*:\s*0/.test(b)),
    'expected verify chip in .mcp-causal-step-row to set flex-shrink: 0',
  );
});

test('BUG-oop3wb-R2-7: narrow MCP graph floating header wraps cleanly and keeps lab menu within bounds', () => {
  const css = fs.readFileSync(new URL('./mcp-app.css', import.meta.url), 'utf8');
  const narrowBlock = extractMediaBlock(css, /max-width\s*:\s*760px/);
  assert.ok(narrowBlock.length > 0, 'expected @media (max-width: 760px) block in mcp-app.css');

  const headerBodies = extractRuleBodies(
    narrowBlock,
    /^\.mcp-canvas-host\s+\.tg-pane--fullscreen\s+\.tg-header$/,
  );
  assert.ok(
    headerBodies.some(
      (b) => /flex-wrap\s*:\s*wrap/.test(b) && /overflow\s*:\s*visible/.test(b),
    ),
    'expected MCP narrow fullscreen .tg-header to wrap and avoid horizontal clipping',
  );

  const actionsBodies = extractRuleBodies(
    narrowBlock,
    /^\.mcp-canvas-host\s+\.tg-pane--fullscreen\s+\.tg-header-actions$/,
  );
  assert.ok(
    actionsBodies.some(
      (b) => /flex-wrap\s*:\s*wrap/.test(b) && /flex\s*:\s*1\s+1\s+100%/.test(b),
    ),
    'expected MCP narrow .tg-header-actions to wrap within full header row width',
  );

  const labWrapBodies = extractRuleBodies(
    narrowBlock,
    /^\.mcp-canvas-host\s+\.tg-pane--fullscreen\s+\.tg-lab-menu-wrap$/,
  );
  assert.ok(
    labWrapBodies.some((b) => /position\s*:\s*static/.test(b)),
    'expected .tg-lab-menu-wrap to use position: static on narrow widths so menu never clips left',
  );

  const labMenuBodies = extractRuleBodies(
    narrowBlock,
    /^\.mcp-canvas-host\s+\.tg-pane--fullscreen\s+\.tg-lab-menu$/,
  );
  assert.ok(
    labMenuBodies.some((b) => /left\s*:\s*0/.test(b) && /right\s*:\s*0/.test(b)),
    'expected .tg-lab-menu to stay clamped within header left/right bounds on narrow widths',
  );
});

test('BUG-oop3wb-R2-11: standalone empty MCP App skips self-connect and hides raw English RPC errors', () => {
  const selfWin: { parent?: unknown } = {};
  selfWin.parent = selfWin;
  assert.equal(isStandaloneWindow(selfWin), true);
  assert.equal(isStandaloneWindow({ parent: {} }), false);
  assert.equal(isStandaloneWindow(null), true);

  assert.deepEqual(classifyHostConnectError(new Error('Method not found')), {
    isStandaloneFallback: true,
    message: null,
  });
  assert.deepEqual(classifyHostConnectError({ code: -32601, message: 'Method not found' }), {
    isStandaloneFallback: true,
    message: null,
  });
  assert.deepEqual(classifyHostConnectError(new Error('ui/initialize not implemented')), {
    isStandaloneFallback: true,
    message: null,
  });

  const unknownErr = classifyHostConnectError(new Error('PostMessage transport timeout'));
  assert.equal(unknownErr.isStandaloneFallback, false);
  assert.ok(unknownErr.message && /[\u4e00-\u9fff]/.test(unknownErr.message));
  assert.doesNotMatch(unknownErr.message ?? '', /Method not found|timeout/i);

  const appTsx = fs.readFileSync(new URL('./McpThinkingApp.tsx', import.meta.url), 'utf8');
  assert.match(appTsx, /isStandaloneWindow\(window\)/);
  assert.match(appTsx, /classifyHostConnectError\(err\)/);
});

test('BUG-oop3wb-R2-12: graph formulas auto-scale cleanly and anchor/footer text ellipsize properly', () => {
  // Exact fit or shorter formula stays at 1.0x
  assert.equal(computeCompactFormulaScale(180, 199), 1);
  assert.equal(computeCompactFormulaScale(199, 199), 1);
  // Moderately wide formula (e.g. T_batch(V, M) = O(V + E + M) << O(M * V)) shrinks cleanly to fit
  const mediumScale = computeCompactFormulaScale(235, 199);
  assert.ok(mediumScale < 1 && mediumScale >= 0.78, `expected readable scale, got ${mediumScale}`);
  assert.ok(235 * mediumScale <= 199, 'expected scaled formula width to fit without horizontal scroll');
  // Ultra-wide formula clamps at readable minimum floor
  assert.equal(computeCompactFormulaScale(600, 199), 0.68);
  // Invalid measurements safely fall back to 1
  assert.equal(computeCompactFormulaScale(0, 199), 1);
  assert.equal(computeCompactFormulaScale(235, 0), 1);

  const cardTsx = fs.readFileSync(
    new URL('../features/thinking/ThinkingCardNode.tsx', import.meta.url),
    'utf8',
  );
  assert.match(cardTsx, /computeCompactFormulaScale/);
  assert.match(cardTsx, /--tg-formula-scale/);
  assert.match(cardTsx, /is-overflowing/);

  const graphCss = fs.readFileSync(
    new URL('../features/thinking/thinking-graph.css', import.meta.url),
    'utf8',
  );
  assert.match(graphCss, /calc\(0\.92em\s*\*\s*var\(--tg-formula-scale,\s*1\)\)/);
  assert.match(graphCss, /\.tg-card-formula\.is-overflowing/);

  const appCss = fs.readFileSync(new URL('./mcp-app.css', import.meta.url), 'utf8');
  const graphAnchorBodies = extractRuleBodies(appCss, /^\.mcp-anchor-chip\.mcp-graph-anchor-chip$/);
  assert.ok(
    graphAnchorBodies.some(
      (b) =>
        /display\s*:\s*block/.test(b) &&
        /overflow\s*:\s*hidden/.test(b) &&
        /text-overflow\s*:\s*ellipsis/.test(b) &&
        /white-space\s*:\s*nowrap/.test(b),
    ),
    'expected .mcp-anchor-chip.mcp-graph-anchor-chip to use block display so ellipsis renders',
  );

  const actionLeftSpanBodies = extractRuleBodies(
    appCss,
    /^\.mcp-action-bar-left\s*>\s*span:not\(\.mcp-selected-dot\)$/,
  );
  assert.ok(
    actionLeftSpanBodies.some(
      (b) =>
        /min-width\s*:\s*0/.test(b) &&
        /overflow\s*:\s*hidden/.test(b) &&
        /text-overflow\s*:\s*ellipsis/.test(b) &&
        /white-space\s*:\s*nowrap/.test(b),
    ),
    'expected inner span of .mcp-action-bar-left to apply text-overflow: ellipsis',
  );

  const appTsx = fs.readFileSync(new URL('./McpThinkingApp.tsx', import.meta.url), 'utf8');
  assert.match(appTsx, /<span title=\{selectedNode\.label\}>已选：\{selectedNode\.label\}<\/span>/);
});

test('outline cards support per-card SVG fold toggle, compact 1-line mode, and global collapse-all button', () => {
  const appTsx = fs.readFileSync(new URL('./McpThinkingApp.tsx', import.meta.url), 'utf8');
  const appCss = fs.readFileSync(new URL('./mcp-app.css', import.meta.url), 'utf8');

  assert.match(appTsx, /buildOutlineTreeRows\(/);
  assert.match(appTsx, /data-testid="mcp-outline-fold-all-btn"/);
  assert.match(appTsx, /data-testid=\{`mcp-fold-card-\$\{node\.id\}`\}/);
  assert.match(appTsx, /<McpIcon name="chevron" className="mcp-fold-chevron" \/>/);
  assert.doesNotMatch(appTsx, /\{isCollapsed \? `▸ \+\$\{childCount\}` : '▾'\}/);

  const compactBodies = extractRuleBodies(appCss, /^\.mcp-outline-label\.is-compact$/);
  assert.ok(
    compactBodies.some(
      (b) =>
        /white-space\s*:\s*nowrap/.test(b) &&
        /overflow\s*:\s*hidden/.test(b) &&
        /text-overflow\s*:\s*ellipsis/.test(b),
    ),
    'expected .mcp-outline-label.is-compact to render single-line ellipsis preview',
  );
  const chevronBodies = extractRuleBodies(appCss, /^\.mcp-fold-chevron$/);
  assert.ok(
    chevronBodies.some((b) => /color\s*:\s*currentColor/.test(b)),
    'expected .mcp-fold-chevron to inherit button color via currentColor',
  );
});
