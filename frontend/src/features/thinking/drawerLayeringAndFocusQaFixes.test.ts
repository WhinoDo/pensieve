import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';
import {
  pickRestorableFocusTarget,
  resolveRightRailReservePx,
} from '../../ui/focusTrap.ts';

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

function readZIndex(css: string, selectorRegex: RegExp): number {
  const body = extractDeclarationsForSelector(css, selectorRegex).join('\n');
  const match = body.match(/\bz-index\s*:\s*(\d+)\s*;/);
  assert.ok(match, `expected numeric z-index for ${selectorRegex}`);
  return Number.parseInt(match[1]!, 10);
}

describe('BUG-oop3wb-R1-2: ReferenceReaderDrawer / CardQaPanel / FloatingEditorPod 层叠与分栏避让', () => {
  it('resolveRightRailReservePx 在 1440px 与 1024px 下留足 16px 边距与 16px 间距', () => {
    // 仅开 CardQaPanel (368px): 16 + 368 + 16 = 400px，1024px 可用左区 608px，1440px 可用 1024px
    assert.equal(resolveRightRailReservePx({ hasReader: false, stageWidth: 1440 }), 400);
    assert.equal(resolveRightRailReservePx({ hasReader: false, stageWidth: 1024 }), 400);

    // 打开 ReferenceReaderDrawer (clamp(340, 38vw, 440)):
    // 1440px -> 440px rail -> reserve 472px (留 952px 给左侧)
    // 1024px -> Math.round(389.12) = 389px rail -> reserve 421px (留 587px 给左侧)
    assert.equal(resolveRightRailReservePx({ hasReader: true, stageWidth: 1440 }), 472);
    assert.equal(resolveRightRailReservePx({ hasReader: true, stageWidth: 1024 }), 421);

    // 若传入实测 railWidth，严格按 railWidth + 32 计算
    assert.equal(
      resolveRightRailReservePx({ hasReader: true, stageWidth: 1024, measuredRailWidth: 380 }),
      412,
    );
  });

  it('右侧助手轨道 z-index 高于悬浮写作舱与判断停靠舱，且低于模态与缩放浮层', () => {
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
    const railZ = readZIndex(css, /^\.tg-right-assistant-rail$/);
    const podStageZ = readZIndex(css, /^\.thinking-stage-foreground$/);
    const podZ = readZIndex(css, /^\.floating-editor-pod$/);
    const judgmentZ = readZIndex(css, /^\.floating-judgment-dock$/);
    const zoomPopoverOpenZ = readZIndex(
      css,
      /\.tg-bottom-right-dock\.is-zoom-open/,
    );

    assert.ok(railZ > podStageZ, `rail z-index (${railZ}) must exceed stage foreground (${podStageZ})`);
    assert.ok(railZ > podZ, `rail z-index (${railZ}) must exceed floating pod (${podZ})`);
    assert.ok(railZ > judgmentZ, `rail z-index (${railZ}) must exceed judgment dock (${judgmentZ})`);
    assert.ok(
      railZ < zoomPopoverOpenZ,
      `rail z-index (${railZ}) must stay below expanded zoom popover (${zoomPopoverOpenZ})`,
    );
  });

  it('ReferenceReaderDrawer 停靠于右侧助手轨道内（不再 position: fixed z-index: 48 盖住顶栏和提问舱）', () => {
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
    const readerCss = extractDeclarationsForSelector(css, /^\.tg-ref-reader-drawer$/).join('\n');

    assert.match(readerCss, /\bposition\s*:\s*relative\s*;/);
    assert.doesNotMatch(readerCss, /\bposition\s*:\s*fixed\s*;/);
    assert.doesNotMatch(readerCss, /\bz-index\s*:\s*48\s*;/);
    assert.match(readerCss, /\bflex\s*:\s*1\s+1\s+0\s*;/);
    assert.match(readerCss, /\bmin-height\s*:\s*0\s*;/);
    assert.match(readerCss, /\bwidth\s*:\s*100%\s*;/);

    const hasReaderCss = extractDeclarationsForSelector(
      css,
      /^\.tg-right-assistant-rail\.has-reader$/,
    ).join('\n');
    assert.match(hasReaderCss, /clamp\(\s*340px\s*,\s*38vw\s*,\s*440px\s*\)/);

    const hiddenRailCss = extractDeclarationsForSelector(
      css,
      /\.tg-ref-reader-drawer\[hidden\][\s\S]*\.tg-qa-panel\[hidden\]/,
    ).join('\n');
    assert.match(hiddenRailCss, /\bdisplay\s*:\s*none\s*;/);
  });

  it('打开右侧抽屉或提问舱时底置悬浮写作舱避让 --tg-right-rail-reserve，且拖拽不叠加 -50% 偏移', () => {
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
    const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
    const podTsx = fs.readFileSync(new URL('../writing/FloatingEditorPod.tsx', import.meta.url), 'utf8');

    const dockedPodCss = extractDeclarationsForSelector(
      css,
      /^\.thinking-stage--has-right-rail\s+\.floating-editor-pod--expanded\.floating-editor-pod--dock-bottom$/,
    ).join('\n');
    assert.match(dockedPodCss, /\bleft\s*:\s*16px\s*;/);
    assert.match(dockedPodCss, /\bright\s*:\s*var\(--tg-right-rail-reserve/);
    assert.match(dockedPodCss, /\btransform\s*:\s*none\s*;/);
    assert.match(dockedPodCss, /--tg-right-rail-reserve/);

    assert.match(writePage, /thinking-stage--has-right-rail/);
    assert.match(writePage, /--tg-right-rail-reserve/);
    assert.match(writePage, /rightRailActive=\{hasRightRail\}/);
    assert.match(writePage, /tg-right-rail-tabs/);
    assert.match(writePage, /<ReferenceReaderDrawer[\s\S]*?returnFocusRef=/);
    assert.match(podTsx, /rightRailActive\??:\s*boolean/);
    assert.match(podTsx, /effectiveDock\s*===\s*'bottom'\s*&&\s*!rightRailActive/);
  });

  it('WritePage 将 ReferenceReaderDrawer 置于 .tg-right-assistant-rail 容器内以共享实测 railTopPx 与分栏/切换栏', () => {
    const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
    const railStart = writePage.indexOf('className={`tg-right-assistant-rail');
    assert.ok(railStart > 0, 'missing .tg-right-assistant-rail in WritePage.tsx');
    const railSlice = writePage.slice(railStart, writePage.indexOf('<div className="thinking-stage-foreground">'));
    assert.match(railSlice, /<ReferenceReaderDrawer\b/);
    assert.match(railSlice, /<CardQaPanel\b/);
    assert.match(railSlice, /<ThinkingTourHud\b/);
    assert.match(railSlice, /tg-right-rail-tabs/);
  });
});

describe('BUG-oop3wb-R1-3: 双抽屉 Escape 视觉栈顶顺序与弹窗/抽屉焦点恢复', () => {
  it('pickRestorableFocusTarget 忽略 BODY/HTML/断链/隐藏节点，并支持回退触发元素', () => {
    const body = { tagName: 'BODY', isConnected: true };
    const html = { tagName: 'HTML', isConnected: true };
    const disconnected = {
      tagName: 'BUTTON',
      isConnected: false,
      closest: () => null,
      getClientRects: () => [{ width: 40, height: 24 }],
    };
    const hidden = {
      tagName: 'BUTTON',
      isConnected: true,
      closest: (sel: string) => (sel === '[hidden]' ? {} : null),
      getClientRects: () => [{ width: 40, height: 24 }],
    };
    const zeroRect = {
      tagName: 'BUTTON',
      isConnected: true,
      closest: () => null,
      getClientRects: () => [],
    };
    const visibleBtn = {
      tagName: 'BUTTON',
      isConnected: true,
      closest: () => null,
      getClientRects: () => [{ width: 40, height: 24 }],
    };

    const opts = { body, documentElement: html };
    assert.equal(pickRestorableFocusTarget(body, visibleBtn, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(html, visibleBtn, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(disconnected, visibleBtn, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(hidden, visibleBtn, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(zeroRect, visibleBtn, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(visibleBtn, disconnected, opts), visibleBtn);
    assert.equal(pickRestorableFocusTarget(body, disconnected, opts), null);
  });

  it('CardQaPanel 输入框不绕过 useEscapeLayer 强关自身，且具备焦点保存与恢复', () => {
    const qaTsx = fs.readFileSync(new URL('./CardQaPanel.tsx', import.meta.url), 'utf8');
    const textareaMatch = qaTsx.match(/<textarea[\s\S]*?\/>/);
    assert.ok(textareaMatch, 'missing textarea in CardQaPanel.tsx');
    assert.doesNotMatch(
      textareaMatch[0]!,
      /e\.key\s*===\s*'Escape'[\s\S]{0,120}onClose\(\)/,
      'CardQaPanel textarea must not bypass useEscapeLayer by calling onClose() on Escape',
    );
    assert.match(qaTsx, /escapeActive\??:\s*boolean/);
    assert.match(qaTsx, /useEscapeLayer\(escapeActive\s*\?\?\s*\(isOpen\s*&&\s*active\),\s*onClose\)/);
    assert.match(qaTsx, /returnFocusRef/);
    assert.match(qaTsx, /restoreFocusTarget/);
    assert.match(qaTsx, /hidden=\{!active\}/);
  });

  it('ReferenceReaderDrawer 接管初始焦点、支持 escapeActive 与关闭后焦点恢复', () => {
    const readerTsx = fs.readFileSync(new URL('./ReferenceReaderDrawer.tsx', import.meta.url), 'utf8');
    assert.match(readerTsx, /escapeActive\??:\s*boolean/);
    assert.match(readerTsx, /useEscapeLayer\(escapeActive\s*\?\?\s*\(isOpen\s*&&\s*active\),\s*onClose\)/);
    assert.match(readerTsx, /returnFocusRef/);
    assert.match(readerTsx, /restoreFocusTarget/);
    assert.match(readerTsx, /tabIndex=\{-1\}/);
    assert.match(readerTsx, /hidden=\{!active\}/);
    assert.match(readerTsx, /closeBtnRef/);
  });

  it('WritePage 按当前栈顶/激活标签声明式分配 escapeActive 并同步捕获触发焦点', () => {
    const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
    assert.match(writePage, /readerReturnFocusRef/);
    assert.match(writePage, /qaReturnFocusRef/);
    assert.match(writePage, /escapeActive=\{readerEscapeActive\}/);
    assert.match(writePage, /escapeActive=\{qaEscapeActive\}/);
    assert.match(writePage, /escapeActive=\{tourEscapeActive\}/);
  });

  it('KnowledgeAtlasModal、WebRecordSwitcher、DesktopWorkspace 均接线触发按钮 returnFocusRef 且忽略 BODY', () => {
    const modalTsx = fs.readFileSync(new URL('./KnowledgeAtlasModal.tsx', import.meta.url), 'utf8');
    const switcherTsx = fs.readFileSync(new URL('../writing/WebRecordSwitcher.tsx', import.meta.url), 'utf8');
    const desktopTsx = fs.readFileSync(new URL('../../desktop/DesktopWorkspace.tsx', import.meta.url), 'utf8');

    assert.match(modalTsx, /returnFocusRef/);
    assert.match(modalTsx, /restoreFocusTarget/);
    assert.match(modalTsx, /desktop-open-atlas-btn/);
    assert.match(modalTsx, /web-open-atlas-btn/);
    assert.match(switcherTsx, /atlasTriggerRef/);
    assert.match(switcherTsx, /returnFocusRef=\{atlasTriggerRef\}/);
    assert.match(desktopTsx, /atlasTriggerRef/);
    assert.match(desktopTsx, /returnFocusRef=\{atlasTriggerRef\}/);
  });

  it('SideDrawer 与 InboxPage 在点击列表项/预览项时记录原触发按钮，关闭抽屉后准确还焦', () => {
    const motionTsx = fs.readFileSync(new URL('../../ui/motion.tsx', import.meta.url), 'utf8');
    const inboxTsx = fs.readFileSync(new URL('../imports/InboxPage.tsx', import.meta.url), 'utf8');

    assert.match(motionTsx, /returnFocusRef\??:\s*RefObject<HTMLElement \| null>/);
    assert.match(motionTsx, /restoreFocusTarget/);
    assert.match(motionTsx, /cancelAnimationFrame\(raf\)/);

    assert.match(inboxTsx, /originalTriggerRef/);
    assert.match(inboxTsx, /batchesTriggerRef/);
    assert.match(inboxTsx, /showOriginal\(item,\s*e\.currentTarget\)/);
    assert.match(inboxTsx, /returnFocusRef=\{originalTriggerRef\}/);
    assert.match(inboxTsx, /returnFocusRef=\{batchesTriggerRef\}/);
  });
});
