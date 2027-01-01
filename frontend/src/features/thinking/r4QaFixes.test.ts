import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  buildCellNodeIndex,
  computeCellSpans,
  createThinkingCell,
  serializeCells,
} from '../writing/thinkingCells.ts';
import * as thinkingLayout from './layout.ts';
import { reanchorGraphEvidenceForTextEdit } from './prune.ts';
import { resolveSpatialNeighbor } from './treeNavigation.ts';
import {
  extractPinnedPositions,
  getCardDisplayMeta,
  verifyCodePointEvidence,
  type PinnedPositionMap,
  type Point2D,
  type ThinkingGraphState,
  type ThinkingNode,
} from './types.ts';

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

function makeNode(id: string, parent_id: string | null, label: string): ThinkingNode {
  return {
    id,
    parent_id,
    kind: parent_id ? 'option' : 'issue',
    label,
  };
}

test('BUG-20a4e0-R4-1: prose spotlight backdrop and textarea share tab-size/wrap box model and sync scrollTop across view switches', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');

  // 1) Shared rule for backdrop and textarea must lock tab-size: 4, font-family, and wrapping properties
  const sharedBlocks = extractDeclarationsForSelector(
    css,
    /^\.thinking-stage\s+\.editor-spotlight-backdrop,\s*\.thinking-stage\s+\.diary-input$/,
  );
  const sharedCss = sharedBlocks.join('\n');
  assert.match(sharedCss, /\btab-size\s*:\s*4\s*;/, 'shared backdrop/textarea rule must set tab-size: 4');
  assert.match(sharedCss, /\bwhite-space\s*:\s*pre-wrap\s*;/, 'shared backdrop/textarea rule must set white-space: pre-wrap');
  assert.match(sharedCss, /\boverflow-wrap\s*:\s*break-word\s*;/, 'shared backdrop/textarea rule must set overflow-wrap: break-word');
  assert.match(sharedCss, /\bword-wrap\s*:\s*break-word\s*;/, 'shared backdrop/textarea rule must set word-wrap: break-word');
  assert.match(sharedCss, /\bfont-family\s*:\s*var\(--font-body\)\s*;/, 'shared backdrop/textarea rule must share font-family: var(--font-body)');

  // 2) Keep BUG-299cb0-R2-4 balanced padding/negative margin contract intact on .editor-spotlight-mark
  const markBlocks = extractDeclarationsForSelector(css, /^\.editor-spotlight-mark$/);
  const markCss = markBlocks.join('\n');
  assert.match(markCss, /padding:\s*1px 4px 1px 5px;/);
  assert.match(markCss, /margin:\s*0 -4px 0 -5px;/);

  // 3) WritePage must sync spotlight inner transform directly from el.scrollTop and re-sync on editorViewMode switches
  assert.match(
    writePage,
    /const\s+spotlightInnerRef\s*=\s*useRef<HTMLDivElement>\(null\);/,
    'expected spotlightInnerRef for synchronous scrollTop transform sync',
  );
  assert.match(
    writePage,
    /const\s+syncSpotlightScroll\s*=\s*useCallback\([\s\S]*?el\.scrollTop[\s\S]*?spotlightInnerRef\.current\.style\.transform[\s\S]*?setEditorScrollTop/,
    'expected syncSpotlightScroll to update inner transform and React scrollTop state from el.scrollTop',
  );
  assert.match(
    writePage,
    /if\s*\(\s*mode\s*===\s*'full'\s*\)\s*\{\s*setEditorScrollTop\(0\);\s*\}/,
    'expected handleToggleViewMode to reset stale editorScrollTop when switching back to full view',
  );
  assert.match(
    writePage,
    /syncBackdropMetrics\s*=\s*useCallback\(\(\)\s*=>\s*\{[\s\S]*?syncSpotlightScroll\(el\)/,
    'expected syncBackdropMetrics to sync scrollTop alongside clientWidth',
  );
  assert.match(
    writePage,
    /useLayoutEffect\(\(\)\s*=>\s*\{\s*syncBackdropMetrics\(\);\s*\},\s*\[[^\]]*editorViewMode[^\]]*activeSpotlight[^\]]*\]\);/,
    'expected syncBackdropMetrics useLayoutEffect to re-run on editorViewMode and activeSpotlight changes',
  );
  assert.match(
    writePage,
    /new ResizeObserver\(\(\)\s*=>\s*syncBackdropMetrics\(\)\)[\s\S]*?\},\s*\[[^\]]*editorViewMode[^\]]*\]\);/,
    'expected ResizeObserver effect to re-bind when editorViewMode switches back to full',
  );
  assert.match(
    writePage,
    /syncSpotlightScroll\(el\);\s*const\s+mark\s*=\s*spotlightBackdropRef\.current\?\.querySelector/,
    'expected hover auto-scroll effect to sync spotlight scrollTop before measuring mark rect',
  );
  assert.match(
    writePage,
    /onScroll=\{\(?e\)?\s*=>\s*syncSpotlightScroll\(e\.currentTarget\)\}/,
    'expected textarea onScroll to route through syncSpotlightScroll',
  );
});

