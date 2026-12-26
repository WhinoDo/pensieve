import assert from 'node:assert/strict';
import test from 'node:test';
import type { ThinkingGraphState } from '../features/thinking/types.ts';
import {
  appendComposeQuickPreset,
  buildComposeAgentMessageText,
  buildNodePillUiMeta,
  buildStagedModelContextBlocks,
  COMPOSE_QUICK_PRESETS,
  DEFAULT_COMPOSE_INSTRUCTION,
  EMPTY_STAGED_CONTEXT,
  pruneStagedContextForGraph,
  removeStagedNode,
  resolveAttachButtonPresentation,
  resolveComposeTargetNodes,
  stageDevBriefContext,
  toggleStagedNode,
  toggleStagedWholeBoard,
} from './contextBridge.ts';

const SAMPLE_GRAPH: ThinkingGraphState = {
  nodes: [
    {
      id: 'n_root',
      kind: 'issue',
      tag: '核心议题',
      icon: '🩺',
      dev_status: 'investigating',
      label: '插件对话桥接易误触且多卡附加互相覆盖',
      parent_id: null,
      stage: 'committed',
      note: '入口在 frontend/src/mcp-app/McpThinkingApp.tsx:1779',
    },
    {
      id: 'n_branch_a',
      kind: 'option',
      tag: '方案分支 A',
      icon: '📎',
      dev_status: 'located',
      label: '维护 stagedNodeIds 多卡队列映射为独立 Context Pill',
      parent_id: 'n_root',
      stage: 'committed',
      note: '定位 frontend/src/mcp-app/contextBridge.ts:190-245',
    },
    {
      id: 'n_formula',
      kind: 'formula',
      tag: '视野增益',
      icon: '∑',
      label: '图谱视图折叠重复搜索筛选行释放纵向画布空间',
      parent_id: 'n_root',
      stage: 'committed',
      latex: String.raw`\Delta H_{\text{canvas}} \approx +72\,\text{px}`,
    },
    {
      id: 'n_cand',
      kind: 'conclusion',
      label: '未确认虚线候选不计入全图默认附加',
      parent_id: 'n_root',
      stage: 'candidate',
    },
  ],
  edges: [
    { id: 'e1', from: 'n_root', to: 'n_branch_a', relation: '推导', edge_kind: 'tree' },
    { id: 'e2', from: 'n_root', to: 'n_formula', relation: '量化', edge_kind: 'tree' },
  ],
};

test('multi-card staging accumulates multiple independent Context Pill blocks with label + tooltip description', () => {
  const step1 = toggleStagedNode(EMPTY_STAGED_CONTEXT, 'n_branch_a');
  assert.equal(step1.action, 'added');
  assert.deepEqual(step1.next.nodeIds, ['n_branch_a']);

  // Button label when selecting a second unstaged card becomes "📎 追加进输入框 (1)"
  const btnForSecond = resolveAttachButtonPresentation(SAMPLE_GRAPH.nodes[2]!, step1.next);
  assert.equal(btnForSecond.label, '📎 追加进输入框 (1)');
  assert.equal(btnForSecond.isStaged, false);

  // Stage second card across another branch: preserves first card instead of overwriting
  const step2 = toggleStagedNode(step1.next, 'n_formula');
  assert.equal(step2.action, 'added');
  assert.deepEqual(step2.next.nodeIds, ['n_branch_a', 'n_formula']);

  // Selecting an already-staged card shows "✓ 已在输入框 · 移出"
  const btnForAlreadyStaged = resolveAttachButtonPresentation(SAMPLE_GRAPH.nodes[1]!, step2.next);
  assert.equal(btnForAlreadyStaged.label, '✓ 已在输入框 · 移出');
  assert.equal(btnForAlreadyStaged.isStaged, true);

  const blocks = buildStagedModelContextBlocks({
    staged: step2.next,
    graph: SAMPLE_GRAPH,
    boardTitle: '插件交互升级验收画板',
  });
  assert.equal(blocks.length, 2);

  const pill0 = blocks[0]!._meta['com.google.antigravity/ui'];
  assert.ok(pill0.label.startsWith('Pensieve · 📎 '));
  assert.ok(pill0.description?.includes('[方案分支 A · 🔵已定位]'));
  assert.ok(pill0.description?.includes('contextBridge.ts:190-245'));
  assert.ok(blocks[0]!.text.includes('上游因果链：插件对话桥接易误触且多卡附加互相覆盖 ➔ 维护 stagedNodeIds 多卡队列映射为独立 Context Pill'));

  const pill1 = blocks[1]!._meta['com.google.antigravity/ui'];
  assert.ok(pill1.label.startsWith('Pensieve · ∑ '));
  assert.ok(pill1.description?.includes('公式: \\Delta H_{\\text{canvas}}'));

  // Removing one card leaves the other intact
  const afterRemove = removeStagedNode(step2.next, 'n_branch_a');
  assert.deepEqual(afterRemove.nodeIds, ['n_formula']);
});

