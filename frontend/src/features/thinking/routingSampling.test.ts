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
  resolveCanvasWeighableContext,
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

test('BUG-02d01b-R2-2: resolveCanvasWeighableContext suppresses weighing dock during comparePair, scrubCkpt, or focusedNode', () => {
  const issueNode: ThinkingNode = {
    id: 'iss',
    kind: 'issue',
    label: '本地知识库检索方案对比',
    parent_id: null,
    origin: 'body',
    stage: 'committed',
  };
  const opt1: ThinkingNode = {
    id: 'opt1',
    kind: 'option',
    label: '混合向量检索',
    parent_id: 'iss',
    origin: 'body',
    stage: 'committed',
  };
  const opt2: ThinkingNode = {
    id: 'opt2',
    kind: 'option',
    label: '倒排关键词索引',
    parent_id: 'iss',
    origin: 'body',
    stage: 'committed',
  };
  const graph: ThinkingGraphState = {
    nodes: [issueNode, opt1, opt2],
    edges: [],
  };

  // 正常画布选中可拍板方案时弹出轻量拍板条
  const normalCtx = resolveCanvasWeighableContext({
    graph,
    selectedNode: opt1,
    focusedNode: null,
    isComparingBranches: false,
    isScrubbingTimeline: false,
  });
  assert.ok(normalCtx);
  assert.equal(normalCtx.issueNode.id, 'iss');

  // 只读分支对比（comparePair）即使自动选中了差异候选节点也绝不弹出拍板条遮挡 BranchDiffHud
  assert.equal(
    resolveCanvasWeighableContext({
      graph,
      selectedNode: opt1,
      focusedNode: null,
      isComparingBranches: true,
      isScrubbingTimeline: false,
    }),
    null,
  );

  // 时间轴拖动预演态（scrubCkpt）同样屏蔽可写拍板条
  assert.equal(
    resolveCanvasWeighableContext({
      graph,
      selectedNode: opt1,
      focusedNode: null,
      isComparingBranches: false,
      isScrubbingTimeline: true,
    }),
    null,
  );

  // 已进入节点聚焦发散栏（NodeFocusBar 内自有拍板条）时画布底栏不再重复挂载
  assert.equal(
    resolveCanvasWeighableContext({
      graph,
      selectedNode: opt1,
      focusedNode: issueNode,
      isComparingBranches: false,
      isScrubbingTimeline: false,
    }),
    null,
  );
});

test('BUG-20a4e0-R1-8: pruneWeighedIssueSelections clears orphaned preferred option badges when parent issue is pruned', async () => {
  const { readFileSync } = await import('node:fs');
  const mod = (await import('./routingSampling.ts')) as Record<string, unknown>;
  assert.equal(
    typeof mod.pruneWeighedIssueSelections,
    'function',
    'missing pruneWeighedIssueSelections export',
  );

  const pruneWeighedIssueSelections = mod.pruneWeighedIssueSelections as <
    T extends { selectedOptionId: string },
  >(
    selections: Record<string, T>,
    aliveNodeIds: ReadonlySet<string>,
  ) => Record<string, T>;

  const initial = {
    n1: { selectedOptionId: 'opt_d_c763b2_1' },
    n2: { selectedOptionId: 'opt_2' },
  };

  // 所有议题与选项都在时返回同一引用
  const unchanged = pruneWeighedIssueSelections(
    initial,
    new Set(['n1', 'd_c763b2_1', 'n2', 'opt_2']),
  );
  assert.equal(unchanged, initial);

  // 父议题 n1 被剪枝、孤立派生卡 d_c763b2_1 保留时，必须清掉 n1 的失效倾向记录
  const afterIssuePruned = pruneWeighedIssueSelections(
    initial,
    new Set(['d_c763b2_1', 'n2', 'opt_2']),
  );
  assert.deepEqual(afterIssuePruned, {
    n2: { selectedOptionId: 'opt_2' },
  });

  // 选项被删、父议题仍在时同样清理
  const afterOptionDeleted = pruneWeighedIssueSelections(
    initial,
    new Set(['n1', 'n2']),
  );
  assert.deepEqual(afterOptionDeleted, {});

  // 验证会话层在全部移除/重置/回退入口接入了 pruneWeighedIssueSelections
  const sessionTs = readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  assert.match(sessionTs, /pruneWeighedIssueSelections/);
  assert.match(sessionTs, /pruneWeighedSelectionsForAlive/);
});

