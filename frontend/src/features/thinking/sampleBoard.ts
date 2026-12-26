import type { EvidenceSpan, ThinkingEdge, ThinkingGraphState, ThinkingNode } from './types.ts';

export interface SampleShowcaseBoard {
  title: string;
  stage1Body: string;
  stage1Graph: ThinkingGraphState;
  finalBody: string;
  finalGraph: ThinkingGraphState;
}

function locateCodePointSlice(body: string, quote: string): EvidenceSpan {
  const utf16Idx = body.indexOf(quote);
  if (utf16Idx < 0) {
    throw new Error(`Sample board quote missing from body: ${quote}`);
  }
  const start = Array.from(body.slice(0, utf16Idx)).length;
  const len = Array.from(quote).length;
  return {
    start,
    end: start + len,
    quote,
    source_type: 'diary_body',
  };
}

/**
 * 构建零隐私、免模型配置的交互式示例思考画板：
 * - 包含两个严格保持前缀字节一致的检查点（#1 初版双方案拆解 → #2 补充延迟公式与权衡结论），可直接拖动顶部检查点标尺预览回退；
 * - 全部正文来源节点均携带严格校验通过的 Unicode 码点半开区间证据切片，悬停卡片即刻双向高亮原文；
 * - 内置上下游代数恒等公式卡片对（T = g + (1 - r)·p 与 T = g + p - r·p），自动点亮「≡ 恒等」符号验算徽章。
 */
export function buildSampleShowcaseBoard(): SampleShowcaseBoard {
  const title = '示例 · 端侧双模型实时推演架构选型';

  const qIssue = '端侧实时思考图谱如何在保证 20ms 跟手体验的同时兼顾复杂架构深度推演？';
  const qOptA = '方案 A 采用 0.6B 零输出概率门控配合主模型前缀缓存复用';
  const qProA = '连续追问前缀命中率可达 87%，停笔门控仅需 14ms 且零冗余生成开销';
  const qOptB = '方案 B 将每次停笔全量请求直连云端旗舰大模型';
  const qConB = '高频打字会产生重复长上下文计费，且公网首字抖动容易打断写作心流';

  const stage1Body = [
    qIssue,
    '',
    `${qOptA}：${qProA}。`,
    `${qOptB}，但${qConB}。`,
  ].join('\n');

  const qFormulaBase = '双模型首字延迟可分解为门控耗时与未命中缓存部分的预填充之和 T = g + (1 - r) * p';
  const qFormulaExpanded = '代数展开后等价写为 T = g + p - r * p，可见前缀命中率 r 越高，长文重算惩罚越小';
  const qConclusion = '日常实时写作走本地双模型 + 疑难节点按需显式触发广域深推，是兼顾隐私、零账单与上限的最优解';

  const finalBody = [
    stage1Body,
    '',
    `${qFormulaBase}；${qFormulaExpanded}。`,
    `综合权衡：${qConclusion}。`,
  ].join('\n');

  const baseNodes = (body: string): ThinkingNode[] => [
    {
      id: 'n_demo_issue',
      kind: 'issue',
      label: '端侧实时推演如何兼顾 20ms 跟手与深度推理？',
      parent_id: null,
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(body, qIssue),
    },
    {
      id: 'n_demo_opt_a',
      kind: 'option',
      label: '0.6B 零输出门控 + 主模型前缀缓存复用',
      parent_id: 'n_demo_issue',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(body, qOptA),
    },
    {
      id: 'n_demo_pro_a',
      kind: 'pro',
      label: '前缀命中率 87%，门控 14ms 过滤无效请求',
      parent_id: 'n_demo_opt_a',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(body, qProA),
    },
    {
      id: 'n_demo_opt_b',
      kind: 'option',
      label: '每次停笔全量直连云端大模型',
      parent_id: 'n_demo_issue',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(body, qOptB),
    },
    {
      id: 'n_demo_con_b',
      kind: 'con',
      label: '重复长上下文账单高，公网首字抖动打断心流',
      parent_id: 'n_demo_opt_b',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(body, qConB),
    },
  ];

  const baseEdges: ThinkingEdge[] = [
    { id: 'e_demo_1', from: 'n_demo_issue', to: 'n_demo_opt_a', relation: '备选路线', edge_kind: 'tree' },
    { id: 'e_demo_2', from: 'n_demo_opt_a', to: 'n_demo_pro_a', relation: '实测优势', edge_kind: 'tree' },
    { id: 'e_demo_3', from: 'n_demo_issue', to: 'n_demo_opt_b', relation: '对照路线', edge_kind: 'tree' },
    { id: 'e_demo_4', from: 'n_demo_opt_b', to: 'n_demo_con_b', relation: '成本与延迟风险', edge_kind: 'tree' },
  ];

  const stage1Graph: ThinkingGraphState = {
    nodes: baseNodes(stage1Body),
    edges: baseEdges,
  };

  const finalNodes: ThinkingNode[] = [
    ...baseNodes(finalBody),
    {
      id: 'n_demo_formula_1',
      kind: 'formula',
      label: '双模型首字延迟分解模型',
      latex: String.raw`T = g + (1 - r) \cdot p`,
      parent_id: 'n_demo_opt_a',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(finalBody, qFormulaBase),
    },
    {
      id: 'n_demo_formula_2',
      kind: 'formula',
      label: '缓存收益代数展开恒等式',
      latex: String.raw`T = g + p - r \cdot p`,
      parent_id: 'n_demo_formula_1',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(finalBody, qFormulaExpanded),
    },
    {
      id: 'n_demo_conclusion',
      kind: 'conclusion',
      label: '采用本地双模型实时伴随 + 疑难节点按需广域深推混合架构',
      ai_review: '检查点前缀字节锁定保障了 RadixAttention 高命中，断网亦可平滑退回纯本地闭环。',
      parent_id: 'n_demo_issue',
      origin: 'body',
      stage: 'committed',
      evidence: locateCodePointSlice(finalBody, qConclusion),
    },
    {
      id: 'n_demo_ghost',
      kind: 'ghost_question',
      label: '高并发续写或回退分叉时，如何防止已固化的检查点前缀块被意外改写？',
      insert_skeleton: '前缀块防改写不变量：',
      parent_id: 'n_demo_pro_a',
      origin: 'body',
      stage: 'committed',
    },
  ];

  const finalEdges: ThinkingEdge[] = [
    ...baseEdges,
    { id: 'e_demo_5', from: 'n_demo_opt_a', to: 'n_demo_formula_1', relation: '延迟建模', edge_kind: 'tree' },
    { id: 'e_demo_6', from: 'n_demo_formula_1', to: 'n_demo_formula_2', relation: '代数展开', edge_kind: 'tree' },
    { id: 'e_demo_7', from: 'n_demo_issue', to: 'n_demo_conclusion', relation: '收敛拍板', edge_kind: 'tree' },
    { id: 'e_demo_8', from: 'n_demo_pro_a', to: 'n_demo_ghost', relation: '追问边界', edge_kind: 'tree' },
  ];

  return {
    title,
    stage1Body,
    stage1Graph,
    finalBody,
    finalGraph: {
      nodes: finalNodes,
      edges: finalEdges,
    },
  };
}
