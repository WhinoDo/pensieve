import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const boardIoMenuSrc = fs.readFileSync(
  new URL('./BoardIoMenu.tsx', import.meta.url),
  'utf8',
);

test('BUG-20a4e0-R3-8: export preview modal focuses on open, handles Escape globally, and restores focus to trigger', () => {
  const modalIdx = boardIoMenuSrc.indexOf('data-testid="board-export-preview-modal"');
  assert.ok(modalIdx >= 0, 'expected board-export-preview-modal element');
  const modalSnippet = boardIoMenuSrc.slice(Math.max(0, modalIdx - 250), modalIdx + 600);

  assert.match(
    modalSnippet,
    /ref=\{previewDialogRef\}/,
    'expected export preview modal to bind previewDialogRef for focus management',
  );
  assert.match(
    modalSnippet,
    /tabIndex=\{-1\}/,
    'expected export preview modal to set tabIndex={-1} so dialog can receive focus',
  );
  assert.match(
    boardIoMenuSrc,
    /const\s+dialog\s*=\s*previewDialogRef\.current;[\s\S]*?dialog\.focus\(/,
    'expected export preview modal to move focus inside dialog when opened',
  );
  assert.match(
    boardIoMenuSrc,
    /addEventListener\('keydown',\s*handlePreviewKeyDown/,
    'expected export preview modal to register a global Escape keydown listener',
  );
  assert.match(
    boardIoMenuSrc,
    /wasPreviewOpenRef\.current[\s\S]*?triggerBtnRef\.current\?\.focus\(/,
    'expected focus to return to trigger button when export preview modal closes',
  );
});

test('BUG-20a4e0-R3-8: IO menu popover focuses first enabled menuitem, supports arrow-key navigation, and restores focus on Escape', () => {
  assert.match(
    boardIoMenuSrc,
    /ref=\{triggerBtnRef\}/,
    'expected trigger button to bind triggerBtnRef for focus restoration',
  );
  assert.match(
    boardIoMenuSrc,
    /ref=\{popoverRef\}/,
    'expected menu popover to bind popoverRef for focus and keyboard navigation',
  );
  assert.match(
    boardIoMenuSrc,
    /querySelectorAll<HTMLButtonElement>\('\[role="menuitem"\]:not\(\[disabled\]\)'\)/,
    'expected menu popover to query enabled menuitem elements',
  );
  assert.match(
    boardIoMenuSrc,
    /ArrowDown[\s\S]*?ArrowUp/,
    'expected menu popover to handle ArrowDown and ArrowUp navigation',
  );
  assert.match(
    boardIoMenuSrc,
    /event\.key === 'Escape'[\s\S]*?event\.stopPropagation\(\)/,
    'expected Escape handling to stop propagation so parent shortcuts do not fire',
  );
  assert.match(
    boardIoMenuSrc,
    /restoreMenuFocusRef\.current[\s\S]*?triggerBtnRef\.current\?\.focus\(/,
    'expected menu close via Escape/action to restore focus without stealing pointer-down clicks',
  );
});

test('BUG-20a4e0-R3-9: include-candidates checkbox stays single-line horizontal and SVG theme buttons meet 24px minHeight', () => {
  const checkboxIdx = boardIoMenuSrc.indexOf('含候选/盲点');
  assert.ok(checkboxIdx >= 0, 'expected include-candidates label');
  const labelSnippet = boardIoMenuSrc.slice(Math.max(0, checkboxIdx - 700), checkboxIdx + 40);

  assert.match(labelSnippet, /display:\s*'inline-flex'/);
  assert.match(labelSnippet, /flexDirection:\s*'row'/);
  assert.match(labelSnippet, /whiteSpace:\s*'nowrap'/);
  assert.match(labelSnippet, /flexShrink:\s*0/);
  assert.match(labelSnippet, /width:\s*'auto'/);

  const svgThemeIdx = boardIoMenuSrc.indexOf('data-testid={`io-svg-theme-${modeKey}`}');
  assert.ok(svgThemeIdx >= 0, 'expected SVG theme button');
  const svgThemeSnippet = boardIoMenuSrc.slice(svgThemeIdx, svgThemeIdx + 650);
  const minHeightMatch = /minHeight:\s*(\d+)/.exec(svgThemeSnippet);
  assert.ok(minHeightMatch, 'expected explicit minHeight on SVG theme buttons');
  assert.ok(
    Number(minHeightMatch[1]) >= 24,
    `expected SVG theme button minHeight >= 24, got ${minHeightMatch[1]}`,
  );
});

test('WritePage handleExportBoardFormat rethrows export errors so BoardIoMenu shows localError instead of closing silently', () => {
  const writePageSrc = fs.readFileSync(
    new URL('../writing/WritePage.tsx', import.meta.url),
    'utf8',
  );
  const fnIdx = writePageSrc.indexOf('const handleExportBoardFormat = useCallback(');
  assert.ok(fnIdx >= 0, 'expected handleExportBoardFormat in WritePage.tsx');
  const nextFnIdx = writePageSrc.indexOf('const handlePreviewBoardExport =', fnIdx);
  assert.ok(nextFnIdx > fnIdx, 'expected handlePreviewBoardExport after handleExportBoardFormat');
  const fnSnippet = writePageSrc.slice(fnIdx, nextFnIdx);
  const catchMatch = /catch\s*\(err:\s*unknown\)\s*\{([\s\S]*?)\}\s*finally/.exec(fnSnippet);
  assert.ok(catchMatch, 'expected catch block in handleExportBoardFormat');
  assert.match(
    catchMatch[1]!,
    /\bthrow\b/,
    'expected handleExportBoardFormat catch block to rethrow so BoardIoMenu surfaces error',
  );
});

test('fullscreen top chrome elevates above floating editor pod and right rail when BoardIoMenu popover is open', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const match = css.match(
    /\.tg-pane--fullscreen\s+\.tg-top-chrome:has\([^)]*\.tg-io-popover[^)]*\)\s*\{([^}]*)\}/,
  );
  assert.ok(match, 'expected :has(.tg-io-popover) elevation rule on .tg-pane--fullscreen .tg-top-chrome');
  const zMatch = match[1]!.match(/\bz-index\s*:\s*(\d+)\s*;/);
  assert.ok(zMatch, 'expected numeric z-index on elevated .tg-top-chrome');
  const elevatedZ = Number(zMatch[1]);
  assert.ok(
    elevatedZ > 30 && elevatedZ < 43,
    `expected elevated top chrome z-index (${elevatedZ}) above stage foreground (20) & right rail (30) and below action wheel (43)`,
  );
});