test('BUG-17fbf1-R1-3: pruneWeighedIssueSelections re-homes surviving ai_diverged option when parent body issue is pruned', async () => {
  const { readFileSync } = await import('node:fs');
  const mod = (await import('./routingSampling.ts')) as Record<string, unknown>;
  const pruneWeighedIssueSelections = mod.pruneWeighedIssueSelections as <
    T extends { selectedOptionId: string },
  >(
    selections: Record<string, T>,
    aliveNodeIds: ReadonlySet<string>,
    survivingGraph?: ThinkingGraphState,
  ) => Record<string, T>;

  const initial = {
    n_root: {
      selectedOptionId: 'opt_d_155bc4_1',
      confidenceTier: 'clear',
      primaryProb: 0.85,
      caseId: 'rcase-old-root',
      caseVersion: 2,
      status: 'draft',
      trainingAuthorized: true,
      rationaleNote: '降低迁移半径',
    },
    n_body_issue: {
      selectedOptionId: 'opt_body_1',
      confidenceTier: 'clear',
      primaryProb: 0.85,
    },
  };

  const survivingGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'd_155bc4_1',
        kind: 'option',
        label: '路线 A：渐进式演进',
        parent_id: null,
        origin: 'ai_diverged',
        stage: 'committed',
      },
      {
        id: 'opt_body_1',
        kind: 'option',
        label: '正文方案',
        parent_id: null,
        origin: 'body',
        stage: 'committed',
      },
    ],
    edges: [],
  };
  const aliveIds = new Set(['d_155bc4_1', 'opt_body_1']);
  const next = pruneWeighedIssueSelections(initial, aliveIds, survivingGraph);

  // 原正文父议题 n_root 移除后，ai_diverged 备选卡 re-home 到自身节点 ID，保留倾向标记并剥离旧 caseId
  assert.equal(next.n_root, undefined);
  assert.equal(next.n_body_issue, undefined);
  assert.deepEqual(next.d_155bc4_1, {
    selectedOptionId: 'opt_d_155bc4_1',
    confidenceTier: 'clear',
    primaryProb: 0.85,
    rationaleNote: '降低迁移半径',
  });

  // 当 ai_diverged 备选卡本身也被删掉后，记录必须彻底清空
  const afterDeleted = pruneWeighedIssueSelections(next, new Set(), { nodes: [], edges: [] });
  assert.deepEqual(afterDeleted, {});

  // 会话层必须把存活图传递给 pruneWeighedSelectionsForAlive，确保剪枝时触发 re-home
  const sessionTs = readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  assert.match(sessionTs, /pruneWeighedIssueSelections\(prev,\s*aliveIds,\s*survivingGraph\)/);
});

