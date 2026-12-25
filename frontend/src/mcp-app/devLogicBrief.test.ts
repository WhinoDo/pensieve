import assert from 'node:assert/strict';
import test from 'node:test';
import type { ThinkingGraphState } from '../features/thinking/types.ts';
import {
  analyzeBoardDevLogic,
  composeCodingAgentBrief,
  pickNextBlockerId,
} from './devLogicBrief.ts';

const SAMPLE_DEV_GRAPH: ThinkingGraphState = {
  nodes: [
    {
      id: 'root_req',
      kind: 'issue',
      dev_status: 'located',
      label: '消除插件画板列表全表 JSON 反序列化瓶颈',
      parent_id: null,
      stage: 'committed',
      note: '入口在 tools/pensieve_agent.py:1005',
    },
    {
      id: 'step_store',
      kind: 'fact',
      dev_status: 'located',
      label: 'LiteBoardStore.list_boards 读取完整 graph_json 与 body',
      parent_id: 'root_req',
      stage: 'committed',
      note: '定位 tools/pensieve_lite_store.py:783-805',
    },
    {
      id: 'blk_legacy',
      kind: 'issue',
      dev_status: 'open',
      label: '裸 SQL 插入的旧画板行 node_count 为 NULL 时不能误报 0',
      parent_id: 'step_store',
      stage: 'committed',
      note: '核验 tests/test_iter14_lite_sync_governance.py:88',
    },
    {
      id: 'pit_wal',
      kind: 'con',
      dev_status: 'pitfall',
      label: '桌面端以 mode=ro 并发读取副库，严禁持有排他锁阻塞同步',
      parent_id: 'step_store',
      stage: 'committed',
      note: '见 server/lite_sync.py:118',
    },
    {
      id: 'fm_comp',
      kind: 'formula',
      dev_status: 'verified',
      label: '标量列读取复杂度',
      latex: String.raw`T_{\text{list}}(B) = \mathcal{O}(B) \ll \mathcal{O}(B \cdot V)`,
      parent_id: 'root_req',
      stage: 'committed',
    },
    {
      id: 'blk_second',
      kind: 'ghost_question',
      dev_status: 'investigating',
      label: '主库 list_thinking_boards 是否同样存在末端检查点重复解析？',
      parent_id: 'root_req',
      stage: 'committed',
      note: '检查 server/thinking_graph.py:3977',
    },
  ],
  edges: [],
};

test('analyzeBoardDevLogic traces root-to-focus causal chain, collects branch pitfalls, and computes progress', () => {
  const analysis = analyzeBoardDevLogic(SAMPLE_DEV_GRAPH, 'blk_legacy', '双库画板摘要快路径');
  assert.equal(analysis.progress.blockerCount, 2);
  assert.equal(analysis.progress.pitfallCount, 1);
  assert.equal(analysis.progress.resolvedCount, 3);
  assert.equal(analysis.progress.completionPercent, 60);

  assert.deepEqual(
    analysis.causalChain.map((c) => c.node.id),
    ['root_req', 'step_store', 'blk_legacy'],
  );
  assert.equal(analysis.causalChain[1]?.anchors[0]?.canonical, 'tools/pensieve_lite_store.py:783-805');
  assert.deepEqual(
    analysis.branchPitfalls.map((p) => p.node.id),
    ['pit_wal'],
  );
});

test('pickNextBlockerId cycles deterministically across unresolved blockers', () => {
  const analysis = analyzeBoardDevLogic(SAMPLE_DEV_GRAPH, null, '攻关');
  const first = pickNextBlockerId(analysis.orderedBlockers, null);
  assert.equal(first, 'blk_legacy');
  const second = pickNextBlockerId(analysis.orderedBlockers, first);
  assert.equal(second, 'blk_second');
  const wrapped = pickNextBlockerId(analysis.orderedBlockers, second);
  assert.equal(wrapped, 'blk_legacy');
});

test('composeCodingAgentBrief formats high-signal briefs across root_cause, anti_pitfall_impl, and verification modes', () => {
  const analysis = analyzeBoardDevLogic(SAMPLE_DEV_GRAPH, 'blk_legacy', '双库画板摘要快路径');

  const implBrief = composeCodingAgentBrief(analysis, 'anti_pitfall_impl');
  assert.ok(implBrief.includes('[Pensieve 防坑实现简报] 双库画板摘要快路径'));
  assert.ok(implBrief.includes('tools/pensieve_lite_store.py:783-805'));
  assert.ok(implBrief.includes('🕳️ 桌面端以 mode=ro 并发读取副库'));
  assert.ok(implBrief.includes('T_{\\text{list}}(B)'));

  const verifyBrief = composeCodingAgentBrief(analysis, 'verification');
  assert.ok(verifyBrief.includes('- [ ] 🔴 [待解卡点] 裸 SQL 插入的旧画板行'));
  assert.ok(verifyBrief.includes('- [ ] 🔴 [待解卡点] 主库 list_thinking_boards'));
});
