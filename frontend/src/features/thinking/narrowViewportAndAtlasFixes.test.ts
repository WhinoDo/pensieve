import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';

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

describe('BUG-oop3wb-R1-11: 窄视口阅读抽屉大纲收敛、CardQaPanel 热区、谱系右侧栏紧凑分组与悬浮舱溢出修复', () => {
  it('ReferenceReaderDrawer 文献标签与目录胶囊收敛为单行横向滚动并覆盖全局 button 44px 膨胀', () => {
    const readerTsx = fs.readFileSync(new URL('./ReferenceReaderDrawer.tsx', import.meta.url), 'utf8');
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
    const workspaceCss = fs.readFileSync(new URL('../../ui/workspace.css', import.meta.url), 'utf8');

    assert.match(readerTsx, /tg-ref-outline-strip--tabs/);
    assert.match(readerTsx, /tg-ref-outline-strip--nav/);

    const navStripCss = extractDeclarationsForSelector(
      css,
      /\.tg-ref-outline-strip--nav/,
    ).join('\n');
    assert.match(navStripCss, /\bflex-wrap\s*:\s*nowrap\s*;/);
    assert.match(navStripCss, /\boverflow-x\s*:\s*auto\s*;/);

    const tabsStripCss = extractDeclarationsForSelector(
      css,
      /\.tg-ref-outline-strip--tabs/,
    ).join('\n');
    assert.match(tabsStripCss, /\bflex-wrap\s*:\s*nowrap\s*;/);
    assert.match(tabsStripCss, /\boverflow-x\s*:\s*auto\s*;/);

    const chipBtnCss = extractDeclarationsForSelector(
      css,
      /^button\.tg-ref-outline-chip$/,
    ).join('\n');
    const chipMinH = chipBtnCss.match(/\bmin-height\s*:\s*(\d+(?:\.\d+)?)px\s*;/);
    assert.ok(chipMinH, 'expected explicit min-height on button.tg-ref-outline-chip to override global 44px rule');
    const minHVal = Number(chipMinH[1]);
    assert.ok(
      minHVal >= 24 && minHVal <= 30,
      `expected compact outline chip min-height in [24, 30]px, got ${minHVal}px`,
    );
    assert.match(chipBtnCss, /\bmin-width\s*:\s*0\s*;/);

    const toolbarCss = extractDeclarationsForSelector(
      workspaceCss,
      /^\.ps-doc-reader-toolbar$/,
    ).join('\n');
    assert.match(toolbarCss, /\bflex-wrap\s*:\s*nowrap\s*;/);

    const searchCss = extractDeclarationsForSelector(
      workspaceCss,
      /^\.ps-doc-reader-search$/,
    ).join('\n');
    assert.match(searchCss, /\bmin-width\s*:\s*0\s*;/);
    assert.match(searchCss, /\bheight\s*:\s*28px\s*;/);
  });

  it('CardQaPanel 「定位」与「清空」按钮热区高度 >= 24px', () => {
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
    const locateCss = extractDeclarationsForSelector(
      css,
      /\.tg-qa-locate-btn/,
    ).join('\n');
    const minH = locateCss.match(/\bmin-height\s*:\s*(\d+(?:\.\d+)?)px\s*;/);
    assert.ok(minH, 'expected explicit min-height on .tg-qa-locate-btn');
    assert.ok(
      Number(minH[1]) >= 24,
      `expected .tg-qa-locate-btn min-height >= 24px, got ${minH[1]}px`,
    );
  });

  it('KnowledgeAtlasModal 右侧概念标签紧凑折叠展示，且引用对照表按画板分组渲染', () => {
    const modalTsx = fs.readFileSync(new URL('./KnowledgeAtlasModal.tsx', import.meta.url), 'utf8');
    const atlasCss = fs.readFileSync(new URL('./knowledge-atlas.css', import.meta.url), 'utf8');

    const pillCss = extractDeclarationsForSelector(atlasCss, /^\.ka-concept-pill$/).join('\n');
    const pillMinH = pillCss.match(/\bmin-height\s*:\s*(\d+(?:\.\d+)?)px\s*;/);
    assert.ok(pillMinH, 'expected explicit min-height on .ka-concept-pill to override global 44px rule');
    const minHVal = Number(pillMinH[1]);
    assert.ok(
      minHVal >= 24 && minHVal <= 28,
      `expected compact .ka-concept-pill min-height in [24, 28]px, got ${minHVal}px`,
    );
    assert.match(pillCss, /\bmin-width\s*:\s*0\s*;/);

    const lensCss = extractDeclarationsForSelector(atlasCss, /^\.ka-lens-btn$/).join('\n');
    const lensMinH = lensCss.match(/\bmin-height\s*:\s*(\d+(?:\.\d+)?)px\s*;/);
    assert.ok(lensMinH && Number(lensMinH[1]) >= 24 && Number(lensMinH[1]) <= 34, 'expected compact .ka-lens-btn min-height');

    const miniLinkCss = extractDeclarationsForSelector(atlasCss, /^\.ka-mini-link-btn$/).join('\n');
    const miniMinH = miniLinkCss.match(/\bmin-height\s*:\s*(\d+(?:\.\d+)?)px\s*;/);
    assert.ok(miniMinH && Number(miniMinH[1]) >= 24, 'expected .ka-mini-link-btn min-height >= 24px');

    assert.match(modalTsx, /DEFAULT_VISIBLE_CONCEPTS\s*=\s*6/);
    assert.match(modalTsx, /showAllConcepts/);
    assert.match(modalTsx, /ka-concept-pill--toggle/);
    assert.match(modalTsx, /groupAtlasDocCitationsByHub/);
    assert.match(modalTsx, /ka-citation-sublist/);
    assert.match(modalTsx, /atlas-doc-citation-jump-\$\{/);
  });

  it('FloatingEditorPod 隐藏球裁切溢出气泡并限制标题输入框与提示气泡宽度，消除 scrollWidth > clientWidth', () => {
    const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

    const hiddenOrbCss = extractDeclarationsForSelector(
      css,
      /\.floating-pod-orb\.is-orb-hidden$/,
    ).join('\n');
    assert.match(hiddenOrbCss, /\bwidth\s*:\s*0\s*;/);
    assert.match(hiddenOrbCss, /\bheight\s*:\s*0\s*;/);
    assert.match(hiddenOrbCss, /\bmin-width\s*:\s*0\s*;/);
    assert.match(hiddenOrbCss, /\bmin-height\s*:\s*0\s*;/);
    assert.match(hiddenOrbCss, /\boverflow\s*:\s*hidden\s*;/);

    const tooltipCss = extractDeclarationsForSelector(
      css,
      /^\.floating-pod-orb-tooltip$/,
    ).join('\n');
    assert.match(tooltipCss, /\bmax-width\s*:/);
    assert.match(tooltipCss, /\boverflow\s*:\s*hidden\s*;/);

    const pillDateCss = extractDeclarationsForSelector(
      css,
      /^\.floating-pod-pill-date$/,
    ).join('\n');
    assert.match(pillDateCss, /\bmax-width\s*:/);
    assert.match(pillDateCss, /\btext-overflow\s*:\s*ellipsis\s*;/);
    assert.match(pillDateCss, /\boverflow\s*:\s*hidden\s*;/);

    const boardTitleCss = extractDeclarationsForSelector(
      css,
      /^\.floating-pod-board-title$/,
    ).join('\n');
    assert.match(boardTitleCss, /\boverflow\s*:\s*hidden\s*;/);
    assert.match(boardTitleCss, /\btext-overflow\s*:\s*ellipsis\s*;/);
  });
});