test('BUG-176bba-R4-1: hydrateWeighedIssueSelections restores persisted graph_choice cases and syncs with session and IbisWeighingStrip', async () => {
  const { readFileSync } = await import('node:fs');
  const mod = (await import('./routingSampling.ts')) as Record<string, unknown>;
  assert.equal(
    typeof mod.hydrateWeighedIssueSelections,
    'function',
    'missing hydrateWeighedIssueSelections export',
  );

  const hydrateWeighedIssueSelections = mod.hydrateWeighedIssueSelections as (
    cases: readonly Record<string, unknown>[],
    options?: {
      graph?: ThinkingGraphState;
      aliveNodeIds?: ReadonlySet<string>;
    },
  ) => Record<
    string,
    {
      selectedOptionId: string;
      confidenceTier: string;
      primaryProb: number | null;
      caseId?: string;
      caseVersion?: number;
      status?: string;
      trainingAuthorized?: boolean;
      rationaleNote?: string;
    }
  >;

  const makeCase = (overrides: Record<string, unknown>) => ({
    case_id: 'rcase-c4c9ee826f3a442b',
    owner_id: 'default',
    diary_id: 'diary-2026-10-06',
    revision_id: null,
    ckpt_id: 'ckpt-1',
    group_id: 'diary-diary-2026-10-06',
    dedup_key: 'ibis:diary-2026-10-06:n1',
    workflow: 'graph_choice',
    signal_kind: 'ibis_option_weighing',
    title: '方案权衡：搜索服务缓存架构升级',
    source_node_ids: ['n1', 'n2', 'n_manual'],
    evidence: [],
    state: {},
    questions: {
      endorsed_option: {
        type: 'choice',
        instructions: '选择认可方案',
        criteria: { opt_n2: 'Redis 集群', opt_n_manual: '本地 Caffeine 缓存' },
      },
    },
    gold: {
      endorsed_option: {
        answer: 'opt_n2',
        probabilities: { opt_n2: 0.85, opt_n_manual: 0.15 },
      },
    },
    gate_prediction: null,
    generator_model: null,
    generator_tier: 'unknown',
    review_mode: 'standard',
    default_batch_selected: true,
    retract_reason: null,
    prune_resolution: null,
    context_meta: { issue_node_id: 'n1' },
    disagreement_score: 0.3,
    status: 'needs_review',
    training_authorized: false,
    case_version: 2,
    created_at: '2026-12-27T09:00:00Z',
    updated_at: '2026-12-27T09:05:00Z',
    ...overrides,
  });

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '搜索服务缓存架构升级', parent_id: null, origin: 'body' },
      { id: 'n2', kind: 'option', label: 'Redis 集群', parent_id: 'n1', origin: 'body', note: '共享集群\n拍板理由：多实例缓存一致性更好' },
      { id: 'n_manual', kind: 'option', label: '本地 Caffeine 缓存', parent_id: 'n1', origin: 'node_input' },
    ],
    edges: [],
  };

  const hydrated = hydrateWeighedIssueSelections(
    [
      makeCase({ case_id: 'rcase-old', updated_at: '2026-12-27T09:01:00Z', case_version: 1, gold: { endorsed_option: { answer: 'opt_n_manual', probabilities: { opt_n2: 0.3, opt_n_manual: 0.7 } } } }),
      makeCase({}),
      makeCase({ case_id: 'rcase-approved', dedup_key: 'ibis:diary-2026-10-06:n10', context_meta: { issue_node_id: 'n10' }, status: 'approved', training_authorized: true, gold: { endorsed_option: { answer: 'opt_a', probabilities: { opt_a: 0.95, opt_b: 0.05 } } } }),
      makeCase({ case_id: 'rcase-rejected', dedup_key: 'ibis:diary-2026-10-06:n11', context_meta: { issue_node_id: 'n11' }, status: 'rejected' }),
      makeCase({ case_id: 'rcase-revoked', dedup_key: 'ibis:diary-2026-10-06:n12', context_meta: { issue_node_id: 'n12' }, status: 'revoked' }),
      makeCase({ case_id: 'rcase-stale', dedup_key: 'ibis:diary-2026-10-06:n13', context_meta: { issue_node_id: 'n13' }, status: 'source_stale' }),
      makeCase({ case_id: 'rcase-prune', signal_kind: 'wheel_noise_prune', context_meta: { issue_node_id: 'n14' } }),
      makeCase({ case_id: 'rcase-fallback-key', dedup_key: 'ibis:diary-2026-10-06:n20', context_meta: {}, status: 'draft', gold: { endorsed_option: { answer: 'opt_21', probabilities: { opt_21: 0.54, opt_22: 0.46 } } } }),
    ],
    { graph },
  );

  assert.deepEqual(Object.keys(hydrated).sort(), ['n1', 'n10', 'n20']);
  assert.deepEqual(hydrated['n1'], {
    selectedOptionId: 'opt_n2',
    confidenceTier: 'clear',
    primaryProb: 0.85,
    caseId: 'rcase-c4c9ee826f3a442b',
    caseVersion: 2,
    status: 'needs_review',
    trainingAuthorized: false,
    rationaleNote: '多实例缓存一致性更好',
  });
  assert.equal(hydrated['n10']?.confidenceTier, 'decisive');
  assert.equal(hydrated['n10']?.trainingAuthorized, true);
  assert.equal(hydrated['n20']?.confidenceTier, 'close_call');

  const pruned = hydrateWeighedIssueSelections(
    [makeCase({}), makeCase({ case_id: 'rcase-approved', dedup_key: 'ibis:diary-2026-10-06:n10', context_meta: { issue_node_id: 'n10' }, status: 'approved' })],
    { graph, aliveNodeIds: new Set(['n1', 'n2', 'n_manual']) },
  );
  assert.deepEqual(Object.keys(pruned), ['n1']);

  const sessionTs = readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  assert.match(sessionTs, /fetchRoutingCases\(\{\s*diaryId,\s*workflow:\s*'graph_choice'\s*\}/);
  assert.match(sessionTs, /hydrateWeighedIssueSelections\(/);
  assert.match(sessionTs, /touchedWeighedIssuesRef/);

  const stripTsx = readFileSync(new URL('./IbisWeighingStrip.tsx', import.meta.url), 'utf8');
  assert.match(stripTsx, /userTouchedRef/);
});