test('BUG-20a4e0-R4-2: ReactFlow disables built-in arrow-key hijack so spatial neighbor navigation works in vertical, horizontal, and radial layouts', () => {
  const paneTsx = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');

  // 1) <ReactFlow> must set disableKeyboardA11y so NodeWrapper.onKeyDown stops calling preventDefault() + moveSelectedNodes() on Arrow keys
  const reactFlowOpenMatch = paneTsx.match(/<ReactFlow<ThinkingFlowNode,\s*ThinkingFlowEdge>([\s\S]*?)proOptions=/);
  assert.ok(reactFlowOpenMatch, 'missing <ReactFlow> JSX opening tag');
  assert.match(
    reactFlowOpenMatch[1]!,
    /\bdisableKeyboardA11y(?:\s*=\s*\{\s*true\s*\})?(?=\s|$)/,
    'expected <ReactFlow> to enable disableKeyboardA11y so arrow keys reach resolveSpatialNeighbor',
  );

  // 2) Verify resolveSpatialNeighbor itself leaves n1 in vertical, horizontal, and radial modes
  const graph: ThinkingGraphState = {
    nodes: [
      makeNode('n1', null, '根议题'),
      makeNode('n2', 'n1', '方案 A'),
      makeNode('n3', 'n1', '方案 B'),
    ],
    edges: [],
  };

  const verticalPos: Record<string, Point2D> = {
    n1: { x: 200, y: 0 },
    n2: { x: 0, y: 200 },
    n3: { x: 400, y: 200 },
  };
  assert.equal(resolveSpatialNeighbor(graph, verticalPos, 'n1', 'ArrowDown', 'vertical'), 'n2');

  const horizontalPos: Record<string, Point2D> = {
    n1: { x: 0, y: 120 },
    n2: { x: 320, y: 0 },
    n3: { x: 320, y: 240 },
  };
  assert.equal(resolveSpatialNeighbor(graph, horizontalPos, 'n1', 'ArrowRight', 'horizontal'), 'n2');

  const radialPos: Record<string, Point2D> = {
    n1: { x: 0, y: 0 },
    n2: { x: 320, y: 0 },
    n3: { x: -320, y: 0 },
  };
  assert.equal(resolveSpatialNeighbor(graph, radialPos, 'n1', 'ArrowRight', 'radial'), 'n2');
  assert.equal(resolveSpatialNeighbor(graph, radialPos, 'n1', 'ArrowLeft', 'radial'), 'n3');
});

test('BUG-20a4e0-R4-3: fullscreen .tg-cognitive-nav clears floating pod safe insets and overrides global 44px button/input bloat', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const navFullscreenBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-pane--fullscreen\s+\.tg-cognitive-nav$/,
  );
  assert.ok(navFullscreenBlocks.length > 0, 'missing .tg-pane--fullscreen .tg-cognitive-nav rule');
  const navFullscreenCss = navFullscreenBlocks.join('\n');
  assert.match(
    navFullscreenCss,
    /margin(?:-left)?\s*:[\s\S]*--tg-safe-left/,
    'expected .tg-pane--fullscreen .tg-cognitive-nav to reserve left space using --tg-safe-left',
  );
  assert.match(
    navFullscreenCss,
    /margin(?:-right)?\s*:[\s\S]*--tg-safe-right/,
    'expected .tg-pane--fullscreen .tg-cognitive-nav to reserve right space using --tg-safe-right',
  );
  assert.match(
    navFullscreenCss,
    /\bz-index\s*:\s*16\s*;/,
    'expected explicit z-index: 16 on .tg-pane--fullscreen .tg-cognitive-nav',
  );

  // Scoped compact overrides prevent global styles.css button/input rules from inflating bar height to 112px
  const miniBtnBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-cognitive-nav\s+\.tg-cognitive-mini-btn$/,
  );
  const chipBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-cognitive-nav\s+\.tg-cognitive-chip$/,
  );
  const inputBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-cognitive-nav\s+\.tg-cognitive-search-input$/,
  );
  assert.match(miniBtnBlocks.join('\n'), /min-height:\s*24px\s*;/);
  assert.match(miniBtnBlocks.join('\n'), /min-width:\s*24px\s*;/);
  assert.match(chipBlocks.join('\n'), /min-height:\s*24px\s*;/);
  assert.match(chipBlocks.join('\n'), /min-width:\s*24px\s*;/);
  assert.match(inputBlocks.join('\n'), /padding:\s*2px\s+4px\s*;/);
  assert.match(inputBlocks.join('\n'), /border:\s*0\s*;/);

  // Mobile breakpoint resets horizontal safe margins so narrow screens keep full width
  const mobileMediaMatch = css.match(/@media\s*\(max-width:\s*760px\)\s*\{([\s\S]*?)\n\}/);
  assert.ok(mobileMediaMatch, 'missing @media (max-width: 760px) block');
  assert.match(
    mobileMediaMatch[1]!,
    /\.tg-pane--fullscreen\s+\.tg-cognitive-nav\s*\{[^}]*margin-left:\s*0\s*;[^}]*margin-right:\s*0\s*;/,
    'expected mobile breakpoint to reset .tg-cognitive-nav horizontal margins to 0',
  );
});

