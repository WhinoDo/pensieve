import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';
import { resolveFocusTrapTarget } from '../../ui/focusTrap.ts';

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

function relativeLuminance(hex: string): number {
  const clean = hex.replace('#', '');
  const r = Number.parseInt(clean.slice(0, 2), 16) / 255;
  const g = Number.parseInt(clean.slice(2, 4), 16) / 255;
  const b = Number.parseInt(clean.slice(4, 6), 16) / 255;
  const toLinear = (c: number) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);
}

function contrastRatio(hexA: string, hexB: string): number {
  const l1 = relativeLuminance(hexA);
  const l2 = relativeLuminance(hexB);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function readToken(block: string, token: string): string {
  const match = block.match(new RegExp(`${token}\\s*:\\s*([^;]+);`));
  assert.ok(match, `missing CSS token ${token}`);
  return match[1]!.trim();
}

describe('BUG-oop3wb-R1-1: /atlas 路由直达与共享状态协调', () => {
  it('App.tsx 定义 /atlas 路由并挂载 KnowledgeAtlasModal，且不吞掉 /atlas 重定向到 /write', () => {
    const appTsx = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');
    assert.match(appTsx, /const\s+inAtlas\s*=\s*location\.pathname\s*===\s*'\/atlas'/);
    assert.match(appTsx, /<Route\s+path="\/atlas"/);
    assert.match(appTsx, /<KnowledgeAtlasModal\b/);
    assert.match(appTsx, /open=\{?inAtlas\}?/);
    // 关闭时应回到最近思考路由或 /write，跳转时不应先调 onClose 再 navigate 造成双跳
    assert.match(appTsx, /handleCloseAtlas/);
    assert.match(appTsx, /handleAtlasNavigate/);
  });

  it('DesktopWorkspace 与 WebRecordSwitcher 在 /atlas 路由下避免重复挂载双弹窗并在跳转时关闭本地弹窗', () => {
    const desktopTsx = fs.readFileSync(new URL('../../desktop/DesktopWorkspace.tsx', import.meta.url), 'utf8');
    const switcherTsx = fs.readFileSync(new URL('../writing/WebRecordSwitcher.tsx', import.meta.url), 'utf8');

    assert.match(desktopTsx, /location\.pathname\s*!==\s*'\/atlas'/);
    assert.match(desktopTsx, /onNavigateRoute=\{\(route\)\s*=>\s*\{\s*setAtlasOpen\(false\);/);
    assert.match(switcherTsx, /location\.pathname\s*!==\s*'\/atlas'/);
    assert.match(switcherTsx, /onNavigateRoute=\{\(route\)\s*=>\s*\{\s*setAtlasOpen\(false\);/);
  });
});

describe('BUG-oop3wb-R1-4: 知识谱系 SVG 节点不透明衬底、标签背景与可读对比度', () => {
  it('选中节点使用不透明填充色，禁止透明 rgba 导致连线透穿圆盘数字', () => {
    const css = fs.readFileSync(new URL('./knowledge-atlas.css', import.meta.url), 'utf8');
    const lightRoot = extractDeclarationsForSelector(css, /^\.ka-modal$/).join('\n');
    const darkRoot = extractDeclarationsForSelector(css, /^\[data-theme='dark'\]\s+\.ka-modal$/).join('\n');

    const lightHubFill = readToken(lightRoot, '--ka-hub-selected-bg');
    const darkHubFill = readToken(darkRoot, '--ka-hub-selected-bg');
    const lightDocFill = readToken(lightRoot, '--ka-doc-selected-bg');
    const darkDocFill = readToken(darkRoot, '--ka-doc-selected-bg');

    for (const color of [lightHubFill, darkHubFill, lightDocFill, darkDocFill]) {
      assert.match(color, /^#[0-9a-fA-F]{6}$/, `expected opaque hex color, got ${color}`);
    }

    const hubSelCss = extractDeclarationsForSelector(css, /^\.ka-hub-circle--selected$/).join('\n');
    const docSelCss = extractDeclarationsForSelector(css, /^\.ka-doc-pill--selected$/).join('\n');
    assert.match(hubSelCss, /fill:\s*var\(--ka-hub-selected-bg\);/);
    assert.match(docSelCss, /fill:\s*var\(--ka-doc-selected-bg\);/);
  });

  it('双主题非选中低频节点与文献标签对比度均 >= 4.5:1，且禁用 0.22/0.24 整体发虚透明', () => {
    const css = fs.readFileSync(new URL('./knowledge-atlas.css', import.meta.url), 'utf8');
    const modalTsx = fs.readFileSync(new URL('./KnowledgeAtlasModal.tsx', import.meta.url), 'utf8');

    const lightRoot = extractDeclarationsForSelector(css, /^\.ka-modal$/).join('\n');
    const darkRoot = extractDeclarationsForSelector(css, /^\[data-theme='dark'\]\s+\.ka-modal$/).join('\n');

    assert.ok(
      contrastRatio(readToken(lightRoot, '--ka-gold-text'), readToken(lightRoot, '--ka-caption-bg')) >= 4.5,
      'light gold caption text contrast must be >= 4.5',
    );
    assert.ok(
      contrastRatio(readToken(darkRoot, '--ka-gold-text'), readToken(darkRoot, '--ka-caption-bg')) >= 4.5,
      'dark gold caption text contrast must be >= 4.5',
    );
    assert.ok(
      contrastRatio(readToken(lightRoot, '--ka-muted'), readToken(lightRoot, '--ka-caption-bg')) >= 4.5,
      'light dimmed caption text contrast must be >= 4.5',
    );
    assert.ok(
      contrastRatio(readToken(darkRoot, '--ka-muted'), readToken(darkRoot, '--ka-caption-bg')) >= 4.5,
      'dark dimmed caption text contrast must be >= 4.5',
    );

    assert.doesNotMatch(modalTsx, /opacity=\{active\s*\?\s*1\s*:\s*0\.2[0-9]\}/);
    assert.match(modalTsx, /ka-node-group--dimmed/);
    assert.match(modalTsx, /ka-caption-bg/);
  });
});

describe('BUG-oop3wb-R1-8: 真空态文案引导、结论透镜与焦点陷阱', () => {
  it('resolveFocusTrapTarget 严格锁定 Tab 与 Shift+Tab 在弹窗边界内循环', () => {
    const first = { id: 'first' };
    const mid = { id: 'mid' };
    const last = { id: 'last' };
    const dialog = { id: 'dialog' };
    const list = [first, mid, last];

    assert.equal(resolveFocusTrapTarget(list, first, true, dialog), last);
    assert.equal(resolveFocusTrapTarget(list, last, false, dialog), first);
    assert.equal(resolveFocusTrapTarget(list, mid, true, dialog), null);
    assert.equal(resolveFocusTrapTarget(list, mid, false, dialog), null);
    assert.equal(resolveFocusTrapTarget(list, dialog, true, dialog), last);
    assert.equal(resolveFocusTrapTarget(list, dialog, false, dialog), first);
    assert.equal(resolveFocusTrapTarget(list, { id: 'outside' }, true, dialog), last);
    assert.equal(resolveFocusTrapTarget(list, { id: 'outside' }, false, dialog), first);
    assert.equal(resolveFocusTrapTarget([], first, true, dialog), dialog);
  });

  it('KnowledgeAtlasModal 具备结论透镜、真空态操作入口、平衡折行与 Tab 焦点陷阱接线', () => {
    const modalTsx = fs.readFileSync(new URL('./KnowledgeAtlasModal.tsx', import.meta.url), 'utf8');
    const css = fs.readFileSync(new URL('./knowledge-atlas.css', import.meta.url), 'utf8');

    assert.match(modalTsx, /data-testid="atlas-lens-conclusions"/);
    assert.match(modalTsx, /data-testid="atlas-empty-create-board-btn"/);
    assert.match(modalTsx, /data-testid="atlas-empty-open-inbox-btn"/);
    assert.match(modalTsx, /data-testid="atlas-empty-reset-filter-btn"/);
    assert.match(modalTsx, /尚未建立任何思考画板或引用文献/);
    assert.match(modalTsx, /resolveAtlasEmptyMode/);
    assert.match(modalTsx, /tabIndex=\{-1\}/);
    assert.match(modalTsx, /event\.key\s*===\s*'Tab'/);
    assert.match(modalTsx, /resolveFocusTrapTarget/);
    assert.match(modalTsx, /text-wrap|ka-empty-actions/);

    const emptyCss = extractDeclarationsForSelector(
      css,
      /^\.ka-empty-stage\s+strong,\s*\.ka-empty-stage\s+span$/,
    ).join('\n');
    assert.match(emptyCss, /text-wrap:\s*balance;/);
  });
});
