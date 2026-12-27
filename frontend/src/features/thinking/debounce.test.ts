import assert from 'node:assert/strict';
import test from 'node:test';
import {
  DEBOUNCE_CLOSED_MS,
  DEBOUNCE_CLOUD_CLOSED_MS,
  DEBOUNCE_CLOUD_OPEN_CLAUSE_MS,
  DEBOUNCE_OPEN_CLAUSE_MS,
  computeThinkingDebounceMs,
  shouldDeferCloudIncrementalSync,
} from './debounce.ts';

test('computeThinkingDebounceMs keeps 420ms/1200ms on local/hybrid and widens to 1200ms/2000ms on cloud_api', () => {
  const closedSentence = '本地 SGLang 双模型负责日常实时拆解。';
  const openClause = '我目前在权衡包括';

  // 本地与本地主模型混合态保持极速 420ms / 1200ms 零退化
  assert.equal(computeThinkingDebounceMs(closedSentence), DEBOUNCE_CLOSED_MS);
  assert.equal(computeThinkingDebounceMs(openClause), DEBOUNCE_OPEN_CLAUSE_MS);
  assert.equal(
    computeThinkingDebounceMs(closedSentence, { runtimeMode: 'local_sglang', primaryIsLocal: true }),
    420,
  );
  assert.equal(
    computeThinkingDebounceMs(closedSentence, { runtimeMode: 'hybrid', primaryIsLocal: true }),
    420,
  );

  // 纯云端 API 或云端主模型混合态自动放宽到 1200ms / 2000ms
  assert.equal(
    computeThinkingDebounceMs(closedSentence, { runtimeMode: 'cloud_api', primaryIsLocal: false }),
    DEBOUNCE_CLOUD_CLOSED_MS,
  );
  assert.equal(
    computeThinkingDebounceMs(openClause, { runtimeMode: 'cloud_api', primaryIsLocal: false }),
    DEBOUNCE_CLOUD_OPEN_CLAUSE_MS,
  );
  assert.equal(
    computeThinkingDebounceMs(closedSentence, { runtimeMode: 'hybrid', primaryIsLocal: false }),
    1200,
  );

  // 空串统一维持 350ms 本地快速清场
  assert.equal(
    computeThinkingDebounceMs('   ', { runtimeMode: 'cloud_api', primaryIsLocal: false }),
    350,
  );
});

test('shouldDeferCloudIncrementalSync throttles tiny mid-sentence cloud appends without delaying local or deletions', () => {
  const cloudHint = { runtimeMode: 'cloud_api' as const, primaryIsLocal: false };
  const localHint = { runtimeMode: 'local_sglang' as const, primaryIsLocal: true };

  // 本地模式恒不节流
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '已写完第一段。补充两',
      addedChars: 2,
      hasExistingNodes: true,
      hasRemovalOrEdit: false,
      canRestoreTombstone: false,
      hint: localHint,
    }),
    false,
  );

  // 云端模式：已有画布下句中仅敲 2-3 字时暂缓发包
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '已写完第一段。补充两',
      addedChars: 3,
      hasExistingNodes: true,
      hasRemovalOrEdit: false,
      canRestoreTombstone: false,
      hint: cloudHint,
    }),
    true,
  );

  // 云端模式：达到 4 字、或补齐句末标点（>=2 字）、或首次建图/删改/墓碑复活均放行
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '已写完第一段。补充四个字',
      addedChars: 4,
      hasExistingNodes: true,
      hasRemovalOrEdit: false,
      canRestoreTombstone: false,
      hint: cloudHint,
    }),
    false,
  );
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '已写完第一段。好。',
      addedChars: 2,
      hasExistingNodes: true,
      hasRemovalOrEdit: false,
      canRestoreTombstone: false,
      hint: cloudHint,
    }),
    false,
  );
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '首段测试',
      addedChars: 2,
      hasExistingNodes: false,
      hasRemovalOrEdit: false,
      canRestoreTombstone: false,
      hint: cloudHint,
    }),
    false,
  );
  assert.equal(
    shouldDeferCloudIncrementalSync({
      text: '已删改正文',
      addedChars: 1,
      hasExistingNodes: true,
      hasRemovalOrEdit: true,
      canRestoreTombstone: false,
      hint: cloudHint,
    }),
    false,
  );
});

test('computeThinkingDebounceMs treats open verb-complement endings like 迁移到/切换至/改为 as incomplete open clauses', () => {
  const openMigrate = '为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到';
  const openSwitch = '为了减少单点故障风险，我们准备将核心读写链路切换至';
  const openChange = '为了降低维护成本，我们决定把配置存储格式改为';
  const validClosed = '这个核心缓存迁移方案下周就能正式落地';

  assert.equal(computeThinkingDebounceMs(openMigrate), DEBOUNCE_OPEN_CLAUSE_MS);
  assert.equal(computeThinkingDebounceMs(openSwitch), DEBOUNCE_OPEN_CLAUSE_MS);
  assert.equal(computeThinkingDebounceMs(openChange), DEBOUNCE_OPEN_CLAUSE_MS);
  assert.equal(
    computeThinkingDebounceMs(openMigrate, { runtimeMode: 'cloud_api', primaryIsLocal: false }),
    DEBOUNCE_CLOUD_OPEN_CLAUSE_MS,
  );
  assert.equal(computeThinkingDebounceMs(validClosed), DEBOUNCE_CLOSED_MS);
});
