import assert from 'node:assert/strict';
import test from 'node:test';
import {
  canCandidateOptionBePreferred,
  formatNodeForBodyInsertion,
  resolveCandidateCardActions,
  resolveFocusNodeKindConfig,
  resolveWheelAddNodePresets,
  resolveWheelDivergePresets,
} from './cardActions.ts';
import type { CardKind, ThinkingNode } from './types.ts';

function makeCandidate(kind: CardKind, overrides: Partial<ThinkingNode> = {}): ThinkingNode {
  return {
    id: `cand_${kind}`,
    kind,
    label: `测试${kind}节点`,
    parent_id: 'root_1',
    origin: 'ai_diverged',
    stage: 'candidate',
    ...overrides,
  };
}

test('resolveCandidateCardActions produces distinct per-kind options instead of uniform adopt + drill', () => {
  const issueActs = resolveCandidateCardActions(makeCandidate('issue'));
  assert.deepEqual(
    issueActs.map((a) => a.label),
    ['✓ 采纳', '🔀 探方案', '↘ 拆问题'],
  );
  assert.deepEqual(issueActs[1]?.intent, { type: 'adopt_and_diverge', mode: 'broad_explore' });

  const optionActs = resolveCandidateCardActions(makeCandidate('option'));
  assert.deepEqual(
    optionActs.map((a) => a.label),
    ['✓ 采纳', '★ 设为倾向', '⚡ 挑刺'],
  );
  assert.deepEqual(optionActs[1]?.intent, { type: 'adopt_and_prefer_option' });
  assert.deepEqual(optionActs[2]?.intent, { type: 'adopt_and_diverge', mode: 'challenge' });

  const conActs = resolveCandidateCardActions(makeCandidate('con'));
  assert.deepEqual(
    conActs.map((a) => a.label),
    ['✓ 采纳', '🛡 找预案', '🔍 查边界'],
  );
  assert.deepEqual(conActs[1]?.intent, { type: 'adopt_and_diverge', mode: 'actionize' });

  const proActs = resolveCandidateCardActions(makeCandidate('pro'));
  assert.deepEqual(
    proActs.map((a) => a.label),
    ['✓ 采纳', '⚡ 找反例', '📌 补依据'],
  );
  assert.deepEqual(proActs[1]?.intent, { type: 'adopt_and_diverge', mode: 'challenge' });

  const actionActs = resolveCandidateCardActions(makeCandidate('action'));
  assert.deepEqual(
    actionActs.map((a) => a.label),
    ['✓ 采纳', '📝 入正文', '▸ 拆步骤'],
  );
  assert.deepEqual(actionActs[1]?.intent, { type: 'adopt_and_insert_body' });
  assert.deepEqual(actionActs[2]?.intent, { type: 'adopt_and_diverge', mode: 'actionize' });

  const conclusionActs = resolveCandidateCardActions(makeCandidate('conclusion'));
  assert.deepEqual(
    conclusionActs.map((a) => a.label),
    ['✓ 采纳', '⚡ 审盲区', '▸ 转验证'],
  );
  assert.deepEqual(conclusionActs[1]?.intent, { type: 'adopt_and_diverge', mode: 'challenge' });

  const formulaActs = resolveCandidateCardActions(makeCandidate('formula', { latex: 'E=mc^2' }));
  assert.deepEqual(
    formulaActs.map((a) => a.label),
    ['✓ 采纳', '↘ 推下步', '⚡ 查前提'],
  );
  assert.deepEqual(formulaActs[1]?.intent, { type: 'adopt_and_diverge', mode: 'drill_down' });
});

test('candidate option from unpromoted reference respects personal dataset isolation fence', () => {
  const refOption = makeCandidate('option', { origin: 'reference' });
  assert.equal(canCandidateOptionBePreferred(refOption), false);
  const acts = resolveCandidateCardActions(refOption);
  assert.equal(acts.some((a) => a.intent.type === 'adopt_and_prefer_option'), false);
  assert.deepEqual(
    acts.map((a) => a.label),
    ['✓ 采纳', '▸ 拆步骤', '⚡ 挑刺'],
  );
});

