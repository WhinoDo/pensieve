import assert from 'node:assert/strict';
import test from 'node:test';
import {
  detectRollbackOptionContrast,
  findWeighableIssueContext,
  inferPreferenceTier,
  isNoisePruneEligibleNode,
  isPersonalEligibleNode,
  previewIbisSoftProbabilities,
  resolveBodyEvidenceForQuote,
  resolveRootIssueId,
} from './routingSampling.ts';
import type { CheckpointRecord, ThinkingGraphState, ThinkingNode } from './types.ts';

test('isPersonalEligibleNode strictly blocks source, candidate, ghost, and unpromoted reference nodes', () => {
  const cases: Array<[ThinkingNode, boolean]> = [
    [{ id: 'n1', kind: 'issue', label: '议题', parent_id: null, origin: 'body', stage: 'committed' }, true],
    [{ id: 'n2', kind: 'option', label: '自建方案', parent_id: 'n1', origin: 'node_input', stage: 'committed' }, true],
    [{ id: 'n3', kind: 'source', label: '外部论文', parent_id: 'n1', origin: 'reference', stage: 'committed' }, false],
    [{ id: 'n4', kind: 'option', label: '文献派生方案', parent_id: 'n1', origin: 'reference', stage: 'committed' }, false],
    [{ id: 'n5', kind: 'option', label: '已升格文献方案', parent_id: 'n1', origin: 'reference', stage: 'committed', personal_eligible: true }, true],
    [{ id: 'n6', kind: 'option', label: '未采纳候选', parent_id: 'n1', origin: 'ai_diverged', stage: 'candidate' }, false],
    [{ id: 'n7', kind: 'ghost_question', label: '待思考盲点', parent_id: 'n1', origin: 'body', stage: 'committed' }, false],
    [{ id: 'n8', kind: 'fact', label: '显式排除', parent_id: 'n1', origin: 'body', stage: 'committed', personal_eligible: false }, false],
  ];
  for (const [node, expected] of cases) {
    assert.equal(isPersonalEligibleNode(node), expected, `unexpected eligibility for ${node.id}`);
  }
});

test('resolveBodyEvidenceForQuote verifies unicode code point spans and relocates shifted quotes', () => {
  const raw = '🚀核心问题：单卡离线部署。\n方案 A：使用 0.6B 门控。';
  const quote = '方案 A：使用 0.6B 门控。';
  const chars = Array.from(raw);
  const start = chars.indexOf('方');
  const end = start + Array.from(quote).length;

  const exact = resolveBodyEvidenceForQuote(raw, { start, end, quote, source_type: 'diary_body' });
  assert.deepEqual(exact, { start, end, quote, source_type: 'diary_body' });

  // 前置插字导致旧偏移过期但原句仍保留 -> 自动重算 Unicode code point 区间
  const shiftedRaw = `补充前缀\n${raw}`;
  const relocated = resolveBodyEvidenceForQuote(shiftedRaw, { start, end, quote, source_type: 'diary_body' });
  assert.ok(relocated);
  assert.equal(Array.from(shiftedRaw).slice(relocated.start, relocated.end).join(''), quote);

  // 原句被删 -> 返回 null
  const deletedRaw = '🚀核心问题：单卡离线部署。';
  assert.equal(resolveBodyEvidenceForQuote(deletedRaw, { start, end, quote, source_type: 'diary_body' }), null);

  // 非 body 来源节点即使正文包含同词也不允许作为删废卡样本
  const nodeInput: ThinkingNode = {
    id: 'm1',
    kind: 'fact',
    label: quote,
    parent_id: null,
    origin: 'node_input',
    stage: 'committed',
    evidence: { start, end, quote, source_type: 'diary_body' },
  };
  assert.equal(isNoisePruneEligibleNode(nodeInput, raw), false);
});

