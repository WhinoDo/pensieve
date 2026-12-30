import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  BOARD_EXPORT_OPTIONS,
  buildClientResearchDossier,
  buildGraphSvgMarkup,
  buildSvgDataUrl,
  exportGraphAsSvgOrPng,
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

  it('BUG-20a4e0-R3-10: buildGraphSvgMarkup 为复合 Emoji + 12 字标签留足内边距并完整多行保留长标题与长公式', () => {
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
      /<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="18" rx="4"[^>]*\/><text[^>]*>(👩🏽‍🔬 核心架构拍板结论[^<]*)<\/text>/.exec(
        svg,
      );
    assert.ok(n4WithDevMatch, `未找到 n4 徽标方签：${svg}`);
    const n4WithDevW = Number(n4WithDevMatch[1]);
    assert.ok(n4WithDevMatch[2]?.endsWith('…'), `带状态徽标且宽度受限时应加省略号：${n4WithDevMatch[2]}`);
    assert.ok(14 + n4WithDevW <= 248 - 12 - 48, `n4 徽标可能与 dev_status 撞边：${n4WithDevW}px`);

    // 2) 无 dev_status 时完整保留 12 字标签 + 复合 Emoji，方签宽度 >= 165px（左右留白 >= 8px）
    const n4FullMatch =
      /<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="18" rx="4"[^>]*\/><text[^>]*>👩🏽‍🔬 核心架构拍板结论十二字满<\/text>/.exec(
        svg,
      );
    assert.ok(n4FullMatch, `未找到完整 n4-no-dev 徽标方签：${svg}`);
    assert.ok(Number(n4FullMatch[1]) >= 165, `完整徽标方签过窄：${n4FullMatch[1]}px`);
    assert.ok(svg.includes('rx="8"'), '瑞士分舱导出卡片应使用 rx="8" 建筑圆角');
    assert.ok(svg.includes('var(--ps-tray,'), '带公式卡片应包含微凹证据底舱');

    const trunc = formatSvgBadge('👩🏽‍🔬 超长脏标签一二三四五六七八九十甲乙丙丁戊己庚辛', '🕳️ 踩坑点');
    assert.ok(trunc.text.startsWith('👩🏽‍🔬 '));
    assert.ok(trunc.text.endsWith('…'), `超长徽标应加省略号：${trunc.text}`);
    assert.ok(trunc.width <= 248 - 14 - 12 - 48);

    // 完整多行渲染长标题，并以纯 SVG 矢量公式排版替代原始 LaTeX 代码（同时在 data-latex 保留原文）
    const plainText = svg.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
    const compactText = svg.replace(/<[^>]+>/g, '');
    assert.ok(
      plainText.includes('双层缓存收敛结论与跨区域一致性边界校验') ||
        (svg.includes('双层缓存') && svg.includes('边界校验')),
      `长标题应完整多行保留，实际 SVG：${svg}`,
    );
    assert.ok(!svg.includes('<foreignObject'), '纯 SVG 数学排版严禁引入 foreignObject');
    assert.ok(svg.includes('class="ps-math"'), '应生成纯 SVG 矢量数学公式分组');
    assert.ok(
      svg.includes('data-latex="\\frac{\\partial L}{\\partial w} = 2(y - \\hat{y}) &lt; \\epsilon"'),
      '应在 data-latex 中无损保留原始 LaTeX 语义',
    );
    assert.ok(
      plainText.includes('∂') && plainText.includes('ε') && !plainText.includes('\\frac'),
      `应渲染偏导符号与希腊字母而非输出原始 \\frac 代码：${plainText}`,
    );
    assert.ok(
      svg.includes('data-latex="T_{p99} = \\frac{\\sum_{i=1}^{n} x_i}{n}"') &&
        plainText.includes('∑') &&
        compactText.includes('Tp99'),
      `分式求和公式应渲染 ∑ 符号与下标并保留 data-latex：${compactText}`,
    );
  });

  it('完整内容导出：动态卡片高度完整保留多行标题、备注、多行公式、原文摘录、AI 审视、关联文献与连线关系标签且无重叠裁切', () => {
    const graph = buildExportFixtureGraph();
    // 为结论卡补充 AI 审视、备注与挂载文献，并增加一条长多行笔记
    const richGraph: ThinkingGraphState = {
      nodes: graph.nodes.map((node) => {
        if (node.id === 'n-conc') {
          return {
            ...node,
            note: '第一行补充说明：验证 180 节点下的平均耗时稳定在 0.8ms。\n第二行补充说明：完全离线无外网依赖。',
            ai_review: '检查点前缀字节锁定保障了高命中率，边界场景需关注超长跨列引用避障。',
            ref_doc_ids: ['doc-svg2'],
          };
        }
        return node;
      }),
      edges: graph.edges,
    };

    const res = buildGraphSvgMarkup({
      graph: richGraph,
      title: '完整内容高清导出测试',
      svgTheme: 'light',
      nodeReferences: [
        {
          bind_id: 'b1',
          diary_id: 'd1',
          node_id: 'n-conc',
          doc_id: 'doc-svg2',
          role: 'attached_ref',
          anchor_quote: null,
          anchor_start: null,
          anchor_end: null,
          created_at: '2026-12-29T00:00:00Z',
          title: 'W3C SVG 2 规范摘要',
          chars: 1200,
          summary_text: '',
          outline: [],
          chunk_count: 1,
        },
      ],
    });

    const { svg, height } = res;
    const plainText = svg.replace(/<[^>]+>/g, '');
    // 1) 完整保留标题、备注、多行公式、原文摘录、AI 审视、挂载文献、连线关系标签（逐字无截断）
    assert.ok(
      plainText.includes('第一行补充说明：验证 180 节点下的平均耗时稳定在 0.8ms。') &&
        plainText.includes('第二行补充说明：完全离线无外网依赖。'),
      '应完整导出多行 note 备注',
    );
    assert.ok(
      plainText.includes('“采用分带二分检索彻底消除全表节点扫描”'),
      '应完整导出 evidence.quote 原文摘录',
    );
    assert.ok(
      plainText.includes('AI 审视：检查点前缀字节锁定保障了高命中率，边界场景需关注超长跨列引用避障。'),
      '应完整导出 ai_review',
    );
    assert.ok(plainText.includes('W3C SVG 2 规范摘要'), '应导出挂载文献标题');
    assert.ok(
      svg.includes('data-latex="T(V, E_{ref}) = O(V \\log V + E_{ref} \\log V)"') &&
        plainText.includes('log') &&
        plainText.includes('ref') &&
        !plainText.includes('\\log'),
      '应将 LaTeX 排版为矢量数学公式而非裸 \\log 源码',
    );
    assert.ok(
      svg.includes('子问题') && svg.includes('收敛') && svg.includes('跨列佐证'),
      '应导出连线 relation 标签',
    );

    // 2) 富内容卡片动态增高（> 96px），且垂直相邻卡片不重叠、所有卡片底部均严格落在 SVG 高度内
    const cardBoxes: Array<{ x: number; y: number; w: number; h: number }> = [];
    const cardRectRe =
      /<rect x="([\d.]+)" y="([\d.]+)" width="248" height="([\d.]+)" rx="8" fill="var\(--ps-card/g;
    let m: RegExpExecArray | null;
    while ((m = cardRectRe.exec(svg)) !== null) {
      cardBoxes.push({
        x: Number(m[1]),
        y: Number(m[2]),
        w: 248,
        h: Number(m[3]),
      });
    }
    assert.equal(cardBoxes.length, 5, `预期 5 张非候选卡，实际 ${cardBoxes.length}`);
    assert.ok(
      cardBoxes.some((b) => b.h > 180),
      `富内容卡片应动态增高至 >180px，实际高度：${cardBoxes.map((b) => b.h).join(', ')}`,
    );
    for (const box of cardBoxes) {
      assert.ok(box.y + box.h <= height - 24, `卡片底部(${box.y + box.h})不应被画布高度(${height})裁切`);
    }
    // 任意两张卡片包围盒严格不重叠
    for (let i = 0; i < cardBoxes.length; i += 1) {
      for (let j = i + 1; j < cardBoxes.length; j += 1) {
        const a = cardBoxes[i]!;
        const b = cardBoxes[j]!;
        const overlapX = a.x < b.x + b.w && a.x + a.w > b.x;
        const overlapY = a.y < b.y + b.h && a.y + a.h > b.y;
        assert.equal(
          overlapX && overlapY,
          false,
          `卡片 #${i}(${a.x},${a.y},${a.w}x${a.h}) 与 #${j}(${b.x},${b.y},${b.w}x${b.h}) 发生重叠`,
        );
      }
    }

    // 3) 自动布局下超高卡片（> 760px，突破 layout.ts clampMeasuredHeight 上限）仍与子节点严格不重叠，且英文词 RadixAttention 不在中途断裂
    const tallParentLabel = Array.from(
      { length: 8 },
      (_, idx) => `第${idx + 1}段核心议题描述：论证端侧双模型实时推演在长上下文场景下的吞吐与延迟边界。`,
    ).join('\n');
    const tallParentNote = Array.from(
      { length: 18 },
      (_, idx) => `第 ${idx + 1} 条超长验证记录：确认 RadixAttention 前缀块在高密度推理下不发生重算漂移。`,
    ).join('\n');
    const tallParentQuote =
      '实验记录原文：在 128K 上下文、连续 40 轮局部修订与跨分支回退的压力测试下，前缀块命中率始终维持在 87% 以上，未观测到缓存失配。';
    const autoTallGraph: ThinkingGraphState = {
      nodes: [
        {
          id: 'tall-root',
          kind: 'issue',
          label: tallParentLabel,
          note: tallParentNote,
          latex: 'T_{total} = T_{gate} + (1 - r) \\cdot T_{prefill} + T_{decode}\\n\\Delta L = \\sum_{i=1}^{N} w_i \\cdot \\max(0, t_i - \\tau)',
          evidence: { start: 0, end: tallParentQuote.length, quote: tallParentQuote },
          ai_review: '检查点前缀字节锁定保障了 RadixAttention 高命中，断网亦可平滑退回本地闭环。',
          parent_id: null,
          origin: 'body',
          stage: 'committed',
        },
        {
          id: 'tall-child',
          kind: 'conclusion',
          label: '子卡片必须位于超高父卡完整底边下方',
          parent_id: 'tall-root',
          origin: 'body',
          stage: 'committed',
        },
      ],
      edges: [{ id: 'e-tall', from: 'tall-root', to: 'tall-child', relation: '推演结论' }],
    };
    const tallRes = buildGraphSvgMarkup({ graph: autoTallGraph, title: '超高卡片防重叠验证' });
    assert.ok(
      tallRes.svg.includes('>RadixAttention') || tallRes.svg.includes(' RadixAttention'),
      '英文词 RadixAttention 应优先在空格边界整词换行，不拦腰截断',
    );
    const tallBoxes: Array<{ y: number; h: number }> = [];
    const tallRectRe =
      /<rect x="[\d.]+" y="([\d.]+)" width="248" height="([\d.]+)" rx="8" fill="var\(--ps-card/g;
    while ((m = tallRectRe.exec(tallRes.svg)) !== null) {
      tallBoxes.push({ y: Number(m[1]), h: Number(m[2]) });
    }
    assert.equal(tallBoxes.length, 2);
    assert.ok(tallBoxes[0]!.h > 760, `预期父卡高度 > 760px，实际 ${tallBoxes[0]!.h}`);
    assert.ok(
      tallBoxes[1]!.y >= tallBoxes[0]!.y + tallBoxes[0]!.h + 20,
      `子卡顶部(${tallBoxes[1]!.y})必须严格低于超高父卡底边(${tallBoxes[0]!.y + tallBoxes[0]!.h})`,
    );
  });

  it('exportGraphAsSvgOrPng(png) 优先使用 data:image/svg+xml（规避桌面/iframe 严格 CSP 拦截 blob:），失败时自动回退 blob: 并触发 .png 下载', async () => {
    const graph = buildExportFixtureGraph();
    const { svg } = buildGraphSvgMarkup({ graph, title: '位图导出回归', svgTheme: 'light' });
    const dataUrl = buildSvgDataUrl(svg);
    assert.ok(dataUrl.startsWith('data:image/svg+xml;charset=utf-8,'));
    assert.equal(decodeURIComponent(dataUrl.slice('data:image/svg+xml;charset=utf-8,'.length)), svg);

    const origImage = globalThis.Image;
    const origDocument = globalThis.document;
    const origWindow = globalThis.window;
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;

    const loadedSrcs: string[] = [];
    const downloaded: Array<{ filename: string; href: string; blobType: string }> = [];
    const revokeDelays: number[] = [];
    let failDataUrl = false;
    let blobSeq = 0;
    const blobStore = new Map<string, Blob>();

    class MockImage {
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      set src(value: string) {
        loadedSrcs.push(value);
        queueMicrotask(() => {
          if (failDataUrl && value.startsWith('data:')) {
            this.onerror?.();
          } else if (!failDataUrl && value.startsWith('blob:')) {
            // 模拟严格 CSP（img-src 'self' data:）拦截 blob: 图像加载
            this.onerror?.();
          } else {
            this.onload?.();
          }
        });
      }
    }

    const mockBody = {
      appendChild() {},
    };
    const mockDocument = {
      body: mockBody,
      createElement(tag: string) {
        if (tag === 'canvas') {
          return {
            width: 0,
            height: 0,
            getContext() {
              return {
                scale() {},
                drawImage() {},
              };
            },
            toBlob(cb: (blob: Blob | null) => void, mimeType?: string) {
              cb(new Blob(['fake-png-bytes'], { type: mimeType ?? 'image/png' }));
            },
          };
        }
        if (tag === 'a') {
          const anchor = {
            href: '',
            download: '',
            rel: '',
            click() {
              const b = blobStore.get(anchor.href);
              downloaded.push({
                filename: anchor.download,
                href: anchor.href,
                blobType: b?.type ?? '',
              });
            },
            remove() {},
          };
          return anchor;
        }
        throw new Error(`unexpected tag: ${tag}`);
      },
    };
    const mockWindow = {
      setTimeout(_fn: () => void, ms: number) {
        revokeDelays.push(ms);
        return 1;
      },
    };

    try {
      Object.defineProperty(globalThis, 'Image', { value: MockImage, configurable: true });
      Object.defineProperty(globalThis, 'document', { value: mockDocument, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: mockWindow, configurable: true });
      URL.createObjectURL = (obj: Blob | MediaSource) => {
        blobSeq += 1;
        const url = `blob:pensieve://app/mock-${blobSeq}`;
        if (obj instanceof Blob) blobStore.set(url, obj);
        return url;
      };
      URL.revokeObjectURL = () => {};

      // 场景 1：严格 CSP 禁止 blob: 图像时，优先走 data:image/svg+xml 一次成功，不触发 blob: 报错
      failDataUrl = false;
      const pngMeta = await exportGraphAsSvgOrPng('png', { graph, title: '位图导出回归', dark: false });
      assert.equal(pngMeta.filename, '位图导出回归.png');
      assert.equal(pngMeta.downscaled, false);
      assert.equal(loadedSrcs.length, 1);
      assert.ok(loadedSrcs[0]?.startsWith('data:image/svg+xml;charset=utf-8,'));
      assert.equal(downloaded.length, 1);
      assert.equal(downloaded[0]?.filename, '位图导出回归.png');
      assert.equal(downloaded[0]?.blobType, 'image/png');
      assert.ok(
        (revokeDelays[0] ?? 0) >= 30_000,
        `blob revoke delay should allow native Save dialog (>=30s), got ${revokeDelays[0]}ms`,
      );

      // 场景 2：data: URL 栅格化失败时自动回退 blob: URL
      loadedSrcs.length = 0;
      downloaded.length = 0;
      failDataUrl = true;
      await exportGraphAsSvgOrPng('png', { graph, title: '位图回退验证', dark: true });
      assert.equal(loadedSrcs.length, 2);
      assert.ok(loadedSrcs[0]?.startsWith('data:image/svg+xml;charset=utf-8,'));
      assert.ok(loadedSrcs[1]?.startsWith('blob:'));
      assert.equal(downloaded.length, 1);
      assert.equal(downloaded[0]?.filename, '位图回退验证.png');
      assert.equal(downloaded[0]?.blobType, 'image/png');
    } finally {
      Object.defineProperty(globalThis, 'Image', { value: origImage, configurable: true });
      Object.defineProperty(globalThis, 'document', { value: origDocument, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: origWindow, configurable: true });
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('横向布局 reference_link 自动避障且关系标签胶囊不压盖卡片；窄画板居中且不截断常规标题', () => {
    const horizGraph: ThinkingGraphState = {
      nodes: [
        { id: 'r', kind: 'issue', label: '根节点', parent_id: null, origin: 'node_input', stage: 'committed' },
        { id: 'a', kind: 'conclusion', label: '第一行结论卡', note: '多行备注', ai_review: 'AI 审视内容', parent_id: 'r', origin: 'node_input', stage: 'committed' },
        { id: 'b', kind: 'fact', label: '第二行约束卡', parent_id: 'r', origin: 'node_input', stage: 'committed' },
        { id: 'c', kind: 'option', label: '第三行方案卡', parent_id: 'r', origin: 'node_input', stage: 'committed' },
        { id: 'c1', kind: 'action', label: '动作一', parent_id: 'a', origin: 'node_input', stage: 'committed' },
        { id: 'c2', kind: 'source', label: '中间文献', parent_id: 'b', origin: 'reference', stage: 'committed' },
        { id: 'c3', kind: 'con', label: '底部风险', parent_id: 'c', origin: 'node_input', stage: 'committed' },
      ],
      edges: [
        { id: 'e1', from: 'r', to: 'a', relation: '收敛', edge_kind: 'tree' },
        { id: 'e2', from: 'r', to: 'b', relation: '约束', edge_kind: 'tree' },
        { id: 'e3', from: 'r', to: 'c', relation: '备选', edge_kind: 'tree' },
        { id: 'e4', from: 'a', to: 'c1', relation: '落地', edge_kind: 'tree' },
        { id: 'e5', from: 'b', to: 'c2', relation: '参考', edge_kind: 'tree' },
        { id: 'e6', from: 'c', to: 'c3', relation: '风险', edge_kind: 'tree' },
        { id: 'er-adj', from: 'b', to: 'a', relation: '跨列佐证', edge_kind: 'reference_link' },
        { id: 'er-far', from: 'c3', to: 'c1', relation: '风险闭环', edge_kind: 'reference_link' },
      ],
    };
    const { svg } = buildGraphSvgMarkup({
      graph: horizGraph,
      title: '横向布局避障回归',
      layoutMode: 'horizontal',
    });

    const cardBoxes: Array<{ x: number; y: number; w: number; h: number }> = [];
    const cardRe =
      /<rect x="([\d.]+)" y="([\d.]+)" width="248" height="([\d.]+)" rx="8" fill="var\(--ps-card/g;
    let m: RegExpExecArray | null;
    while ((m = cardRe.exec(svg)) !== null) {
      cardBoxes.push({ x: Number(m[1]), y: Number(m[2]), w: 248, h: Number(m[3]) });
    }
    assert.equal(cardBoxes.length, 7);

    // 验证所有边关系胶囊（跨列佐证 / 风险闭环等）均不与任意卡片包围盒重叠
    const pillRe =
      /<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="18" rx="4" fill="var\(--ps-card[^>]*\/><text[^>]*>([^<]+)<\/text>/g;
    let pillCount = 0;
    while ((m = pillRe.exec(svg)) !== null) {
      pillCount += 1;
      const px = Number(m[1]);
      const py = Number(m[2]);
      const pw = Number(m[3]);
      const text = m[4]!;
      for (const box of cardBoxes) {
        const hitX = px < box.x + box.w && px + pw > box.x;
        const hitY = py < box.y + box.h && py + 18 > box.y;
        assert.equal(
          hitX && hitY,
          false,
          `连线标签「${text}」(${px},${py},${pw}x18) 压盖了卡片 (${box.x},${box.y},${box.w}x${box.h})`,
        );
      }
    }
    assert.ok(pillCount >= 2, '应渲染跨列佐证与风险闭环胶囊');

    // 窄画板水平居中且 16 字标题不被过早截断
    const narrowGraph: ThinkingGraphState = {
      nodes: [
        {
          id: 'solo',
          kind: 'formula',
          label: '复杂根号分式与伸缩定界符测试',
          latex:
            's = \\min\\left(2, \\frac{8192}{W}, \\sqrt{\\frac{33554432}{W \\cdot H}}\\right)\n\\begin{cases} \\alpha + \\beta & x \\ge 0 \\\\ \\mathbb{R} \\cup \\mathcal{O}(n) & x < 0 \\end{cases}',
          parent_id: null,
          origin: 'node_input',
          stage: 'committed',
        },
      ],
      edges: [],
    };
    const narrow = buildGraphSvgMarkup({
      graph: narrowGraph,
      title: 'Electron桌面端位图实测画板',
    });
    assert.ok(narrow.svg.includes('>Electron桌面端位图实测画板</text>'), '16 字标题在窄画板上应完整显示');
    const soloRect = /<rect x="([\d.]+)" y="[\d.]+" width="248"/.exec(narrow.svg);
    assert.ok(soloRect, '应找到单卡位置');
    const cardLeft = Number(soloRect[1]);
    const cardRightGap = narrow.width - (cardLeft + 248);
    assert.ok(
      Math.abs(cardLeft - cardRightGap) <= 2,
      `窄画板卡片应水平居中：left=${cardLeft}, rightGap=${cardRightGap}`,
    );
    assert.ok(narrow.svg.includes('class="ps-math"') && !narrow.svg.includes('<foreignObject'));
    assert.ok(narrow.svg.includes('ℝ') && narrow.svg.includes('𝒪') && narrow.svg.includes('α'));
  });
});
