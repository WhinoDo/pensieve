import assert from 'node:assert/strict';
import test from 'node:test';
import {
  PROFILE_PREFIX_MAX_CHARS,
  buildCandidateCardFromSidecarPreview,
  compileLiveProfilePreview,
  inspectSidecarProvenance,
} from './memoryGovernance.ts';

test('compileLiveProfilePreview mirrors backend deterministic sorting, glossary dedup, and 650-char truncation', () => {
  const paused = compileLiveProfilePreview({
    enabled: false,
    roleContext: '系统架构师',
    glossary: [{ term: 'FDE', definition: '驻场工程师' }],
    splittingPrefs: '先结论后证据',
    autoMergeMemories: true,
    confirmedMemories: [{ id: 'm1', kind: 'fact', text: '专注本地优先推理' }],
  });
  assert.equal(paused.compiled, '');
  assert.equal(paused.usedChars, 0);

  const active = compileLiveProfilePreview({
    enabled: true,
    roleContext: '  负责 SGLang 双模型推理优化  \n\n  关注延迟与显存  ',
    glossary: [
      { term: 'Radix', definition: '树状前缀缓存' },
      { term: 'radix', definition: '重复大小写应去重' },
      { term: 'AgentJev', definition: '' },
    ],
    splittingPrefs: '技术复盘按 现象→根因→验证 拆解',
    autoMergeMemories: true,
    confirmedMemories: [
      { id: 'item_b', kind: 'preference', text: '偏好简洁零膨胀工具' },
      { id: 'item_a', kind: 'fact', text: '主力开发机配备 48GB 显存' },
    ],
  });
  assert.equal(active.truncated, false);
  assert.ok(active.compiled.includes('常用术语表：Radix（树状前缀缓存）；AgentJev'));
  // (kind, id) 稳定排序：fact 在 preference 前
  assert.ok(
    active.compiled.includes(
      '已确认的长期个人事实与偏好：主力开发机配备 48GB 显存；偏好简洁零膨胀工具',
    ),
  );

  const huge = compileLiveProfilePreview({
    enabled: true,
    roleContext: '架构上下文'.repeat(80),
    glossary: [],
    splittingPrefs: '拆解粒度要求'.repeat(80),
    autoMergeMemories: false,
    confirmedMemories: [],
  });
  assert.equal(huge.truncated, true);
  assert.ok(huge.usedChars <= PROFILE_PREFIX_MAX_CHARS);
  assert.ok(huge.compiled.endsWith('…'));
});

test('inspectSidecarProvenance resolves extended excerpt and source jump actions across 3 memory tracks', () => {
  const inboxInfo = inspectSidecarProvenance({
    source_type: 'inbox_document',
    source_id: 'doc_radix_01',
    snippet: '…旁路历史检索未点击引入前绝不拼入主提示词…',
    metadata: {
      kb_mode: 'sidecar',
      heading: '3. 旁路隔离不变量',
      full_excerpt:
        '第三节详细论证：旁路历史检索未点击引入前绝不拼入主提示词，从而保护已固化检查点的前缀字节恒等。',
    },
  });
  assert.equal(inboxInfo.hasExtendedExcerpt, true);
  assert.equal(inboxInfo.kbModeLabel, '仅旁路');
  assert.equal(inboxInfo.heading, '3. 旁路隔离不变量');
  assert.deepEqual(inboxInfo.action, {
    kind: 'reader',
    docId: 'doc_radix_01',
    label: '📖 阅读原文',
    highlightQuote: '旁路历史检索未点击引入前绝不拼入主提示词',
  });

  const diaryInfo = inspectSidecarProvenance({
    source_type: 'diary_revision',
    source_id: 'rev_20261118',
    snippet: '上次压测发现全表扫描导致尾延迟抖动',
    metadata: { diary_date: '2026-11-18' },
  });
  assert.equal(diaryInfo.hasExtendedExcerpt, false);
  assert.deepEqual(diaryInfo.action, {
    kind: 'route',
    route: '/write?date=2026-11-18',
    label: '↗ 2026-11-18 日记',
  });

  const itemInfo = inspectSidecarProvenance({
    source_type: 'dataset_item',
    source_id: 'item_01',
    snippet: '坚持个人思考数据零静默入训',
  });
  assert.deepEqual(itemInfo.action, {
    kind: 'route',
    route: '/answer',
    label: '↗ 已沉淀条目',
  });
});

test('buildCandidateCardFromSidecarPreview emits restrained candidate card specs', () => {
  const spec = buildCandidateCardFromSidecarPreview({
    ref_id: 'diary:rev_99',
    source_type: 'diary_revision',
    source_id: 'rev_99',
    title: '2026-12-01 日记定稿',
    snippet: '…把高频元数据校验改成只读快照标量水位后锁竞争归零…',
    full_excerpt: '完整复盘：把高频元数据校验改成只读快照标量水位后锁竞争归零，吞吐提升显著。',
    score: 0.89,
    created_at: '2026-12-01T10:00:00Z',
    diary_date: '2026-12-01',
  });
  assert.equal(spec.kind, 'fact');
  assert.equal(spec.tag, '2026-12-01 经验');
  assert.equal(spec.icon, '🕰️');
  assert.ok(!spec.label.startsWith('…'));
});