test('whole-board and dev-brief staging exclude unconfirmed candidates and prune cleanly on deletion', () => {
  const wb = toggleStagedWholeBoard(EMPTY_STAGED_CONTEXT);
  assert.equal(wb.action, 'added');
  assert.equal(wb.next.wholeBoard, true);
  assert.equal(
    resolveAttachButtonPresentation(null, wb.next).label,
    '✓ 全图已在输入框 · 移出',
  );

  const wbBlocks = buildStagedModelContextBlocks({
    staged: wb.next,
    graph: SAMPLE_GRAPH,
    boardTitle: '插件交互升级验收画板',
  });
  assert.equal(wbBlocks.length, 1);
  assert.ok(wbBlocks[0]!._meta['com.google.antigravity/ui'].label.includes('全图(3卡)'));
  assert.ok(!wbBlocks[0]!.text.includes('未确认虚线候选'));

  // Injecting dev brief replaces card staging with brief pill metadata
  const briefState = stageDevBriefContext('anti_pitfall_impl');
  const briefBlocks = buildStagedModelContextBlocks({
    staged: briefState,
    graph: SAMPLE_GRAPH,
    boardTitle: '插件交互升级验收画板',
    compiledDevBrief: '[Pensieve 防坑实现简报]\n1. 保持零 any',
  });
  assert.equal(briefBlocks.length, 1);
  assert.equal(
    briefBlocks[0]!._meta['com.google.antigravity/ui'].label,
    'Pensieve · 🛠️ 防坑实现简报',
  );
  assert.ok(briefBlocks[0]!._meta['com.google.antigravity/ui'].description?.includes('踩坑护栏'));

  // Deleting a staged node prunes it from the staged queue automatically
  const twoStaged = { nodeIds: ['n_branch_a', 'n_deleted'], wholeBoard: false, briefMode: null };
  const pruned = pruneStagedContextForGraph(twoStaged, SAMPLE_GRAPH);
  assert.deepEqual(pruned.nodeIds, ['n_branch_a']);
});

test('compose message builder combines staged + selected causal context with custom user instruction', () => {
  const staged = { nodeIds: ['n_branch_a'], wholeBoard: false, briefMode: null };
  const targets = resolveComposeTargetNodes(SAMPLE_GRAPH.nodes[2]!, staged, SAMPLE_GRAPH);
  assert.deepEqual(
    targets.map((n) => n.id),
    ['n_branch_a', 'n_formula'],
  );

  const msg = buildComposeAgentMessageText({
    targetNodes: targets,
    boardTitle: '插件交互升级验收画板',
    graph: SAMPLE_GRAPH,
    userNote: '请重点检查输入法 IME composing 状态下的回车保护。',
  });
  assert.ok(msg.includes('# 来自 Pensieve 思考画板：插件交互升级验收画板'));
  assert.ok(msg.includes('维护 stagedNodeIds 多卡队列映射为独立 Context Pill'));
  assert.ok(msg.includes('图谱视图折叠重复搜索筛选行释放纵向画布空间'));
  assert.ok(msg.endsWith('请重点检查输入法 IME composing 状态下的回车保护。'));

  const meta = buildNodePillUiMeta(SAMPLE_GRAPH.nodes[0]!, '画板A');
  assert.ok(meta.description?.includes('McpThinkingApp.tsx:1779'));
});

test('compose quick presets stay idempotent on double-click and whitespace-only note falls back cleanly', () => {
  const p0 = COMPOSE_QUICK_PRESETS[0]!.promptText;
  const p2 = COMPOSE_QUICK_PRESETS[2]!.promptText;

  // 连点同一枚快捷芯片保持幂等，不重复堆叠相同指令
  const once = appendComposeQuickPreset('', p2);
  assert.equal(once, p2);
  const twice = appendComposeQuickPreset(once, p2);
  assert.equal(twice, p2);

  // 点击不同芯片按换行依次组合，再次点击已有芯片仍幂等
  const combined = appendComposeQuickPreset(twice, p0);
  assert.equal(combined, `${p2}\n${p0}`);
  assert.equal(appendComposeQuickPreset(combined, p2), combined);

  // 纯空白附言回退到默认指令，避免发送尾随空段
  const fallbackMsg = buildComposeAgentMessageText({
    targetNodes: [SAMPLE_GRAPH.nodes[0]!],
    boardTitle: '边界回归画板',
    graph: SAMPLE_GRAPH,
    userNote: '   \n\t  ',
  });
  assert.ok(fallbackMsg.endsWith(DEFAULT_COMPOSE_INSTRUCTION));

  // 已入队节点若已全部从图谱删除且未选中新节点，目标集安全收敛为空数组
  assert.deepEqual(
    resolveComposeTargetNodes(
      null,
      { nodeIds: ['ghost_removed'], wholeBoard: false, briefMode: null },
      SAMPLE_GRAPH,
    ),
    [],
  );
});