test('fact and source candidates expose open_reference when reference document is attached', () => {
  const plainFactActs = resolveCandidateCardActions(makeCandidate('fact'), {
    canOpenReference: false,
  });
  assert.deepEqual(
    plainFactActs.map((a) => a.label),
    ['✓ 采纳', '↘ 挖机制', '🔀 推影响'],
  );

  const refFactActs = resolveCandidateCardActions(makeCandidate('fact', { origin: 'reference' }), {
    canOpenReference: true,
  });
  assert.deepEqual(
    refFactActs.map((a) => a.label),
    ['✓ 采纳', '📖 读原文', '↘ 挖机制'],
  );
  assert.deepEqual(refFactActs[1]?.intent, { type: 'open_reference' });

  const sourceActs = resolveCandidateCardActions(makeCandidate('source', { origin: 'reference' }), {
    canOpenReference: true,
  });
  assert.deepEqual(
    sourceActs.map((a) => a.label),
    ['✓ 采纳', '📖 读原文', '📚 提要点'],
  );
});

test('wheel presets and focus bar defaults adapt to card kind', () => {
  assert.equal(resolveWheelDivergePresets('issue')[0]?.mode, 'broad_explore');
  assert.equal(resolveWheelDivergePresets('conclusion')[0]?.mode, 'challenge');
  assert.equal(resolveWheelDivergePresets('formula')[0]?.mode, 'drill_down');
  assert.equal(resolveWheelDivergePresets('option')[0]?.mode, 'challenge');
  assert.equal(resolveWheelDivergePresets('con')[0]?.mode, 'actionize');
  assert.equal(resolveWheelDivergePresets('action')[0]?.mode, 'actionize');
  assert.equal(resolveWheelDivergePresets('source')[0]?.mode, 'drill_down');

  assert.equal(resolveWheelAddNodePresets('issue').defaultKind, 'option');
  assert.equal(resolveWheelAddNodePresets('conclusion').defaultKind, 'con');
  assert.equal(resolveWheelAddNodePresets('formula').defaultKind, 'formula');
  assert.equal(resolveWheelAddNodePresets('option').defaultKind, 'pro');
  assert.equal(resolveWheelAddNodePresets('con').defaultKind, 'action');
  assert.equal(resolveWheelAddNodePresets('action').defaultKind, 'action');
  assert.equal(resolveWheelAddNodePresets('fact').defaultKind, 'fact');

  const kinds: CardKind[] = ['issue', 'conclusion', 'formula', 'option', 'con', 'pro', 'action', 'fact', 'source'];
  for (const kind of kinds) {
    const cfg = resolveFocusNodeKindConfig(kind);
    assert.equal(cfg.modeChips[0]?.mode, cfg.defaultMode);
    assert.equal(
      cfg.modeChips.some((c) => c.mode === 'challenge' && c.label.includes('反例边界')),
      true,
      `expected challenge chip on ${kind} to preserve 反例边界 label`,
    );
  }
});

test('formatNodeForBodyInsertion formats action checkboxes idempotently', () => {
  assert.equal(
    formatNodeForBodyInsertion({
      id: 'a1',
      kind: 'action',
      label: '补跑小样本离线评测基准',
      parent_id: null,
    }),
    '- [ ] 补跑小样本离线评测基准',
  );
  assert.equal(
    formatNodeForBodyInsertion({
      id: 'a2',
      kind: 'action',
      label: '- [ ] 已有复选框前缀的行动',
      parent_id: null,
    }),
    '- [ ] 已有复选框前缀的行动',
  );
  assert.equal(
    formatNodeForBodyInsertion({
      id: 'f1',
      kind: 'formula',
      label: '质能方程',
      latex: 'E = mc^2',
      parent_id: null,
    }),
    '- 质能方程\n\n$$\nE = mc^2\n$$',
  );
});