test('BUG-20a4e0-R4-4: full-prose edits reanchor downstream evidence offsets, preserve unmatched quotes on deletion, and prevent stale offsets from attaching to unrelated cells', () => {
  const mkEv = (text: string, quote: string, occurrence: 'first' | 'last' = 'first') => {
    const idx = occurrence === 'first' ? text.indexOf(quote) : text.lastIndexOf(quote);
    assert.ok(idx >= 0, `quote not found: ${quote}`);
    const start = Array.from(text.slice(0, idx)).length;
    return { start, end: start + Array.from(quote).length, quote };
  };

  const q1 = '议题：本地知识图谱检索选型';
  const dup = '保持跨格高亮与偏移严格对齐';
  const q5 = '核心方案：SQLite FTS5 加向量索引';
  const q10 = '监控指标：P99 延迟超过 250ms 自动降级';
  const prevBody = `${q1}\n\n内部双换行保留测试\n\n${q5}\n${dup}\n\n${q10}\n${dup}`;
  const prefix = '前缀插入十二个字符在这里';
  const nextBody = prevBody.replace('内部双换行保留测试', `${prefix}内部双换行保留测试`);

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', parent_id: null, kind: 'issue', label: '检索选型', origin: 'body', evidence: mkEv(prevBody, q1) },
      { id: 'n5', parent_id: 'n1', kind: 'option', label: '混合索引', origin: 'body', evidence: mkEv(prevBody, q5) },
      { id: 'n5d', parent_id: 'n5', kind: 'fact', label: '对齐约束', origin: 'body', evidence: mkEv(prevBody, dup, 'first') },
      { id: 'n10', parent_id: 'n1', kind: 'action', label: '降级告警', origin: 'body', evidence: mkEv(prevBody, q10) },
      { id: 'n10d', parent_id: 'n10', kind: 'fact', label: '对齐复核', origin: 'body', evidence: mkEv(prevBody, dup, 'last') },
    ],
    edges: [],
  };

  // 1) Pure insertion before cell 1 keeps n1 unchanged and shifts n5/n10 (+ duplicate quotes) by +12 code points
  const shifted = reanchorGraphEvidenceForTextEdit(graph, prevBody, nextBody);
  assert.equal(shifted.changed, true);
  assert.deepEqual(shifted.graph.nodes[0]!.evidence, graph.nodes[0]!.evidence);
  assert.equal(shifted.graph.nodes[1]!.evidence!.start, graph.nodes[1]!.evidence!.start + Array.from(prefix).length);
  assert.equal(shifted.graph.nodes[2]!.evidence!.start, graph.nodes[2]!.evidence!.start + Array.from(prefix).length);
  assert.equal(shifted.graph.nodes[3]!.evidence!.start, graph.nodes[3]!.evidence!.start + Array.from(prefix).length);
  assert.equal(shifted.graph.nodes[4]!.evidence!.start, graph.nodes[4]!.evidence!.start + Array.from(prefix).length);
  for (const node of shifted.graph.nodes) {
    assert.notEqual(verifyCodePointEvidence(nextBody, node.evidence), null, `verify failed for ${node.id}`);
  }

  // 2) Full-prose replacement with extreme 48-char blank-line sample preserves unmatched evidence for undo/prune
  const extremeCells = [
    createThinkingCell('', 'ex-0'),
    createThinkingCell('首行前空两行', 'ex-1'),
    createThinkingCell('中间六个换行\n\n\n\n末尾补齐空白行测试样本字符', 'ex-2'),
  ];
  const extremeBody = serializeCells(extremeCells);
  const replaced = reanchorGraphEvidenceForTextEdit(graph, prevBody, extremeBody);
  assert.equal(replaced.graph.nodes[0]!.evidence?.quote, q1);

  // 2b) ZWJ emoji insertion and deletion keep downstream code-point offsets exact
  const emojiInsert = '🚀👨‍💻';
  const withEmoji = prevBody.replace('内部双换行保留测试', `${emojiInsert}内部双换行保留测试`);
  const emojiShifted = reanchorGraphEvidenceForTextEdit(graph, prevBody, withEmoji);
  assert.equal(emojiShifted.changed, true);
  assert.equal(
    emojiShifted.graph.nodes[1]!.evidence!.start,
    graph.nodes[1]!.evidence!.start + Array.from(emojiInsert).length,
  );
  assert.notEqual(verifyCodePointEvidence(withEmoji, emojiShifted.graph.nodes[1]!.evidence), null);

  const emojiRemoved = reanchorGraphEvidenceForTextEdit(emojiShifted.graph, withEmoji, prevBody);
  assert.equal(emojiRemoved.changed, true);
  assert.deepEqual(emojiRemoved.graph.nodes[1]!.evidence, graph.nodes[1]!.evidence);
  assert.notEqual(verifyCodePointEvidence(prevBody, emojiRemoved.graph.nodes[1]!.evidence), null);

  // 3) Even when stale evidence spans overlap unrelated cell 3 ('中间六个换行'), buildCellNodeIndex must assign 0 cards
  const staleTree: ThinkingGraphState = {
    nodes: [
      { id: 'n1', parent_id: null, kind: 'issue', label: '本地知识图谱检索选型', origin: 'body', evidence: { start: 0, end: 24, quote: q1 } },
      ...Array.from({ length: 10 }, (_, idx) => ({
        id: `n${idx + 2}`,
        parent_id: 'n1',
        kind: 'fact' as const,
        label: `旧推演卡片 ${idx + 2}`,
        origin: 'body' as const,
        evidence: { start: 80 + idx * 10, end: 90 + idx * 10, quote: `不存在于极端样本中的原文${idx + 2}` },
      })),
    ],
    edges: [],
  };
  const extremeIndex = buildCellNodeIndex(staleTree, computeCellSpans(extremeCells), new Map());
  assert.equal(extremeIndex.nodeIdsByCellId.get('ex-0')?.length ?? 0, 0);
  assert.equal(extremeIndex.nodeIdsByCellId.get('ex-1')?.length ?? 0, 0);
  assert.equal(extremeIndex.nodeIdsByCellId.get('ex-2')?.length ?? 0, 0);

  // 4) WritePage full-prose textarea routes through handleProseChange calling reanchorEvidenceForFullTextLocal
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
  assert.match(
    writePage,
    /const\s+handleProseChange\s*=\s*useCallback\([\s\S]*?thinking\.reanchorEvidenceForFullTextLocal\(\{\s*prevBody,\s*nextBody\s*\}\)/,
    'expected handleProseChange to reanchor full-prose evidence before calling change()',
  );
  assert.match(
    writePage,
    /onChange=\{e\s*=>\s*\{\s*handleProseChange\(\s*e\.target\.value,\s*e\.currentTarget\.selectionStart\s*\?\?\s*e\.currentTarget\.value\.length,?\s*\);\s*\}\}/,
    'expected full-prose textarea onChange to delegate to handleProseChange',
  );
});

