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
