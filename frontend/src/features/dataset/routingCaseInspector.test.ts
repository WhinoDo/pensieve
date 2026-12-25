import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { RoutingCaseItem } from '../thinking/types.ts';
import {
  computeClientRoutingSummary,
  extractRoutingCaseContextPreview,
  parseAgentJevPreviewSamples,
  summarizeMergedExportExclusions,
} from './routingCaseInspector.ts';

function makeRoutingCase(overrides: Partial<RoutingCaseItem> = {}): RoutingCaseItem {
  return {
    case_id: 'rcase-1',
    owner_id: 'pensieve',
    diary_id: 'board-arch-01',
    revision_id: null,
    ckpt_id: 'ckpt-1',
    group_id: 'diary-board-arch-01',
    dedup_key: 'esc:board-arch-01:n1:challenge',
    workflow: 'thinking_gate',
    signal_kind: 'wheel_diverge_escalation',
    title: '挑战节点：RadixAttention 缓存前缀对齐边界',
    source_title: '画板《SGLang 双模型架构》',
    source_route: '/write?board=board-arch-01&focus_node=n1',
    source_node_ids: ['n1'],
    evidence: [{ start: 12, end: 32, quote: '历史检查点字节永不改写以保护前缀树命中率', source_type: 'diary_body' }],
    state: { added_text: '评估前缀对齐在多分支回退时的显存开销' },
    questions: {
      complexity: { type: 'score', instructions: '复杂度', criteria: ['1', '2', '3', '4', '5'] },
      thinking_move: { type: 'choice', instructions: '动作', criteria: { weighing: '权衡', branching: '发散' } },
    },
    gold: {
      complexity: { answer: 4, probabilities: { '3': 0.32, '4': 0.68 } },
      thinking_move: { answer: 'weighing', probabilities: { weighing: 0.85, branching: 0.15 } },
    },
    gate_prediction: { complexity: 2 },
    generator_model: 'Qwen3-4B-FP8',
    generator_tier: 'weak',
    review_mode: 'standard',
    default_batch_selected: true,
    retract_reason: null,
    prune_resolution: null,
    context_meta: {},
    disagreement_score: 0.72,
    status: 'approved',
    training_authorized: true,
    case_version: 2,
    created_at: '2026-12-25T10:00:00Z',
    updated_at: '2026-12-25T10:05:00Z',
    ...overrides,
  };
}

describe('routingCaseInspector', () => {
  it('computes client routing summary matching backend question types and authorization buckets', () => {
    const cases: RoutingCaseItem[] = [
      makeRoutingCase(),
      makeRoutingCase({
        case_id: 'rcase-2',
        diary_id: 'board-arch-02',
        group_id: 'diary-board-arch-02',
        signal_kind: 'wheel_noise_prune',
        review_mode: 'prune_disambiguate',
        status: 'needs_review',
        training_authorized: false,
        disagreement_score: 0.8,
        questions: { should_update: { type: 'noul', instructions: '是否出卡' } },
      }),
      makeRoutingCase({
        case_id: 'rcase-3',
        diary_id: 'board-arch-02',
        group_id: 'diary-board-arch-02',
        workflow: 'sidecar_rag',
        signal_kind: 'sidecar_pin',
        generator_tier: 'strong',
        status: 'approved',
        training_authorized: false,
        disagreement_score: 0.06,
        questions: {
          rel: { type: 'noul', instructions: '相关' },
          tag: { type: 'choice', instructions: '标签', criteria: { view_shift: '演进' } },
        },
      }),
    ];

    const summary = computeClientRoutingSummary(cases);
    assert.equal(summary.total, 3);
    assert.equal(summary.group_count, 2);
    assert.equal(summary.authorized_count, 1);
    assert.equal(summary.authorized_group_count, 1);
    assert.equal(summary.noise_prune_pending_count, 1);
    assert.equal(summary.weak_generator_count, 2);
    assert.equal(summary.high_disagreement_count, 2);
    assert.equal(summary.aligned_count, 1);
    assert.deepEqual(summary.question_types, { choice: 2, score: 1, noul: 2 });
    assert.deepEqual(summary.authorized_question_types, { choice: 1, score: 1, noul: 0 });
  });

  it('extracts inline evidence and pre-decision context across workflows', () => {
    const prunePreview = extractRoutingCaseContextPreview(
      makeRoutingCase({ signal_kind: 'wheel_noise_prune' }),
    );
    assert.equal(prunePreview.kindLabel, '删卡对应原文证据');
    assert.equal(prunePreview.primaryQuote, '历史检查点字节永不改写以保护前缀树命中率');
    assert.equal(prunePreview.secondaryMeta, '原文切片 [12..32)');

    const ragPreview = extractRoutingCaseContextPreview(
      makeRoutingCase({
        workflow: 'sidecar_rag',
        signal_kind: 'sidecar_pin',
        evidence: [],
        state: {
          query: '正在评估离线插件副库与桌面端同步冲突合流策略',
          candidate: {
            title: '三路图谱并集笔记',
            snippet: '保留桌面端 x/y 固定坐标并按 Unicode 码点重锚定正文证据区间。',
          },
        },
      }),
    );
    assert.match(ragPreview.primaryQuote ?? '', /三路图谱并集笔记/);
    assert.match(ragPreview.secondaryMeta ?? '', /触发语境/);
  });

  it('aggregates merged export exclusions and formats AgentJev sample rows', () => {
    const buckets = summarizeMergedExportExclusions({
      exclusions: [
        { case_id: 'rc-a', source: 'routing_case', reasons: ['training_not_authorized'] },
        { case_id: 'rc-b', source: 'routing_case', reasons: ['training_not_authorized'] },
        { case_id: 'jc-1', source: 'judgment_case', reasons: ['duplicate_state_across_groups'] },
      ],
    });
    assert.equal(buckets.length, 2);
    assert.equal(buckets[0]?.reasonCode, 'training_not_authorized');
    assert.equal(buckets[0]?.count, 2);
    assert.equal(buckets[1]?.reasonCode, 'duplicate_state_across_groups');

    const samples = parseAgentJevPreviewSamples([
      {
        id: 'rc-ok-1',
        group_id: 'diary-d1',
        workflow: 'thinking_gate',
        state: '{"task":"thinking_gate"}',
        questions: '{"should_update":{"type":"noul"}}',
        gold: '{"should_update":{"answer":false}}',
      },
    ]);
    assert.equal(samples.length, 1);
    assert.match(samples[0]?.formattedJson ?? '', /"task": "thinking_gate"/);
  });
});