test('BUG-20a4e0-R4-5: dot roam shortcut avoids Cmd+Shift+G collision with Knowledge Atlas', () => {
  const paneTsx = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  const switcherTsx = fs.readFileSync(new URL('../writing/WebRecordSwitcher.tsx', import.meta.url), 'utf8');
  const desktopTsx = fs.readFileSync(new URL('../../desktop/DesktopWorkspace.tsx', import.meta.url), 'utf8');

  // Knowledge Atlas keeps exclusive ownership of Cmd/Ctrl+Shift+G
  assert.match(switcherTsx, /key === 'g' && event\.shiftKey[\s\S]{0,120}setAtlasOpen/);
  assert.match(desktopTsx, /key === 'g' && event\.shiftKey[\s\S]{0,120}setAtlasOpen/);

  // Dot roam must NOT bind Cmd/Ctrl+Shift+G or advertise ⌘⇧G in its menu hint
  assert.doesNotMatch(
    paneTsx,
    /event\.shiftKey\s*&&\s*!event\.altKey\s*&&\s*event\.key\.toLowerCase\(\)\s*===\s*'g'/,
    'ThinkingGraphPane must not collide with Knowledge Atlas on Cmd/Ctrl+Shift+G',
  );
  assert.doesNotMatch(paneTsx, /⌘⇧G/, 'dot roam hint must not advertise ⌘⇧G');
  assert.match(
    paneTsx,
    /(?:isPrimaryModifierKey\(event\)|\(event\.metaKey \|\| event\.ctrlKey\))\s*&&\s*event\.shiftKey\s*(?:&&\s*!event\.altKey\s*)?&&\s*event\.key\.toLowerCase\(\)\s*===\s*'e'\s*\)[\s\S]{0,100}handleToggleDotRoam\(\)/,
    'expected dot roam toggle to bind Cmd/Ctrl+Shift+E',
  );
  assert.match(paneTsx, /方向键滑索穿梭（G \/ ⌘\/Ctrl\+Shift\+E）/);
});

test('BUG-20a4e0-R4-6: zoom popover, cognitive nav, and radar buttons override global 44x44 button bloat', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const zoomPresetCss = extractDeclarationsForSelector(css, /^\.tg-zoom-preset-btn$/).join('\n');
  assert.match(zoomPresetCss, /min-height:\s*(?:2[4-9]|3[0-2])px\s*;/);
  assert.match(zoomPresetCss, /min-width:\s*0\s*;/);

  const zoomFitCss = extractDeclarationsForSelector(css, /^\.tg-zoom-fit-menu-btn$/).join('\n');
  assert.match(zoomFitCss, /min-height:\s*(?:2[4-9]|3[0-2])px\s*;/);
  assert.match(zoomFitCss, /min-width:\s*0\s*;/);

  const radarCloseCss = extractDeclarationsForSelector(css, /^\.tg-radar-close$/).join('\n');
  assert.match(radarCloseCss, /min-height:\s*(?:2[4-9]|3[0-2])px\s*;/);
  assert.match(radarCloseCss, /min-width:\s*(?:2[4-9]|3[0-2])px\s*;/);

  const radarPillCss = extractDeclarationsForSelector(css, /^\.tg-radar-toggle-pill$/).join('\n');
  assert.match(radarPillCss, /min-height:\s*(?:2[4-9]|3[0-2])px\s*;/);
  assert.match(radarPillCss, /min-width:\s*0\s*;/);

  const miniBtnCss = extractDeclarationsForSelector(css, /^\.tg-cognitive-nav\s+\.tg-cognitive-mini-btn$/).join('\n');
  const chipCss = extractDeclarationsForSelector(css, /^\.tg-cognitive-nav\s+\.tg-cognitive-chip$/).join('\n');
  assert.match(miniBtnCss, /min-height:\s*24px\s*;/);
  assert.match(chipCss, /min-height:\s*24px\s*;/);
});