test('WritePage handleImportBoardFile & McpThinkingApp IO handlers rethrow errors for BoardIoMenu localError', () => {
  const writePageSrc = fs.readFileSync(
    new URL('../writing/WritePage.tsx', import.meta.url),
    'utf8',
  );
  const impIdx = writePageSrc.indexOf('const handleImportBoardFile = useCallback(');
  const nextIdx = writePageSrc.indexOf('const materializeGraphWithPinnedPositions =', impIdx);
  assert.ok(impIdx >= 0 && nextIdx > impIdx);
  const impSnippet = writePageSrc.slice(impIdx, nextIdx);
  const impCatch = /catch\s*\(err:\s*unknown\)\s*\{([\s\S]*?)\}\s*finally/.exec(impSnippet);
  assert.ok(impCatch && /\bthrow\b/.test(impCatch[1]!), 'handleImportBoardFile must rethrow on failure');

  // residualProtectedInfo requires hadNonEmptyProse so imported empty-body boards never show false empty-draft banner
  const resIdx = writePageSrc.indexOf('const residualProtectedInfo = useMemo(');
  assert.ok(resIdx >= 0);
  const resSnippet = writePageSrc.slice(resIdx, resIdx + 420);
  assert.match(resSnippet, /!hadNonEmptyProse/, 'residualProtectedInfo must guard on hadNonEmptyProse');

  const mcpSrc = fs.readFileSync(
    new URL('../../mcp-app/McpThinkingApp.tsx', import.meta.url),
    'utf8',
  );
  const mcpImpIdx = mcpSrc.indexOf('const handleImportFile = useCallback(');
  const mcpExpIdx = mcpSrc.indexOf('const handleExportFormat = useCallback(', mcpImpIdx);
  const mcpPrevIdx = mcpSrc.indexOf('const handlePreviewExportFormat = useCallback(', mcpExpIdx);
  assert.ok(mcpImpIdx >= 0 && mcpExpIdx > mcpImpIdx && mcpPrevIdx > mcpExpIdx);
  assert.match(mcpSrc.slice(mcpImpIdx, mcpExpIdx), /\bthrow\b/, 'MCP handleImportFile must rethrow');
  assert.match(mcpSrc.slice(mcpExpIdx, mcpPrevIdx), /\bthrow\b/, 'MCP handleExportFormat must rethrow');
});

test('BoardIoMenu guards candidate-only boards and prevents wide SVG preview left-clipping', () => {
  assert.match(boardIoMenuSrc, /hasCommittedNodes\?:\s*boolean/);
  assert.match(boardIoMenuSrc, /data-testid="io-candidates-only-hint"/);
  const svgCanvasIdx = boardIoMenuSrc.indexOf('data-testid="export-preview-svg-canvas"');
  assert.ok(svgCanvasIdx >= 0);
  const svgCanvasSnippet = boardIoMenuSrc.slice(svgCanvasIdx, svgCanvasIdx + 320);
  assert.match(svgCanvasSnippet, /width:\s*'max-content'/);
  assert.match(svgCanvasSnippet, /minWidth:\s*'100%'/);
});