test('findWeighableIssueContext excludes external/candidate options and previewIbisSoftProbabilities matches Spec §4.1', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'iss', kind: 'issue', label: '0.6B 路由微调策略', parent_id: null, origin: 'body', stage: 'committed' },
      { id: 'opt1', kind: 'option', label: '3:1 通用锚定混训 0.6B', parent_id: 'iss', origin: 'body', stage: 'committed' },
      { id: 'p1', kind: 'pro', label: '防灾难性遗忘', parent_id: 'opt1', origin: 'body', stage: 'committed' },
      { id: 'opt2', kind: 'option', label: '直接微调 35B 主模型', parent_id: 'iss', origin: 'body', stage: 'committed' },
      { id: 'c1', kind: 'con', label: '显存占用过高', parent_id: 'opt2', origin: 'body', stage: 'committed' },
      { id: 'opt_ref', kind: 'option', label: '外部论文方案', parent_id: 'iss', origin: 'reference', stage: 'committed' },
      { id: 'opt_cand', kind: 'option', label: '未采纳候选方案', parent_id: 'iss', origin: 'ai_diverged', stage: 'candidate' },
      { id: 'src', kind: 'source', label: '参考论文 PDF', parent_id: 'iss', origin: 'reference', stage: 'committed' },
    ],
    edges: [],
  };

  // 选中 issue 或其下属个人 option 均能找到 2 个合规方案（自动排除 reference 和 candidate）
  const fromIssue = findWeighableIssueContext(graph, graph.nodes[0]);
  assert.ok(fromIssue);
  assert.deepEqual(
    fromIssue.options.map((o) => o.nodeId),
    ['opt1', 'opt2'],
  );
  assert.equal(fromIssue.defaultSelectedOptionId, 'opt_opt1');

  const fromOpt2 = findWeighableIssueContext(graph, graph.nodes[3]);
  assert.ok(fromOpt2);
  assert.equal(fromOpt2.defaultSelectedOptionId, 'opt_opt2');

  // 选中 source 文献源或未采纳 candidate 严格返回 null
  assert.equal(findWeighableIssueContext(graph, graph.nodes[7]), null);
  assert.equal(findWeighableIssueContext(graph, graph.nodes[6]), null);
  assert.equal(resolveRootIssueId(graph, graph.nodes[2]!), 'iss');

  // 4 档软概率公式检验：和为 1 且唯一最大值等于主选方案
  const probsClear = previewIbisSoftProbabilities(fromIssue.options, 'opt_opt1', 'clear');
  assert.equal(probsClear['opt_opt1'], 0.85);
  assert.equal(probsClear['opt_opt2'], 0.15);

  const probsClose = previewIbisSoftProbabilities(fromIssue.options, 'opt_opt2', 'close_call');
  assert.ok(probsClose['opt_opt2']! > probsClose['opt_opt1']!);
  assert.ok(Math.abs((probsClose['opt_opt1'] ?? 0) + (probsClose['opt_opt2'] ?? 0) - 1) < 1e-6);

  assert.equal(inferPreferenceTier(0.95, 2), 'decisive');
  assert.equal(inferPreferenceTier(0.85, 2), 'clear');
  assert.equal(inferPreferenceTier(0.7, 2), 'slight');
  assert.equal(inferPreferenceTier(0.54, 2), 'close_call');
});

test('detectRollbackOptionContrast detects distinct personal options across active and archived branches', () => {
  const target: CheckpointRecord = {
    ckpt_id: 'c1',
    diary_id: 'diary-2026-12-16',
    parent_ckpt_id: null,
    branch_name: 'main',
    status: 'active',
    diary_body_snapshot: 'body 1',
    graph: {
      nodes: [
        { id: 'iss', kind: 'issue', label: '前端画布方案', parent_id: null, origin: 'body', stage: 'committed' },
        { id: 'opt_rf', kind: 'option', label: 'ReactFlow + rAF 弹簧', parent_id: 'iss', origin: 'body', stage: 'committed' },
      ],
      edges: [],
    },
    pinned_rag: [],
    archive_note: null,
    metrics: {},
    created_at: '2026-12-16T01:00:00Z',
  };
  const head: CheckpointRecord = {
    ...target,
    ckpt_id: 'c2',
    parent_ckpt_id: 'c1',
    graph: {
      nodes: [
        ...target.graph.nodes,
        { id: 'opt_mm', kind: 'option', label: '每轮全量重绘 Mermaid', parent_id: 'iss', origin: 'body', stage: 'committed' },
      ],
      edges: [],
    },
  };
  const contrast = detectRollbackOptionContrast(target, head);
  assert.ok(contrast);
  assert.equal(contrast.issueLabel, '前端画布方案');
  assert.deepEqual(contrast.archivedOptionLabels, ['每轮全量重绘 Mermaid']);
});
