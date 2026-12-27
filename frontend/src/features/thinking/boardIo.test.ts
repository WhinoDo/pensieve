import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  BOARD_EXPORT_OPTIONS,
  buildClientResearchDossier,
  buildGraphSvgMarkup,
  formatSvgBadge,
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

  it('buildClientResearchDossier 将带公式结论的 LaTeX 紧跟自身结论并排除空公式卡', () => {
    const graph: ThinkingGraphState = {
      nodes: [
        {
          id: 'c1',
          kind: 'conclusion',
          label: '结论 A（含公式）',
          latex: 'E=mc^2',
          parent_id: null,
          origin: 'node_input',
          stage: 'committed',
        },
        {
          id: 'c2',
          kind: 'conclusion',
          label: '结论 B（无公式）',
          parent_id: null,
          origin: 'node_input',
          stage: 'committed',
        },
        {
          id: 'f-empty',
          kind: 'formula',
          label: '空公式占位卡',
          latex: '',
          parent_id: 'c1',
          origin: 'node_input',
          stage: 'committed',
        },
        {
          id: 'f-blank',
          kind: 'formula',
          label: '纯美元壳占位卡',
          latex: '$$   $$',
          parent_id: 'c1',
          origin: 'node_input',
          stage: 'committed',
        },
        {
          id: 'f-valid',
          kind: 'formula',
          label: '有效推导公式',
          latex: 'T_{p99} \\le \\tau',
          parent_id: 'c1',
          origin: 'node_input',
          stage: 'committed',
        },
      ],
      edges: [],
    };
    const md = buildClientResearchDossier({
      title: '结论公式归属回归',
      graph,
    });
    assert.ok(md.includes('公式推导 **2** 处'), md);
    const idxA = md.indexOf('结论 A（含公式）');
    const idxLatexA = md.indexOf('E=mc^2');
    const idxB = md.indexOf('结论 B（无公式）');
    assert.ok(idxA >= 0 && idxLatexA > idxA && idxLatexA < idxB, md);

    const sec1 = md.split('## 一、核心结论与公式速览')[1]?.split('## 三、')[0] ?? '';
    assert.ok(!sec1.includes('空公式占位卡'), sec1);
    assert.ok(!sec1.includes('纯美元壳占位卡'), sec1);
    assert.ok(sec1.includes('有效推导公式'), sec1);
  });

  it('BUG-20a4e0-R3-10: buildGraphSvgMarkup 为复合 Emoji + 12 字标签留足内边距并为单行公式/标题截断加省略号', () => {
    const graph: ThinkingGraphState = {
      nodes: [
        {
          id: 'n4',
          kind: 'conclusion',
          tag: '核心架构拍板结论十二字满',
          icon: '👩🏽‍🔬',
          dev_status: 'verified',
          label: '[0, 1] 双层缓存收敛结论与跨区域一致性边界校验',
          latex: '\\frac{\\partial L}{\\partial w} = 2(y - \\hat{y}) < \\epsilon',
          parent_id: null,
          origin: 'node_input',
          stage: 'committed',
          x: 0,
          y: 0,
        },
        {
          id: 'n5',
          kind: 'formula',
          tag: '尾延迟分位数数学推导式',
          label: '尾延迟分位数推导',
          latex: 'T_{p99} = \\frac{\\sum_{i=1}^{n} x_i}{n}',
          parent_id: 'n4',
          origin: 'node_input',
          stage: 'committed',
          x: 310,
          y: 0,
        },
        {
          id: 'n-long-tag',
          kind: 'fact',
          tag: '超长脏标签一二三四五六七八九十甲乙丙丁戊己庚辛',
          icon: '👩🏽‍🔬',
          dev_status: 'pitfall',
          label: '超长徽标截断边界测试',
          parent_id: 'n4',
          origin: 'node_input',
          stage: 'committed',
          x: 620,
          y: 0,
        },
        {
          id: 'n4-no-dev',
          kind: 'conclusion',
          tag: '核心架构拍板结论十二字满',
          icon: '👩🏽‍🔬',
          label: '无状态徽标时完整显示十二字标签',
          parent_id: 'n4',
          origin: 'node_input',
          stage: 'committed',
          x: 930,
          y: 0,
        },
      ],
      edges: [],
    };
    const { svg } = buildGraphSvgMarkup({ graph, title: 'SVG 胶囊与公式截断回归' });

    // 1) CARD_WIDTH=248 且右侧存在 dev_status 时，超宽徽标安全截断并保留完整复合 Emoji 与 >= 10px 留白，不撞右侧状态徽标
    const n4WithDevMatch =
      /<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="18" rx="9"[^>]*\/><text[^>]*>(👩🏽‍🔬 核心架构拍板结论[^<]*)<\/text>/.exec(
        svg,
      );
    assert.ok(n4WithDevMatch, `未找到 n4 徽标胶囊：${svg}`);
    const n4WithDevW = Number(n4WithDevMatch[1]);
    assert.ok(n4WithDevMatch[2]?.endsWith('…'), `带状态徽标且宽度受限时应加省略号：${n4WithDevMatch[2]}`);
    assert.ok(14 + n4WithDevW <= 248 - 12 - 48, `n4 徽标可能与 dev_status 撞边：${n4WithDevW}px`);

    // 2) 无 dev_status 时完整保留 12 字标签 + 复合 Emoji，胶囊宽度 >= 165px（左右留白 >= 8px）
    const n4FullMatch =
      /<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="18" rx="9"[^>]*\/><text[^>]*>👩🏽‍🔬 核心架构拍板结论十二字满<\/text>/.exec(
        svg,
      );
    assert.ok(n4FullMatch, `未找到完整 n4-no-dev 徽标胶囊：${svg}`);
    assert.ok(Number(n4FullMatch[1]) >= 165, `完整徽标胶囊过窄：${n4FullMatch[1]}px`);

    const trunc = formatSvgBadge('👩🏽‍🔬 超长脏标签一二三四五六七八九十甲乙丙丁戊己庚辛', '🕳️ 踩坑点');
    assert.ok(trunc.text.startsWith('👩🏽‍🔬 '));
    assert.ok(trunc.text.endsWith('…'), `超长徽标应加省略号：${trunc.text}`);
    assert.ok(trunc.width <= 248 - 14 - 12 - 48);

    assert.ok(svg.includes('\\frac{\\partial L}{\\partial…<'), svg);
    assert.ok(svg.includes('T_{p99} = \\frac{\\sum_{i=1}…<'), svg);
    assert.match(svg, /\[0, 1\] 双层缓存[^<]*…<\/text>/);
  });
});
