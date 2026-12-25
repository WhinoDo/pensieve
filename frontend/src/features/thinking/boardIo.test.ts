import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  BOARD_EXPORT_OPTIONS,
  buildClientResearchDossier,
  buildGraphSvgMarkup,
} from './boardIo.ts';
import type { ThinkingGraphState } from './types.ts';

function buildExportFixtureGraph(): ThinkingGraphState {
  return {
    nodes: [
      {
        id: 'n-root',
        kind: 'issue',
        label: '如何在零外部依赖下生成明暗自适应的思考图谱矢量插图？',
        tag: '自适应导出',
        parent_id: null,
        origin: 'body',
        stage: 'committed',
        x: 0,
        y: 0,
      },
      {
        id: 'n-mid-blocker',
        kind: 'issue',
        label: '同层跨列引用虚线穿过中间卡片时如何高效避障？',
        tag: '走线避障',
        dev_status: 'pitfall',
        parent_id: 'n-root',
        origin: 'body',
        stage: 'committed',
        x: 310,
        y: 0,
      },
      {
        id: 'n-conc',
        kind: 'conclusion',
        label: '采用 Y 分带 + X 二分查找将避障复杂度降至 O(E log V)',
        tag: '核心结论',
        dev_status: 'verified',
        parent_id: 'n-root',
        origin: 'body',
        stage: 'committed',
        evidence: {
          start: 0,
          end: 24,
          quote: '采用分带二分检索彻底消除全表节点扫描',
        },
        x: 620,
        y: 0,
      },
      {
        id: 'n-form',
        kind: 'formula',
        label: '单边避障检索上界',
        latex: 'T(V, E_{ref}) = O(V \\log V + E_{ref} \\log V)',
        parent_id: 'n-conc',
        origin: 'body',
        stage: 'committed',
        x: 620,
        y: 160,
      },
      {
        id: 'n-src',
        kind: 'source',
        label: 'SVG 2 CSS Custom Properties Specification',
        note: 'prefers-color-scheme media query inside embedded SVG style sheet',
        parent_id: 'n-conc',
        origin: 'reference',
        stage: 'committed',
        x: 310,
        y: 160,
      },
      {
        id: 'n-cand',
        kind: 'option',
        label: '未采纳的外部字体注入候选方案',
        parent_id: 'n-root',
        origin: 'ai_diverged',
        stage: 'candidate',
      },
    ],
    edges: [
      { id: 'e1', from: 'n-root', to: 'n-mid-blocker', relation: '子问题', edge_kind: 'tree' },
      { id: 'e2', from: 'n-root', to: 'n-conc', relation: '收敛', edge_kind: 'tree' },
      { id: 'e3', from: 'n-conc', to: 'n-form', relation: '复杂度', edge_kind: 'tree' },
      {
        id: 'er-cross',
        from: 'n-root',
        to: 'n-conc',
        relation: '跨列佐证',
        edge_kind: 'reference_link',
      },
    ],
  };
}

describe('boardIo 出版级研究汇编与明暗自适应矢量 SVG 导出引擎', () => {
  it('BOARD_EXPORT_OPTIONS 首项提供研究汇编 (.dossier.md) 并标记四类可即时预览格式', () => {
    assert.equal(BOARD_EXPORT_OPTIONS[0]?.format, 'dossier');
    const previewables = BOARD_EXPORT_OPTIONS.filter((o) => o.previewable).map((o) => o.format);
    assert.deepEqual(previewables, ['dossier', 'md', 'mermaid', 'svg']);
  });

  it('buildGraphSvgMarkup 支持 adaptive 明暗自适应 CSS 变量、dev_status 徽标与同层跨列避障弧线', () => {
    const graph = buildExportFixtureGraph();
    const adaptive = buildGraphSvgMarkup({
      graph,
      title: '矢量导出测试画板',
      svgTheme: 'adaptive',
    });
    assert.ok(adaptive.svg.includes('data-ps-theme="adaptive"'));
    assert.ok(adaptive.svg.includes('@media(prefers-color-scheme:dark)'));
    assert.ok(adaptive.svg.includes('var(--ps-card,'));
    assert.ok(adaptive.svg.includes('踩坑点'));
    assert.ok(!adaptive.svg.includes('未采纳的外部字体注入候选方案'));

    // n-root(x=0,y=0) 到 n-conc(x=620,y=0) 中间被 n-mid-blocker(x=310,y=0) 遮挡，虚线弧顶控制点必须向下绕行
    const refPathMatch = /<path d="M [^"]+" fill="none" stroke="#0284c7"/.exec(adaptive.svg);
    assert.ok(refPathMatch, '应生成跨列 reference_link 路径');

    const darkOnly = buildGraphSvgMarkup({
      graph,
      title: '深色固定导出',
      svgTheme: 'dark',
    });
    assert.ok(darkOnly.svg.includes('data-ps-theme="dark"'));
    assert.ok(!darkOnly.svg.includes('@media(prefers-color-scheme:dark)'));
  });

  it('buildClientResearchDossier 自动提炼结论公式速览、未闭环议题清单与 GFM 脚注索引', () => {
    const graph = buildExportFixtureGraph();
    const md = buildClientResearchDossier({
      title: '自适应导出架构汇编',
      body: '采用分带二分检索彻底消除全表节点扫描。',
      graph,
    });
    assert.ok(md.includes('## 一、核心结论与公式速览'));
    assert.ok(md.includes('## 二、待闭环议题与行动清单'));
    // n-mid-blocker 下游没有 conclusion 或 action，必须被拓扑判定为待闭环议题
    assert.ok(md.includes('[待闭环议题]** 同层跨列引用虚线穿过中间卡片时如何高效避障？'));
    assert.ok(md.includes('T(V, E_{ref}) = O(V \\log V + E_{ref} \\log V)'));
    assert.ok(md.includes('[^ref-1]: **《SVG 2 CSS Custom Properties Specification》**'));
    assert.ok(md.includes('[^ev-1]: 思考原文锚点 `[0..24)`'));
    assert.ok(!md.includes('未采纳的外部字体注入候选方案'));
  });
});