test('BUG-20a4e0-R4-9: dot roam menu orb renders as inline-block and view/lab menu manages focus on open and Escape', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const paneTsx = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');

  const orbCss = extractDeclarationsForSelector(css, /^\.tg-dot-roam-btn-orb$/).join('\n');
  assert.match(orbCss, /display\s*:\s*inline-block\s*;/, 'expected .tg-dot-roam-btn-orb to set display: inline-block');
  assert.match(orbCss, /flex-shrink\s*:\s*0\s*;/, 'expected .tg-dot-roam-btn-orb to set flex-shrink: 0');
  assert.match(orbCss, /width\s*:\s*7px\s*;/);
  assert.match(orbCss, /height\s*:\s*7px\s*;/);

  assert.match(paneTsx, /ref=\{labMenuTriggerRef\}/, 'expected lab menu trigger button to bind labMenuTriggerRef');
  assert.match(paneTsx, /ref=\{labMenuRef\}/, 'expected lab menu popover to bind labMenuRef');
  assert.match(
    paneTsx,
    /menu\.querySelectorAll<HTMLButtonElement>\('button:not\(\[disabled\]\)'\)/,
    'expected lab menu to query enabled menu buttons for focus movement',
  );
  assert.match(
    paneTsx,
    /items\[0\]\?\.focus\(\{\s*preventScroll:\s*true\s*\}\)/,
    'expected lab menu open effect to move focus to first enabled item',
  );
  assert.match(
    paneTsx,
    /restoreLabMenuFocusRef\.current[\s\S]*?labMenuTriggerRef\.current\?\.focus\(/,
    'expected lab menu close via Escape to restore focus to trigger button',
  );
});

test('BUG-20a4e0-R4-10: streaming nodes avoid ResizeObserver loops and empty hint avoids orphan wrap', () => {
  const paneTsx = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  const cardTsx = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  // 1) Do not clamp unmeasured ReactFlow node wrappers to initialHeight: CARD_HEIGHT (96px),
  // which causes jr(node) to strip height inside ReactFlow's ResizeObserver callback and fire loop errors.
  const createdNodeMatch = paneTsx.match(/const\s+created:\s*ThinkingFlowNode\s*=\s*\{([\s\S]*?)\};/);
  assert.ok(createdNodeMatch, 'expected created ThinkingFlowNode object in ThinkingGraphPane');
  assert.doesNotMatch(
    createdNodeMatch[1]!,
    /\binitialHeight\s*:/,
    'must not pass initialHeight on ThinkingFlowNode (causes 96px -> natural height snap inside ReactFlow ResizeObserver)',
  );

  // 2) ThinkingCardNode must defer ResizeObserver overflow checks via requestAnimationFrame and cancel on cleanup.
  const cardRoMatch = cardTsx.match(/useLayoutEffect\(\(\)\s*=>\s*\{[\s\S]*?const\s+checkOverflow\s*=\s*\(\)[\s\S]*?\},\s*\[[^\]]*\]\);/);
  assert.ok(cardRoMatch, 'expected checkOverflow useLayoutEffect in ThinkingCardNode');
  assert.doesNotMatch(
    cardRoMatch[0]!,
    /new\s+ResizeObserver\(\s*checkOverflow\s*\)/,
    'must not invoke checkOverflow synchronously inside ResizeObserver callback',
  );
  assert.match(cardRoMatch[0]!, /requestAnimationFrame\(/, 'expected ResizeObserver callback to coalesce via requestAnimationFrame');
  assert.match(cardRoMatch[0]!, /cancelAnimationFrame\(/, 'expected cleanup to cancel pending requestAnimationFrame');

  // 3) Gating/streaming empty hint must break cleanly into two balanced lines without orphan 「布。」 wrap.
  assert.match(paneTsx, /<p\s+className="tg-empty-hint">/);
  assert.match(
    paneTsx,
    /当前场景：\$\{sceneLabel\} · \$\{EFFORT_LABELS\[telemetry\.effort\]\}[\s\S]{0,60}<br \/>[\s\S]{0,60}首批卡片就绪后将自动淡入画布。/,
    'expected streaming empty hint to break cleanly before 「首批卡片就绪后将自动淡入画布。」',
  );
  const emptyPCss = extractDeclarationsForSelector(css, /^\.tg-empty-state\s+p$/).join('\n');
  assert.match(emptyPCss, /text-wrap\s*:\s*balance\s*;/, 'expected .tg-empty-state p to set text-wrap: balance');
  const maxWidthMatch = emptyPCss.match(/max-width\s*:\s*(\d+)px\s*;/);
  assert.ok(maxWidthMatch && Number(maxWidthMatch[1]) >= 360, `expected max-width >= 360px, got ${maxWidthMatch?.[1]}`);
});

test('BUG-36f765-R4-1: view mode toggle blocks IME composition switch, prevents blur commit, and defers localStorage persistence until compositionend', () => {
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');

  // 1) Synchronous composingRef tracks compositionstart/update/end without waiting for React state commit
  assert.match(writePage, /const\s+composingRef\s*=\s*useRef\(false\);/);
  assert.match(writePage, /const\s+handleCompositionStart\s*=\s*useCallback\(/);
  assert.match(writePage, /const\s+handleCompositionEnd\s*=\s*useCallback\(/);

  // 2) handleToggleViewMode must reject switching while composingRef.current is true
  const toggleMatch = writePage.match(
    /const\s+handleToggleViewMode\s*=\s*useCallback\([\s\S]*?\},\s*\[[^\]]*\]\);/,
  );
  assert.ok(toggleMatch, 'missing handleToggleViewMode callback in WritePage.tsx');
  assert.match(
    toggleMatch[0],
    /if\s*\(\s*composingRef\.current\s*\)\s*\{/,
    'handleToggleViewMode must guard against active IME composition via composingRef.current',
  );

  // 3) View mode toggle buttons must preventDefault on pointerdown/mousedown during composition so Chromium does not blur-commit preedit text
  assert.match(writePage, /const\s+preventBlurWhileComposing\s*=\s*useCallback\(/);
  const cellsBtnMatch = writePage.match(
    /<button\s+ref=\{\(el\)\s*=>\s*viewModeCapsule\.setItemRef\('cells'[\s\S]*?<\/button>/,
  );
  const fullBtnMatch = writePage.match(
    /<button\s+ref=\{\(el\)\s*=>\s*viewModeCapsule\.setItemRef\('full'[\s\S]*?<\/button>/,
  );
  assert.ok(cellsBtnMatch, 'missing cells toggle button');
  assert.ok(fullBtnMatch, 'missing full toggle button');
  for (const [label, btnTag] of [
    ['cells', cellsBtnMatch[0]],
    ['full', fullBtnMatch[0]],
  ] as const) {
    assert.match(
      btnTag,
      /onPointerDown=\{preventBlurWhileComposing\}/,
      `${label} toggle button must guard onPointerDown while composing`,
    );
    assert.match(
      btnTag,
      /onMouseDown=\{preventBlurWhileComposing\}/,
      `${label} toggle button must guard onMouseDown while composing`,
    );
  }

  // 4) change() must defer persist() and markEdited() while composingRef.current is true
  assert.match(writePage, /const\s+pendingPersistAfterCompositionRef\s*=\s*useRef\(false\);/);
  const changeFnMatch = writePage.match(
    /const\s+change\s*=\s*useCallback\([\s\S]*?\},\s*\[persist,\s*markEdited,\s*cacheKey\]\);/,
  );
  assert.ok(changeFnMatch, 'missing change callback in WritePage.tsx');
  assert.match(
    changeFnMatch[0],
    /if\s*\(\s*composingRef\.current\s*\)\s*\{[\s\S]*?pendingPersistAfterCompositionRef\.current\s*=\s*true;[\s\S]*?return;/,
    'change() must skip localStorage persist while IME composition is active',
  );

  // 5) handleProseChange and handleCellChange must not mutate graph evidence/prune during active composition
  const proseChangeMatch = writePage.match(
    /const\s+handleProseChange\s*=\s*useCallback\([\s\S]*?\},\s*\[[^\]]*\]\);/,
  );
  const cellChangeMatch = writePage.match(
    /const\s+handleCellChange\s*=\s*useCallback\([\s\S]*?\},\s*\[[^\]]*\]\);/,
  );
  assert.ok(proseChangeMatch && cellChangeMatch, 'missing prose/cell change handlers');
  assert.match(
    proseChangeMatch[0],
    /if\s*\(\s*!composingRef\.current\s*&&\s*nextBody\.trim\(\)\s*&&\s*nextBody\s*!==\s*prevBody\s*\)/,
    'handleProseChange must defer evidence reanchor while composing',
  );
  assert.match(
    cellChangeMatch[0],
    /if\s*\(\s*composingRef\.current\s*\)\s*\{[\s\S]*?applyCellsState\(nextCells\);[\s\S]*?change\(nextBody,\s*undefined,\s*nextCells\);[\s\S]*?return;/,
    'handleCellChange must defer graph prune/shift while composing',
  );

  // 6) Both cell list and full prose textarea route composition events through shared handlers
  assert.match(writePage, /onCompositionStart=\{handleCompositionStart\}/);
  assert.match(writePage, /onCompositionEnd=\{handleCompositionEnd\}/);
});

test('BUG-176bba-R2-4: overturned conclusion card clears active checkmark and renders muted historical style', () => {
  const overturnedWithCheck = getCardDisplayMeta({
    kind: 'conclusion',
    tag: '已被推翻',
    icon: '✅',
  });
  assert.equal(overturnedWithCheck.badge, '已被推翻');
  assert.equal(overturnedWithCheck.icon, '↩️');

  const overturnedWithVetoIcon = getCardDisplayMeta({
    kind: 'conclusion',
    tag: '已废弃',
    icon: '🚫',
  });
  assert.equal(overturnedWithVetoIcon.badge, '已废弃');
  assert.equal(overturnedWithVetoIcon.icon, '🚫');

  const activeConclusion = getCardDisplayMeta({
    kind: 'conclusion',
    tag: '改判决策',
    icon: '✅',
  });
  assert.equal(activeConclusion.badge, '改判决策');
  assert.equal(activeConclusion.icon, '✅');

  const activeOptionWithOverturnedTag = getCardDisplayMeta({
    kind: 'option',
    tag: '已否决',
    icon: '🚫',
  });
  assert.equal(activeOptionWithOverturnedTag.icon, '🚫');

  const cardNodeSrc = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.match(cardNodeSrc, /isOverturnedConclusionNode\(node\)/);
  assert.match(cardNodeSrc, /data-overturned=\{isOverturned \? 'true' : undefined\}/);
  assert.match(cardNodeSrc, /tg-card--overturned/);
  assert.match(cardNodeSrc, /tg-card-kind--overturned/);

  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const overturnedCardCss = extractDeclarationsForSelector(
    css,
    /^\.tg-card\.tg-card--overturned$/,
  ).join('\n');
  assert.match(overturnedCardCss, /border-style:\s*dashed\s*;/);

  const overturnedLabelCss = extractDeclarationsForSelector(
    css,
    /^\.tg-card\.tg-card--overturned\s+\.tg-card-label$/,
  ).join('\n');
  assert.match(overturnedLabelCss, /text-decoration:\s*line-through\s*;/);

  const overturnedKindCss = extractDeclarationsForSelector(
    css,
    /^\.tg-card-kind\.tg-card-kind--overturned$/,
  ).join('\n');
  assert.match(overturnedKindCss, /background\s*:/);
});

test('轮盘触发发散同步左侧模式胶囊、归档清空按钮紧凑高度与深色轮盘可读性 (BUG-176bba-R4-6/R4-7)', () => {
  const focusBarSrc = fs.readFileSync(new URL('./NodeFocusBar.tsx', import.meta.url), 'utf8');
  assert.match(focusBarSrc, /initialDivergeMode\?:\s*DivergeMode/);
  assert.match(focusBarSrc, /resolveEffectiveDivergeMode/);

  const writePageSrc = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
  assert.match(writePageSrc, /initialDivergeMode=\{focusEntry\.divergeMode\}/);

  const wheelSrc = fs.readFileSync(new URL('./NodeActionWheel.tsx', import.meta.url), 'utf8');
  assert.match(wheelSrc, /hasSelection\s*\?\s*0\.5[5-9]\s*:\s*1\.0/);

  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const residualBtnCss = extractDeclarationsForSelector(
    css,
    /^\.tg-residual-banner\s+button$/,
  ).join('\n');
  assert.match(residualBtnCss, /min-height:\s*26px\s*;/);
});

test('BUG-17fbf1-R4-1: 悬浮写作舱「居底」模式始终抬离右下角 .tg-bottom-right-dock / .tg-footer 安全线，杜绝 1440×900 选卡提示与光点漫游重叠', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const podSrc = fs.readFileSync(new URL('../writing/FloatingEditorPod.tsx', import.meta.url), 'utf8');

  // 1) .floating-editor-pod--expanded.floating-editor-pod--dock-bottom 必须整体抬升至 bottom >= 54px（高于 bottom: 12px + 30px 的 .tg-bottom-right-dock）
  const bottomDockCss = extractDeclarationsForSelector(
    css,
    /^\.floating-editor-pod--expanded\.floating-editor-pod--dock-bottom$/,
  ).join('\n');
  const bottomMatch = bottomDockCss.match(/\bbottom\s*:\s*(\d+)px\s*;/);
  assert.ok(bottomMatch, 'expected explicit bottom px on .floating-editor-pod--expanded.floating-editor-pod--dock-bottom');
  assert.ok(
    Number(bottomMatch[1]) >= 54,
    `expected bottom dock clearance >= 54px above .tg-bottom-right-dock, got ${bottomMatch[1]}px`,
  );
  assert.match(
    bottomDockCss,
    /\bmax-height\s*:\s*calc\(\s*100%\s*-\s*120px\s*\)/,
    'expected bottom-docked pod to reserve top + bottom chrome clearance via max-height: calc(100% - 120px)',
  );

  // 2) FloatingEditorPod.tsx 的 safeInsets.bottom 计算必须计入 54px 居底抬升，防止 fitView 与拍板条贴顶
  assert.match(podSrc, /BOTTOM_DOCK_CLEARANCE\s*=\s*54/);
});

test('BUG-17fbf1-R4-2: 手动拖拽锁定坐标按 diaryId 与布局方向持久化到 localStorage，未再流式或打点即刷新仍保持锚定与整理计数', () => {
  const layoutRecord = thinkingLayout as Record<string, unknown>;
  assert.equal(
    typeof layoutRecord.readStoredPinnedPositionsByLayout,
    'function',
    'expected readStoredPinnedPositionsByLayout helper in layout.ts',
  );
  assert.equal(
    typeof layoutRecord.writeStoredPinnedPositionsByLayout,
    'function',
    'expected writeStoredPinnedPositionsByLayout helper in layout.ts',
  );
  assert.equal(
    typeof layoutRecord.clearStoredPinnedPositionsByLayout,
    'function',
    'expected clearStoredPinnedPositionsByLayout helper in layout.ts',
  );
  assert.equal(
    typeof layoutRecord.restorePinnedPositionsByLayout,
    'function',
    'expected restorePinnedPositionsByLayout helper in layout.ts',
  );

  const readStoredPinned = layoutRecord.readStoredPinnedPositionsByLayout as (
    scopeId: string | null | undefined,
  ) => thinkingLayout.PinnedPositionsByLayout | null;
  const writeStoredPinned = layoutRecord.writeStoredPinnedPositionsByLayout as (
    scopeId: string | null | undefined,
    byLayout: thinkingLayout.PinnedPositionsByLayout,
  ) => void;
  const clearStoredPinned = layoutRecord.clearStoredPinnedPositionsByLayout as (
    scopeId: string | null | undefined,
  ) => void;
  const restorePinned = layoutRecord.restorePinnedPositionsByLayout as (
    loadedGraph: ThinkingGraphState,
    extractedPins: PinnedPositionMap,
    stored: thinkingLayout.PinnedPositionsByLayout | null,
    ownerLayout: 'vertical' | 'horizontal' | 'radial',
  ) => thinkingLayout.PinnedPositionsByLayout;

  const store = new Map<string, string>();
  const prevWindow = (globalThis as { window?: unknown }).window;
  (globalThis as { window?: unknown }).window = {
    localStorage: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, val: string) => {
        store.set(key, val);
      },
      removeItem: (key: string) => {
        store.delete(key);
      },
    },
  };

  try {
    const scopeId = 'diary-2026-10-08';
    let byLayout = thinkingLayout.createEmptyPinnedPositionsByLayout();
    byLayout = thinkingLayout.setPinnedPositionInLayout(byLayout, 'vertical', 'n_root', {
      x: 45.5,
      y: 75.1,
    });
    byLayout = thinkingLayout.setPinnedPositionInLayout(byLayout, 'horizontal', 'n_child', {
      x: 310,
      y: 120,
    });
    writeStoredPinned(scopeId, byLayout);

    // 模拟刷新页面：服务端 active checkpoint 尚未包含本次拖拽后的 pinned 字段
    const reloadedGraph: ThinkingGraphState = {
      nodes: [
        makeNode('n_root', null, '核心议题'),
        makeNode('n_child', 'n_root', '子推演'),
      ],
      edges: [{ id: 'e1', from: 'n_root', to: 'n_child', relation: '展开' }],
    };

    const stored = readStoredPinned(scopeId);
    assert.ok(stored, 'expected stored pinned positions to survive reload');
    const restored = restorePinned(
      reloadedGraph,
      extractPinnedPositions(reloadedGraph),
      stored,
      'vertical',
    );
    assert.deepEqual(restored.vertical, { n_root: { x: 45.5, y: 75.1 } });
    assert.deepEqual(restored.horizontal, { n_child: { x: 310, y: 120 } });

    // 用户点击「整理」清空当前纵向布局并刷新，即使后端旧快照曾带 pinned 也不能复活
    const clearedVertical = thinkingLayout.clearPinsInLayout(restored, 'vertical');
    writeStoredPinned(scopeId, clearedVertical);
    const graphWithStaleBackendPin: ThinkingGraphState = {
      nodes: [
        { ...makeNode('n_root', null, '核心议题'), pinned: true, x: 45.5, y: 75.1 },
        makeNode('n_child', 'n_root', '子推演'),
      ],
      edges: [{ id: 'e1', from: 'n_root', to: 'n_child', relation: '展开' }],
    };
    const restoredAfterReset = restorePinned(
      graphWithStaleBackendPin,
      extractPinnedPositions(graphWithStaleBackendPin),
      readStoredPinned(scopeId),
      'vertical',
    );
    assert.deepEqual(restoredAfterReset.vertical, {});
    assert.deepEqual(restoredAfterReset.horizontal, { n_child: { x: 310, y: 120 } });

    // 回滚或清空画布后清除本地覆盖，退回读取目标检查点自身坐标
    clearStoredPinned(scopeId);
    assert.equal(readStoredPinned(scopeId), null);
    const restoredFromRollback = restorePinned(
      graphWithStaleBackendPin,
      extractPinnedPositions(graphWithStaleBackendPin),
      null,
      'vertical',
    );
    assert.deepEqual(restoredFromRollback.vertical, { n_root: { x: 45.5, y: 75.1 } });
  } finally {
    if (prevWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  }

  // 验证 useThinkingSession.ts 在 pinPosition / unlockPin / resetAllPins 中同步持久化坐标，且在回滚与清空时清理
  const sessionSrc = fs.readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  assert.match(sessionSrc, /writeStoredPinnedPositionsByLayout/);
  assert.match(sessionSrc, /readStoredPinnedPositionsByLayout/);
  assert.match(sessionSrc, /clearStoredPinnedPositionsByLayout/);
  assert.match(sessionSrc, /restorePinnedPositionsByLayout/);
  assert.match(
    sessionSrc,
    /const\s+pinPosition\s*=\s*useCallback\([\s\S]*?persistPinnedByLayout\(/,
  );
  assert.match(
    sessionSrc,
    /const\s+unlockPin\s*=\s*useCallback\([\s\S]*?persistPinnedByLayout\(/,
  );
  assert.match(
    sessionSrc,
    /const\s+resetAllPins\s*=\s*useCallback\([\s\S]*?persistPinnedByLayout\(/,
  );
});
