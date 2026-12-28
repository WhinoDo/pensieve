import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  computeCellSpans,
  createThinkingCell,
  pruneGraphForCellChange,
  serializeCells,
} from '../writing/thinkingCells.ts';
import {
  areNormalizedTextsCharEquivalent,
  capturePrunedTombstones,
  detectTextDeletion,
  hasMatchingPrunedTombstone,
  isEvidenceQuoteSupported,
  needsWhitespaceReanchorPersist,
  normalizeForEvidenceMatch,
  pruneGraphForText,
  restoreGraphFromTombstones,
  TOMBSTONE_TTL_MS,
} from './prune.ts';
import { isPersonalEligibleNode } from './routingSampling.ts';
import {
  applyGraphOpClient,
  buildEditorBackdropSegments,
  extractGhostSkeletonPrefix,
  resolveGhostInputSlots,
  resolveGhostPromptInBody,
  serializeGraphForWire,
  updateNodeFieldsClient,
  type PinnedPositionMap,
  type ThinkingGraphState,
} from './types.ts';

test('detectTextDeletion distinguishes append, typos, pure deletion, and equal/longer in-place replacement', () => {
  const base = '核心问题：部署架构选型。\n方案 A：调用云端接口省事但成本很高。';

  // 1) 纯末尾追加：不触发删改
  const appendDiff = detectTextDeletion(base, `${base}\n另外需要支持断网离线。`);
  assert.equal(appendDiff.hasRemovalOrEdit, false);
  assert.equal(appendDiff.hasSubstantialRemoval, false);
  assert.equal(appendDiff.pureDeletion, false);

  // 2) 改 2 个错字：非实质删改
  const typoDiff = detectTextDeletion(
    '方案 B：前端按引用即时剪枝配合后端语义对账。',
    '方案 B：前端按饮用即时剪枝配合后端语意对账。',
  );
  assert.equal(typoDiff.hasRemovalOrEdit, true);
  assert.equal(typoDiff.removedChars, 2);
  assert.equal(typoDiff.hasSubstantialRemoval, false);
  assert.equal(typoDiff.pureDeletion, false);

  // 3) 纯删减一整句
  const delDiff = detectTextDeletion(base, '核心问题：部署架构选型。');
  assert.equal(delDiff.hasRemovalOrEdit, true);
  assert.equal(delDiff.hasSubstantialRemoval, true);
  assert.equal(delDiff.pureDeletion, true);
  assert.ok(delDiff.removedChars >= 12);

  // 4) 原地等长/变长覆盖替换（删 A 写 B，净字数变长 netRemovedChars == 0）：精准识别实质替换
  const replaceDiff = detectTextDeletion(
    base,
    '核心问题：部署架构选型。\n方案 B：完全改用本地 SGLang 双端口流式推理，零外网依赖且延迟极低。',
  );
  assert.equal(replaceDiff.netRemovedChars, 0);
  assert.equal(replaceDiff.hasRemovalOrEdit, true);
  assert.equal(replaceDiff.hasSubstantialRemoval, true);
  assert.equal(replaceDiff.pureDeletion, false);
  assert.ok(replaceDiff.removedChars >= 10);
  assert.ok(replaceDiff.addedChars >= 20);
});

test('tombstone restores pruned node with original id, pinned position, collapsed state, and cascaded ghost on Cmd+Z and cut-paste relocation', () => {
  const s1 = '核心问题：如何让思考图谱与正文删减保持同步？';
  const s2 = '方案 B：本地零延迟剪枝配合决策网关对账。';
  const s3 = '风险是每次删字都全图重绘会导致严重卡顿闪烁。';
  const fullBody = `${s1}\n${s2}\n${s3}`;
  const shortBody = `${s1}\n${s2}`;

  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '思考图谱删减同步',
        parent_id: null,
        evidence: { start: 0, end: s1.length, quote: s1 },
      },
      {
        id: 'n2',
        kind: 'option',
        label: '本地剪枝配决策网关',
        parent_id: 'n1',
        evidence: { start: s1.length + 1, end: s1.length + 1 + s2.length, quote: s2 },
      },
      {
        id: 'n3',
        kind: 'con',
        label: '全图重绘卡顿闪烁',
        parent_id: 'n2',
        evidence: {
          start: s1.length + s2.length + 2,
          end: fullBody.length,
          quote: s3,
        },
        collapsed: true,
      },
      {
        id: 'g3',
        kind: 'ghost_question',
        label: '待思考：如何避免撤销丢坐标？',
        parent_id: 'n3',
      },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '方案' },
      { id: 'e23', from: 'n2', to: 'n3', relation: '风险' },
      { id: 'e3g', from: 'n3', to: 'g3', relation: '盲点' },
    ],
  };
  const pinned: PinnedPositionMap = { n3: { x: 420, y: 260 } };
  const collapsed = new Set<string>(['n3']);

  // 1) 删除 s3：本地即时剪枝 n3 及级联盲点 g3，并写入 20 秒墓碑
  const pruned = pruneGraphForText(graph, shortBody);
  assert.equal(pruned.changed, true);
  assert.deepEqual(new Set(pruned.removedNodeIds), new Set(['n3', 'g3']));
  assert.deepEqual(
    pruned.graph.nodes.map((n) => n.id),
    ['n1', 'n2'],
  );

  const t0 = 10_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: pinned,
    prevCollapsed: collapsed,
    removedNodeIds: pruned.removedNodeIds,
    prevBody: fullBody,
    clearAllBatch: false,
    nowMs: t0,
  });
  assert.equal(tombstones.length, 1);
  assert.equal(tombstones[0]?.node.id, 'n3');
  assert.deepEqual(tombstones[0]?.pinnedPos, { x: 420, y: 260 });
  assert.equal(tombstones[0]?.cascadedNodes.length, 1);
  assert.equal(tombstones[0]?.cascadedNodes[0]?.node.id, 'g3');

  // 2) 5 秒后 Cmd+X -> Cmd+V 将 s3 粘贴到文档开头：原 ID、手调坐标、折叠态、附属盲点均复活且重锚到 0，fullyCovered=true
  const relocatedBody = `${s3}\n${s1}\n${s2}`;
  assert.equal(
    areNormalizedTextsCharEquivalent(
      normalizeForEvidenceMatch(relocatedBody),
      normalizeForEvidenceMatch(fullBody),
    ),
    true,
  );
  assert.equal(hasMatchingPrunedTombstone(tombstones, pruned.graph, relocatedBody, t0 + 5_000), true);

  const restored = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: relocatedBody,
    tombstones,
    nowMs: t0 + 5_000,
  });
  assert.equal(restored.changed, true);
  assert.equal(restored.fullyCovered, true);
  assert.deepEqual(new Set(restored.restoredNodeIds), new Set(['n3', 'g3']));
  assert.deepEqual(restored.pinnedPositions.n3, { x: 420, y: 260 });
  assert.equal(restored.collapsedNodeIds.has('n3'), true);
  const restoredN3 = restored.graph.nodes.find((n) => n.id === 'n3');
  assert.equal(restoredN3?.parent_id, 'n2');
  assert.equal(restoredN3?.evidence?.start, 0);
  assert.equal(restoredN3?.evidence?.end, s3.length);
  const restoredN1 = restored.graph.nodes.find((n) => n.id === 'n1');
  assert.equal(restoredN1?.evidence?.start, s3.length + 1);
  assert.ok(restored.graph.edges.some((e) => e.from === 'n2' && e.to === 'n3'));
  assert.ok(restored.graph.edges.some((e) => e.from === 'n3' && e.to === 'g3'));
  assert.equal(restored.remainingTombstones.length, 0);

  // 3) 若恢复 s3 的同时又写了新句子 s4：n3 照样复活，但 fullyCovered=false 以允许后端增量生成 s4
  const restoredPlusNew = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: `${fullBody}\n新增结论：同时引入 0.6B 零输出逐卡判别。`,
    tombstones,
    nowMs: t0 + 6_000,
  });
  assert.equal(restoredPlusNew.changed, true);
  assert.equal(restoredPlusNew.fullyCovered, false);
  assert.ok(restoredPlusNew.restoredNodeIds.includes('n3'));

  // 4) 超过 20 秒 TTL 自动过期不再复活
  const expired = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: fullBody,
    tombstones,
    nowMs: t0 + TOMBSTONE_TTL_MS + 1,
  });
  assert.equal(expired.changed, false);
  assert.equal(expired.remainingTombstones.length, 0);
});

test('clear-all tombstone restores inductive body nodes on Cmd+Z while keeping non-body nodes untouched', () => {
  const body = '核心问题：如何让本地写作更流畅？\n另外要注意断网回退体验。';
  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '本地写作流畅度',
        parent_id: null,
        evidence: { start: 0, end: 16, quote: '核心问题：如何让本地写作更流畅？' },
      },
      {
        id: 'n_ind',
        kind: 'fact',
        label: '需保障断网离线回退',
        parent_id: 'n1',
      },
      {
        id: 'n_ref',
        kind: 'source',
        label: '离线架构文档',
        parent_id: 'n1',
        origin: 'reference',
      },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n_ind', relation: '约束' },
      { id: 'e2', from: 'n1', to: 'n_ref', relation: '文献', edge_kind: 'reference_link' },
    ],
  };

  // 清空正文：仅移除 body 节点，保留文献源节点
  const cleared = pruneGraphForText(graph, '');
  assert.deepEqual(
    cleared.graph.nodes.map((n) => n.id),
    ['n_ref'],
  );
  assert.deepEqual(new Set(cleared.removedNodeIds), new Set(['n1', 'n_ind']));

  const t0 = 50_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: { n_ind: { x: 200, y: 180 } },
    prevCollapsed: new Set(),
    removedNodeIds: cleared.removedNodeIds,
    prevBody: body,
    clearAllBatch: true,
    nowMs: t0,
  });

  // Cmd+Z 恢复正文：带 quote 的 n1 与无 quote 归纳卡 n_ind 一并复活，且 fullyCovered=true
  const undone = restoreGraphFromTombstones({
    graph: cleared.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: body,
    tombstones,
    nowMs: t0 + 3_000,
  });
  assert.equal(undone.changed, true);
  assert.equal(undone.fullyCovered, true);
  assert.deepEqual(
    new Set(undone.graph.nodes.map((n) => n.id)),
    new Set(['n1', 'n_ind', 'n_ref']),
  );
  assert.deepEqual(undone.pinnedPositions.n_ind, { x: 200, y: 180 });

  // 清空后 20s 内重新输入不同话题（即便局部撞上 5+ 字或 1-2 字编辑距离），严禁从 clearAllBatch 墓碑误复活带 quote 的旧卡
  const unrelatedNewBody = '今天改写新话题：如何让本地写作更流畅，顺便调研向量库。';
  assert.equal(hasMatchingPrunedTombstone(tombstones, cleared.graph, unrelatedNewBody, t0 + 2_000), false);
  const noGhostRestore = restoreGraphFromTombstones({
    graph: cleared.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: unrelatedNewBody,
    tombstones,
    nowMs: t0 + 2_000,
  });
  assert.equal(noGhostRestore.changed, false);
  assert.deepEqual(
    noGhostRestore.graph.nodes.map((n) => n.id),
    ['n_ref'],
  );
});

test('updateNodeFieldsClient edits fields, clears note, syncs default edge relation, locks source kind, and preserves origin/personal fence', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'iss_1',
        kind: 'issue',
        label: '如何编辑已发散的卡片',
        parent_id: null,
        origin: 'body',
        stage: 'committed',
        evidence: { start: 0, end: 10, quote: '如何编辑已发散的卡片' },
      },
      {
        id: 'opt_1',
        kind: 'option',
        label: '旧方案标题',
        parent_id: 'iss_1',
        origin: 'ai_diverged',
        stage: 'committed',
        note: '旧备注',
      },
      {
        id: 'ref_1',
        kind: 'fact',
        label: '文献事实原摘',
        parent_id: 'iss_1',
        origin: 'reference',
        stage: 'committed',
      },
      {
        id: 'src_1',
        kind: 'source',
        label: '参考论文 PDF',
        parent_id: 'iss_1',
        origin: 'reference',
        stage: 'committed',
      },
      {
        id: 'opt_custom',
        kind: 'option',
        label: '自定义关系方案',
        parent_id: 'iss_1',
        origin: 'ai_diverged',
        stage: 'committed',
      },
    ],
    edges: [
      { id: 'e_opt_1', from: 'iss_1', to: 'opt_1', relation: '备选方案', edge_kind: 'tree' },
      { id: 'e_opt_custom', from: 'iss_1', to: 'opt_custom', relation: '特例路径', edge_kind: 'tree' },
    ],
  };

  // 1) 修改发散卡标题、类型并显式清空备注，默认边关系词同步更新
  const editedOpt = updateNodeFieldsClient(graph, 'opt_1', {
    label: '  新顾虑标题  ',
    kind: 'con',
    note: '   ',
  });
  assert.equal(editedOpt.changed, true);
  const optNode = editedOpt.graph.nodes.find((n) => n.id === 'opt_1');
  assert.equal(optNode?.label, '新顾虑标题');
  assert.equal(optNode?.kind, 'con');
  assert.equal('note' in (optNode ?? {}), false);
  assert.equal(optNode?.origin, 'ai_diverged');
  assert.equal(editedOpt.graph.edges.find((e) => e.id === 'e_opt_1')?.relation, '风险顾虑');

  // 2) 自定义边关系词修改类型后不被覆盖
  const editedCustom = updateNodeFieldsClient(editedOpt.graph, 'opt_custom', { kind: 'action' });
  assert.equal(editedCustom.graph.edges.find((e) => e.id === 'e_opt_custom')?.relation, '特例路径');

  // 3) 正文卡手改升级为 node_input 后，清空草稿绝不误删
  const promotedBody = updateNodeFieldsClient(editedCustom.graph, 'iss_1', {
    label: '手改后的核心议题',
    origin: 'node_input',
  });
  const prunedAfterClear = pruneGraphForText(promotedBody.graph, '');
  assert.equal(
    prunedAfterClear.graph.nodes.some((n) => n.id === 'iss_1' && n.label === '手改后的核心议题'),
    true,
  );
  assert.equal(
    prunedAfterClear.graph.nodes.some((n) => n.id === 'opt_1' && n.label === '新顾虑标题'),
    true,
  );

  // 4) 文献派生卡编辑后保留 origin=reference 与个人数据集隔离围栏
  const editedRef = updateNodeFieldsClient(promotedBody.graph, 'ref_1', {
    label: '微调后的文献摘要',
    note: '第 3 节',
  });
  const refNode = editedRef.graph.nodes.find((n) => n.id === 'ref_1');
  assert.equal(refNode?.origin, 'reference');
  assert.equal(isPersonalEligibleNode(refNode), false);

  // 5) source 文献源节点锁定 kind 不允许改为普通节点，但允许改标题/备注
  const editedSource = updateNodeFieldsClient(editedRef.graph, 'src_1', {
    label: '论文精读来源',
    kind: 'fact',
  });
  const srcNode = editedSource.graph.nodes.find((n) => n.id === 'src_1');
  assert.equal(srcNode?.kind, 'source');
  assert.equal(srcNode?.label, '论文精读来源');
  assert.equal(isPersonalEligibleNode(srcNode), false);
});

test('updateNodeFieldsClient clamps label to 240 code points and note to 400 code points', () => {
  const graph: ThinkingGraphState = {
    nodes: [{ id: 'n1', kind: 'fact', label: '短标题', parent_id: null, origin: 'node_input' }],
    edges: [],
  };
  const longEmoji = '💡'.repeat(260);
  const longNote = '注'.repeat(430);
  const res = updateNodeFieldsClient(graph, 'n1', { label: longEmoji, note: longNote });
  assert.equal(Array.from(res.updatedNode?.label ?? '').length, 240);
  assert.equal(Array.from(res.updatedNode?.note ?? '').length, 400);
});

test('extractGhostSkeletonPrefix, resolveGhostPromptInBody, and in-place ghost promotion behave deterministically', () => {
  const ghostNode = {
    id: 'g_1',
    kind: 'ghost_question' as const,
    label: '待思考：FDE 在客户现场的具体职责？',
    parent_id: 'n_root',
    insert_skeleton: '我认为 FDE 在客户现场的具体职责是：______',
  };

  // 1) 自动剥离末尾 ______ 填空占位符
  const prefix = extractGhostSkeletonPrefix(ghostNode);
  assert.equal(prefix, '我认为 FDE 在客户现场的具体职责是：');

  // 2) 未插入引导句时 seeded=false；插入引导句或标准「关于…，我的判断是：」后 seeded=true 并返回行尾定位
  const baseBody = '🚀 帮我分析一下 Palantir 的 FDE 部署逻辑';
  const unseeded = resolveGhostPromptInBody(baseBody, ghostNode);
  assert.equal(unseeded.seeded, false);
  assert.equal(unseeded.skeletonPrefix, '我认为 FDE 在客户现场的具体职责是：');

  const seededBody = `${baseBody}\n关于「FDE 在客户现场的具体职责」，我的判断是：`;
  const seeded = resolveGhostPromptInBody(seededBody, ghostNode);
  assert.equal(seeded.seeded, true);
  assert.equal(seeded.utf16LineEnd, seededBody.length);
  assert.equal(
    seededBody.slice(seeded.utf16LineStart, seeded.utf16LineEnd),
    '关于「FDE 在客户现场的具体职责」，我的判断是：',
  );

  // 3) 当后端流式将已作答盲点原地 upsert 为 issue 时，客户端自动清除残留 insert_skeleton
  const initialGraph: ThinkingGraphState = {
    nodes: [
      { id: 'n_root', kind: 'issue', label: '主议题', parent_id: null, origin: 'body', stage: 'committed' },
      ghostNode,
    ],
    edges: [{ id: 'e_n_root_g_1', from: 'n_root', to: 'g_1', relation: '待追问', edge_kind: 'tree' }],
  };
  const promotedGraph = applyGraphOpClient(initialGraph, {
    op: 'upsert_node',
    id: 'g_1',
    kind: 'issue',
    label: 'FDE 在客户现场的具体职责？',
    parent_id: 'n_root',
    origin: 'body',
    stage: 'committed',
  });
  const promotedNode = promotedGraph.nodes.find((n) => n.id === 'g_1');
  assert.equal(promotedNode?.kind, 'issue');
  assert.equal(promotedNode?.insert_skeleton, undefined);

  // 4) conclusion 节点保留 ai_review，改为非 conclusion 类型时自动清除 ai_review
  const withConclusion = applyGraphOpClient(promotedGraph, {
    op: 'upsert_node',
    id: 'c_1',
    kind: 'conclusion',
    label: 'FDE 促进产品数据回流与迭代',
    parent_id: 'g_1',
    ai_review: '抓住了数据飞轮价值，但需界定驻场定制与标准产品的拆分边界。',
  });
  const conclusionNode = withConclusion.nodes.find((n) => n.id === 'c_1');
  assert.equal(conclusionNode?.kind, 'conclusion');
  assert.ok(conclusionNode?.ai_review?.includes('拆分边界'));

  const changedToFact = updateNodeFieldsClient(withConclusion, 'c_1', { kind: 'fact' });
  assert.equal(changedToFact.updatedNode?.kind, 'fact');
  assert.equal(changedToFact.updatedNode?.ai_review, undefined);
});

test('resolveGhostInputSlots and buildEditorBackdropSegments track dynamic empty, growing, multiline, and overlapping slots', () => {
  const ghostA = {
    id: 'g_a',
    kind: 'ghost_question' as const,
    label: '待思考：验证指标是什么？',
    parent_id: 'n_root',
    insert_skeleton: '关于「验证指标是什么」，我的判断是：______',
  };
  const ghostB = {
    id: 'g_b',
    kind: 'ghost_question' as const,
    label: '待思考：回退方案怎么设计？',
    parent_id: 'n_root',
    insert_skeleton: '如果前提变化，我准备：',
  };
  const solidNode = {
    id: 'n_root',
    kind: 'issue' as const,
    label: '主议题',
    parent_id: null,
  };

  // 1) 刚种入空骨架：isEmpty=true，并在 prefix 末尾生成 zero-width ghost-empty-anchor，文本拼接严格守恒
  const emptyText = '主议题说明\n关于「验证指标是什么」，我的判断是：';
  const emptySlots = resolveGhostInputSlots(emptyText, [solidNode, ghostA], {
    caretUtf16: emptyText.length,
    editorFocused: true,
    freshGhostNodeId: 'g_a',
  });
  assert.equal(emptySlots.length, 1);
  assert.equal(emptySlots[0]?.isEmpty, true);
  assert.equal(emptySlots[0]?.isCaretInside, true);
  assert.equal(emptySlots[0]?.isFresh, true);
  assert.equal(emptySlots[0]?.answerStart, emptyText.length);
  assert.equal(emptySlots[0]?.answerEnd, emptyText.length);

  const emptySegments = buildEditorBackdropSegments(
    emptyText,
    { start: 0, end: 5, fresh: false },
    emptySlots,
  );
  assert.equal(
    emptySegments.filter((s) => s.kind === 'text').map((s) => s.text).join(''),
    emptyText,
  );
  assert.equal(emptySegments.some((s) => s.kind === 'text' && s.spotlight === 'normal' && s.text === '主议题说明'), true);
  assert.equal(emptySegments.some((s) => s.kind === 'text' && s.ghostRole === 'prefix' && s.ghostFresh), true);
  assert.equal(emptySegments.some((s) => s.kind === 'ghost-empty-anchor' && s.ghostNodeId === 'g_a' && s.ghostActive), true);

  // 2) 随用户输入逐步延长（包括长句与回车后的下一行回答）
  const shortAnsText = `${emptyText}先看首字`;
  const longAnsText = `${emptyText}先看首字延迟和显存峰值，并且补充冷启动与多轮前缀缓存命中率。`;
  const shortSlot = resolveGhostInputSlots(shortAnsText, [ghostA], { caretUtf16: shortAnsText.length, editorFocused: true })[0]!;
  const longSlot = resolveGhostInputSlots(longAnsText, [ghostA], { caretUtf16: longAnsText.length, editorFocused: true })[0]!;
  assert.equal(shortSlot.isEmpty, false);
  assert.equal(longSlot.isEmpty, false);
  assert.ok(longSlot.answerEnd - longSlot.answerStart > shortSlot.answerEnd - shortSlot.answerStart);
  assert.equal(
    longAnsText.slice(longSlot.answerStart, longSlot.answerEnd),
    '先看首字延迟和显存峰值，并且补充冷启动与多轮前缀缓存命中率。',
  );

  // 3) 冒号后回车换到下一行作答，下划范围自动延伸至下一行非疑问陈述回答；双盲点并存与文本守恒
  const nextLineText = '关于「验证指标是什么」，我的判断是：\n  首字延迟低于 300ms。\n如果前提变化，我准备：';
  const bothSlots = resolveGhostInputSlots(nextLineText, [ghostA, ghostB], {
    caretUtf16: nextLineText.length,
    editorFocused: true,
  });
  assert.equal(bothSlots.length, 2);
  assert.equal(nextLineText.slice(bothSlots[0]!.answerStart, bothSlots[0]!.answerEnd), '首字延迟低于 300ms。');
  assert.equal(bothSlots[0]!.isCaretInside, false);
  assert.equal(bothSlots[1]!.isEmpty, true);
  assert.equal(bothSlots[1]!.isCaretInside, true);

  const bothSegments = buildEditorBackdropSegments(nextLineText, null, bothSlots);
  assert.equal(
    bothSegments.filter((s) => s.kind === 'text').map((s) => s.text).join(''),
    nextLineText,
  );
  assert.equal(bothSegments.some((s) => s.kind === 'text' && s.ghostRole === 'slot' && s.text === '首字延迟低于 300ms。'), true);
  assert.equal(bothSegments.some((s) => s.kind === 'ghost-empty-anchor' && s.ghostNodeId === 'g_b'), true);

  // 4) 盲点原地转正为实线 issue 后，专属输入槽自动撤下
  const promotedSlots = resolveGhostInputSlots(longAnsText, [{ ...ghostA, kind: 'issue' }]);
  assert.equal(promotedSlots.length, 0);
});

test('BUG-4048cb-R2-1: clearing cell 1 never resurrects pruned card into cell 2 via fuzzy substring or pre-existing duplicate quote', () => {
  const cell1 = '经过初步评估，我拍板采用本地全量同步索引方案（结论 A），因为检索命中率最高。';
  const cell2 = '经过实测，我彻底推翻上述采用全量同步索引的决定，改判只保留轻量级按需增量索引方案（结论 B），因为全量索引内存直接爆表。';
  const fullBody = `${cell1}\n\n${cell2}`;
  const afterClearBody = `\n\n${cell2}`;
  const q2 = '全量同步索引方案';
  const q2Start = cell1.indexOf(q2);
  const c2Start = cell1.length + 2;
  const q6 = '轻量级按需增量索引方案';
  const q6Start = c2Start + cell2.indexOf(q6);

  const preGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '索引方案选型',
        parent_id: null,
        evidence: { start: 0, end: 12, quote: '经过初步评估，我拍板采用' },
      },
      {
        id: 'n2',
        kind: 'option',
        label: '全量同步索引方案',
        parent_id: 'n1',
        evidence: { start: q2Start, end: q2Start + q2.length, quote: q2 },
      },
      {
        id: 'n6',
        kind: 'conclusion',
        label: '轻量级按需增量索引方案',
        parent_id: null,
        evidence: { start: q6Start, end: q6Start + q6.length, quote: q6 },
      },
    ],
    edges: [{ id: 'e_n1_n2', from: 'n1', to: 'n2', relation: '方案' }],
  };

  const afterClearGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n6',
        kind: 'conclusion',
        label: '轻量级按需增量索引方案',
        parent_id: null,
        evidence: { start: 2 + cell2.indexOf(q6), end: 2 + cell2.indexOf(q6) + q6.length, quote: q6 },
      },
    ],
    edges: [],
  };

  const t0 = 20_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: preGraph,
    prevPinned: {},
    prevCollapsed: new Set(),
    removedNodeIds: ['n1', 'n2'],
    prevBody: fullBody,
    postBody: afterClearBody,
    clearAllBatch: false,
    nowMs: t0,
  });

  // 1) 格 2 含 6 字子串「全量同步索引」，严禁模糊命中并携带失真偏移复活 n2
  assert.equal(hasMatchingPrunedTombstone(tombstones, afterClearGraph, afterClearBody, t0 + 350), false);
  const resAfterClear = restoreGraphFromTombstones({
    graph: afterClearGraph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: afterClearBody,
    tombstones,
    nowMs: t0 + 350,
  });
  assert.equal(resAfterClear.changed, false);
  assert.equal(resAfterClear.restoredNodeIds.length, 0);

  // 2) 即使格 2 随后新增含模糊子串「全量同步索引」的新句子，仍严禁误复活 n2
  const editedCell2Body = `${afterClearBody}补充说明全量同步索引内存消耗过高。`;
  assert.equal(hasMatchingPrunedTombstone(tombstones, afterClearGraph, editedCell2Body, t0 + 800), false);

  // 3) 若格 2 原本就含有逐字完全相同的 quote，清空格 1 后也绝不能跨格误复活
  const dupCell2 = `经过实测，我彻底推翻上述采用${q2}的决定，改判只保留${q6}。`;
  const dupFullBody = `${cell1}\n\n${dupCell2}`;
  const dupAfterClearBody = `\n\n${dupCell2}`;
  const dupTombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: preGraph,
    prevPinned: {},
    prevCollapsed: new Set(),
    removedNodeIds: ['n1', 'n2'],
    prevBody: dupFullBody,
    postBody: dupAfterClearBody,
    clearAllBatch: false,
    nowMs: t0,
  });
  assert.equal(hasMatchingPrunedTombstone(dupTombstones, afterClearGraph, dupAfterClearBody, t0 + 350), false);

  // 4) 用户真正 Cmd+Z 撤销恢复格 1 后，n1 与 n2 精准复活且 evidence 偏移严格满足 slice === quote
  assert.equal(hasMatchingPrunedTombstone(tombstones, afterClearGraph, fullBody, t0 + 1_200), true);
  const resUndo = restoreGraphFromTombstones({
    graph: afterClearGraph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: fullBody,
    tombstones,
    nowMs: t0 + 1_200,
  });
  assert.equal(resUndo.changed, true);
  assert.equal(resUndo.fullyCovered, true);
  const restoredN2 = resUndo.graph.nodes.find((n) => n.id === 'n2');
  assert.ok(restoredN2?.evidence);
  assert.equal(
    Array.from(fullBody).slice(restoredN2.evidence.start, restoredN2.evidence.end).join(''),
    q2,
  );
  const resDupUndo = restoreGraphFromTombstones({
    graph: afterClearGraph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: dupFullBody,
    tombstones: dupTombstones,
    nowMs: t0 + 1_200,
  });
  assert.equal(resDupUndo.changed, true);
  assert.equal(resDupUndo.restoredNodeIds.includes('n2'), true);
});

test('BUG-299cb0-R1-1: pruneGraphForText clears stale evidence on mid-sentence insertion instead of keeping mismatched offsets', () => {
  const step2Body =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而如果不加限流直接考虑引入 Kafka 批量削峰。';
  const step3Body =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而放开异步消费并发，下游数据库会被瞬时写穿。如果不加限流直接考虑引入 Kafka 批量削峰。';
  const n1Quote =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而考虑引入 Kafka 批量削峰';
  const n2Quote = '进而如果不加限流直接考虑引入 Kafka 批量削峰';
  const n2Start = step2Body.indexOf(n2Quote);

  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '数据库锁竞争与 Kafka 削峰方案',
        parent_id: null,
        evidence: { start: 0, end: Array.from(n1Quote).length, quote: n1Quote },
      },
      {
        id: 'n2',
        kind: 'option',
        label: '直接引入 Kafka 削峰',
        parent_id: 'n1',
        evidence: {
          start: n2Start,
          end: n2Start + Array.from(n2Quote).length,
          quote: n2Quote,
        },
      },
    ],
    edges: [{ id: 'e_n1_n2', from: 'n1', to: 'n2', relation: '' }],
  };

  const pruned = pruneGraphForText(graph, step3Body);
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, []);
  const n1 = pruned.graph.nodes.find((n) => n.id === 'n1');
  const n2 = pruned.graph.nodes.find((n) => n.id === 'n2');
  assert.equal(n1?.evidence, undefined);
  assert.equal(n2?.evidence, undefined);
});

test('BUG-299cb0-R4-2: isEvidenceQuoteSupported and pruneGraphForText handle pure ZWJ emoji quotes strictly', () => {
  const emojiLine = '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦';
  const afterEmojiDelete = '🚀👨‍💻🛠️✨\n\n🏳️‍🌈👩‍🚀\n\n[P0] 核心约束：必须把首屏延迟压到 40ms 以下。';

  assert.equal(isEvidenceQuoteSupported(afterEmojiDelete, emojiLine), false);
  assert.equal(isEvidenceQuoteSupported(`${emojiLine}\n\n${afterEmojiDelete}`, emojiLine), true);
  assert.equal(isEvidenceQuoteSupported('🚀 👨‍💻 🛠️ ✨ 👨‍👩‍👧‍👦', emojiLine), true);

  const q2 = '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。';
  const fullBody = `${emojiLine}\n\n🏳️‍🌈👩‍🚀\n\n${q2}`;
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '首屏延迟优化方案选型', parent_id: null, evidence: makeEv(fullBody, emojiLine) },
      { id: 'n2', kind: 'fact', label: '首屏延迟约束', parent_id: 'n1', evidence: makeEv(fullBody, q2) },
    ],
    edges: [{ id: 'e12', from: 'n1', to: 'n2', relation: '' }],
  };
  const pruned = pruneGraphForText(graph, afterEmojiDelete);
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, ['n1']);
  assert.deepEqual(pruned.graph.nodes.map((n) => n.id), ['n2']);
  assert.equal(pruned.graph.nodes[0]?.parent_id, null);
});

test('BUG-299cb0-R4-5: reanchorGraphEvidenceForText and pruneGraphForText reanchor quote after stripping leading emoji prefix', () => {
  const prevBody =
    '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀🧑‍🔬\n\n   \n\n\n\n   \n\n\n\n' +
    '🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n' +
    '👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。\n' +
    '✨ [2027] 路线图保留多端离线同步接口。';
  const nextBody =
    '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀🧑‍🔬\n\n   \n\n\n\n   \n\n\n\n' +
    '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n' +
    '[0, 1] 状态机只允许从 0 单调递增到 1。\n' +
    '[2027] 路线图保留多端离线同步接口。';
  const oldQ = '✨ [2027] 路线图保留多端离线同步接口。';
  const coreQ = '[2027] 路线图保留多端离线同步接口。';
  const oldStart = Array.from(prevBody.slice(0, prevBody.indexOf(oldQ))).length;
  const expectedStart = Array.from(nextBody.slice(0, nextBody.indexOf(coreQ))).length;
  const expectedEnd = expectedStart + Array.from(coreQ).length;

  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n3',
        kind: 'option',
        label: '方案 B：离线同步',
        parent_id: null,
        evidence: { start: oldStart, end: oldStart + Array.from(oldQ).length, quote: oldQ },
      },
    ],
    edges: [],
  };

  const pruned = pruneGraphForText(graph, nextBody);
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, []);
  const n3 = pruned.graph.nodes[0];
  assert.deepEqual(n3?.evidence, { start: expectedStart, end: expectedEnd, quote: coreQ });
  assert.equal(
    Array.from(nextBody).slice(expectedStart, expectedEnd).join(''),
    coreQ,
  );
});

test('BUG-20a4e0-R1-2: extractGhostSkeletonPrefix normalizes bare question skeletons and resolveGhostPromptInBody supports legacy bare questions', () => {
  const bareQ = '如何量化评估迁移后的研发效率提升？';
  const ghostNode = {
    id: 'n3',
    kind: 'ghost_question' as const,
    label: '迁移后效率提升证明',
    parent_id: 'n2_t2',
    insert_skeleton: bareQ,
  };

  // 1) 对外引导前缀必须是以冒号结尾的第一人称引导句
  const prefix = extractGhostSkeletonPrefix(ghostNode);
  assert.ok(prefix.endsWith('：') || prefix.endsWith(':'), `expected colon-terminated prefix, got ${prefix}`);
  assert.ok(prefix.includes('如何量化评估迁移后的研发效率提升'));
  assert.match(prefix, /^(?:关于|针对|对于|围绕|我认为|我的|我打算|我准备|我觉得)/);

  // 2) 兼容存量无冒号骨架：仅种入问句时识别为已种入且答案区间为空
  const seededBody = `微前端迁移背景。\n\n${bareQ}`;
  const seeded = resolveGhostPromptInBody(seededBody, ghostNode);
  assert.equal(seeded.seeded, true);
  assert.equal(seeded.utf16PrefixEnd, seededBody.length);
  assert.equal(seeded.utf16AnswerStart, seeded.utf16AnswerEnd);

  // 3) 用户紧随问号作答时，回答区间精确覆盖问号后的实质内容
  const answer = '我的评估方案是追踪构建耗时中位数下降 40%。';
  const answeredBody = `${seededBody}${answer}`;
  const answered = resolveGhostPromptInBody(answeredBody, ghostNode);
  assert.equal(answered.seeded, true);
  assert.equal(answeredBody.slice(answered.utf16AnswerStart, answered.utf16AnswerEnd), answer);
});

test('BUG-36f765-R1-2: cutting middle sentence from overlapping multi-sentence quotes prunes unsupported ghost card, reanchors surviving sibling, and restores full evidence on paste-at-start', () => {
  const prefix = '此外还需要权衡读写分离代理层的部署方案：';
  const sent3 = '方案三使用 PgBouncer 事务级连接池，能够将千级并发连接收敛到几十个后端连接，但无法支持会话级临时表。';
  const sent4 = '方案四则直接上应用层分片中间件，吞吐更高但排障复杂度大幅上升。';
  const tail = '如果只看首期稳定性，我更关注连接池雪崩保护阈值。';
  const fullBody = `${prefix}${sent3}${sent4}${tail}`;
  const afterCutBody = `${prefix}${sent4}${tail}`;
  const pastedAtStartBody = `${sent3}${prefix}${sent4}${tail}`;

  const n4Quote = `${prefix}${sent3}`;
  const n5Quote = `${prefix}${sent3}${sent4.slice(0, -1)}`;
  const n6Quote = '能够将千级并发连接收敛到几十个后端连接';
  const n7Quote = '但无法支持会话级临时表';
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };

  // 直接校验：仅剩 19 字公共引导前缀时，68 字长引文不得被 8 字滑窗误判仍受支撑
  assert.equal(isEvidenceQuoteSupported(afterCutBody, n4Quote), false);
  // 方案四句段仍完整存活（48/97 ≈ 49.5% 覆盖），仍判为受支撑
  assert.equal(isEvidenceQuoteSupported(afterCutBody, n5Quote), true);

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '架构重构与TiDB迁移决策', parent_id: null },
      { id: 'n4', kind: 'option', label: '方案三：PgBouncer 事务级连接池', parent_id: 'n1', evidence: makeEv(fullBody, n4Quote) },
      { id: 'n5', kind: 'option', label: '方案四：应用层分片中间件', parent_id: 'n1', evidence: makeEv(fullBody, n5Quote) },
      { id: 'n6', kind: 'pro', label: '连接池收敛效果', parent_id: 'n4', evidence: makeEv(fullBody, n6Quote) },
      { id: 'n7', kind: 'con', label: '不支持会话级临时表', parent_id: 'n4', evidence: makeEv(fullBody, n7Quote) },
    ],
    edges: [
      { id: 'e14', from: 'n1', to: 'n4', relation: '' },
      { id: 'e15', from: 'n1', to: 'n5', relation: '' },
      { id: 'e46', from: 'n4', to: 'n6', relation: '' },
      { id: 'e47', from: 'n4', to: 'n7', relation: '' },
    ],
  };

  // 1) 剪切方案三整句后：n4、n6、n7 必须被剪枝；n5 必须保留并重锚定到「方案四…」且不得丢失 evidence
  const pruned = pruneGraphForText(graph, afterCutBody);
  assert.equal(pruned.changed, true);
  assert.deepEqual(new Set(pruned.removedNodeIds), new Set(['n4', 'n6', 'n7']));
  assert.equal(pruned.graph.nodes.some((n) => n.id === 'n4'), false);

  const survivingN5 = pruned.graph.nodes.find((n) => n.id === 'n5');
  assert.ok(survivingN5?.evidence, 'n5 evidence must remain populated after cutting sibling sentence');
  assert.equal(
    Array.from(afterCutBody).slice(survivingN5.evidence.start, survivingN5.evidence.end).join(''),
    survivingN5.evidence.quote,
  );
  assert.ok(survivingN5.evidence.quote.includes('方案四则直接上应用层分片中间件'));
  assert.ok(!survivingN5.evidence.quote.includes('方案三'));

  // 2) 1.5s 后粘回思考格 3 段首：n4/n6/n7 零请求原 ID 复活且均带有效 evidence，n5 重锚定后仍保持有效 evidence
  const t0 = 30_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: {},
    prevCollapsed: new Set(),
    removedNodeIds: pruned.removedNodeIds,
    prevBody: fullBody,
    postBody: afterCutBody,
    clearAllBatch: false,
    nowMs: t0,
  });
  assert.equal(hasMatchingPrunedTombstone(tombstones, pruned.graph, pastedAtStartBody, t0 + 1_500), true);
  const restored = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: pastedAtStartBody,
    tombstones,
    nowMs: t0 + 1_500,
  });
  assert.equal(restored.changed, true);
  assert.equal(restored.fullyCovered, true);
  assert.deepEqual(new Set(restored.restoredNodeIds), new Set(['n4', 'n6', 'n7']));
  for (const id of ['n4', 'n5', 'n6', 'n7']) {
    const node = restored.graph.nodes.find((n) => n.id === id);
    assert.ok(node?.evidence, `${id} must retain valid evidence after paste-back`);
    assert.equal(
      Array.from(pastedAtStartBody).slice(node.evidence.start, node.evidence.end).join(''),
      node.evidence.quote,
    );
  }
  const restoredN4 = restored.graph.nodes.find((n) => n.id === 'n4');
  assert.ok(restoredN4?.evidence?.quote.includes('方案三使用 PgBouncer'));
});

test('BUG-36f765-R2-1: clearing then deleting an empty first or middle cell persists reanchored snapshot and evidence offsets', () => {
  // 1) 真实运行时验证：首格与中间格「清格 → 删空思考格」后下游偏移精确回移且触发持久化判定
  const c1Text = '核心议题：支付核心数据库分布式锁选型？最终拍板结论 A：采用 Redis Redlock 方案。';
  const c2Text = '彻底推翻结论 A：Redis Redlock 存在时钟漂移脑裂风险，改用 etcd 租约方案，保证 Raft 强一致性。';
  const c3Text = '备注：MySQL GET_LOCK 方案部署最简单但高并发下锁争用严重。';

  const cell1 = createThinkingCell(c1Text);
  const cell2 = createThinkingCell(c2Text);
  const cell3 = createThinkingCell(c3Text);
  const initialCells = [cell1, cell2, cell3];
  const initialBody = serializeCells(initialCells);
  const quote1 = '采用 Redis Redlock 方案';
  const quote2 = 'etcd 租约方案';
  const quote3 = '高并发下锁争用严重';
  const initialGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'conclusion',
        label: 'Redis Redlock',
        parent_id: null,
        evidence: {
          start: Array.from(initialBody.slice(0, initialBody.indexOf(quote1))).length,
          end: Array.from(initialBody.slice(0, initialBody.indexOf(quote1))).length + Array.from(quote1).length,
          quote: quote1,
        },
      },
      {
        id: 'n2',
        kind: 'conclusion',
        label: 'etcd 租约方案',
        parent_id: null,
        evidence: {
          start: Array.from(initialBody.slice(0, initialBody.indexOf(quote2))).length,
          end: Array.from(initialBody.slice(0, initialBody.indexOf(quote2))).length + Array.from(quote2).length,
          quote: quote2,
        },
      },
      {
        id: 'n3',
        kind: 'con',
        label: '高并发下锁争用严重',
        parent_id: null,
        evidence: {
          start: Array.from(initialBody.slice(0, initialBody.indexOf(quote3))).length,
          end: Array.from(initialBody.slice(0, initialBody.indexOf(quote3))).length + Array.from(quote3).length,
          quote: quote3,
        },
      },
    ],
    edges: [],
  };

  // 清空中间格 2（模拟 clear 检查点已保存，正文含 \n\n\n\n）
  const afterClearC2Cells = [cell1, { ...cell2, text: '' }, cell3];
  const afterClearC2Body = serializeCells(afterClearC2Cells);
  const clearC2Res = pruneGraphForCellChange({
    graph: initialGraph,
    prevSpans: computeCellSpans(initialCells),
    nextSpans: computeCellSpans(afterClearC2Cells),
    nextBody: afterClearC2Body,
    changedCellId: cell2.id,
    action: 'clear',
    cellOwnerMap: new Map(),
  });
  assert.equal(clearC2Res.changed, true);
  assert.deepEqual(clearC2Res.removedNodeIds, ['n2']);

  // 删除已清空的中间格 2（removedNodeIds 为空，但下游 n3 偏移需回移 -2 码点）
  const afterDelC2Cells = [cell1, cell3];
  const afterDelC2Body = serializeCells(afterDelC2Cells);
  const delC2Res = pruneGraphForCellChange({
    graph: clearC2Res.graph,
    prevSpans: computeCellSpans(afterClearC2Cells),
    nextSpans: computeCellSpans(afterDelC2Cells),
    nextBody: afterDelC2Body,
    changedCellId: cell2.id,
    action: 'delete',
    cellOwnerMap: clearC2Res.nextOwnerMap,
  });
  assert.equal(delC2Res.changed, true);
  assert.deepEqual(delC2Res.removedNodeIds, []);
  const n3AfterDel = delC2Res.graph.nodes.find((n) => n.id === 'n3');
  assert.ok(n3AfterDel?.evidence);
  assert.equal(
    Array.from(afterDelC2Body).slice(n3AfterDel.evidence.start, n3AfterDel.evidence.end).join(''),
    quote3,
  );
  assert.equal(
    needsWhitespaceReanchorPersist({
      checkpointBody: afterClearC2Body,
      checkpointGraph: clearC2Res.graph,
      currentGraph: delC2Res.graph,
      currentBody: afterDelC2Body,
    }),
    true,
  );

  // 清空并删除首格 1（前导 \n\n 被移除）
  const afterClearC1Cells = [{ ...cell1, text: '' }, cell3];
  const afterClearC1Body = serializeCells(afterClearC1Cells);
  const clearC1Res = pruneGraphForCellChange({
    graph: delC2Res.graph,
    prevSpans: computeCellSpans(afterDelC2Cells),
    nextSpans: computeCellSpans(afterClearC1Cells),
    nextBody: afterClearC1Body,
    changedCellId: cell1.id,
    action: 'clear',
    cellOwnerMap: delC2Res.nextOwnerMap,
  });
  const afterDelC1Cells = [cell3];
  const afterDelC1Body = serializeCells(afterDelC1Cells);
  const delC1Res = pruneGraphForCellChange({
    graph: clearC1Res.graph,
    prevSpans: computeCellSpans(afterClearC1Cells),
    nextSpans: computeCellSpans(afterDelC1Cells),
    nextBody: afterDelC1Body,
    changedCellId: cell1.id,
    action: 'delete',
    cellOwnerMap: clearC1Res.nextOwnerMap,
  });
  assert.equal(delC1Res.changed, true);
  assert.deepEqual(delC1Res.removedNodeIds, []);
  const n3Final = delC1Res.graph.nodes.find((n) => n.id === 'n3');
  assert.ok(n3Final?.evidence);
  assert.equal(
    Array.from(afterDelC1Body).slice(n3Final.evidence.start, n3Final.evidence.end).join(''),
    quote3,
  );
  assert.equal(
    needsWhitespaceReanchorPersist({
      checkpointBody: afterClearC1Body,
      checkpointGraph: clearC1Res.graph,
      currentGraph: delC1Res.graph,
      currentBody: afterDelC1Body,
    }),
    true,
  );

  // 负向对照：仅在句末追加空格/换行不得触发轻量检查点落库
  assert.equal(
    needsWhitespaceReanchorPersist({
      checkpointBody: afterDelC1Body,
      checkpointGraph: delC1Res.graph,
      currentGraph: delC1Res.graph,
      currentBody: `${afterDelC1Body}  \n`,
    }),
    false,
  );

  // 2) 源码契约：useThinkingSession 在自动模式与手动模式下均串行持久化空思考格删除重锚
  const sessionSource = fs.readFileSync(
    new URL('./useThinkingSession.ts', import.meta.url),
    'utf8',
  );
  assert.match(
    sessionSource,
    /const\s+persistPrunedCheckpoint\s*=/,
    'expected useThinkingSession to share a serialized persistPrunedCheckpoint helper',
  );
  assert.match(
    sessionSource,
    /needsWhitespaceReanchorPersist\(/,
    'expected useThinkingSession whitespace-only sync path to check needsWhitespaceReanchorPersist',
  );
  assert.doesNotMatch(
    sessionSource,
    /manualModeRef\.current\s*&&\s*\(params\.action === 'clear' \|\| params\.action === 'delete'\)\s*&&\s*pruned\.removedNodeIds\.length > 0/,
    'expected applyCellPruneLocal to handle empty-cell delete and auto-mode reanchor persistence',
  );
  assert.match(
    sessionSource,
    /prunePersistChainRef\.current/,
    'expected persistPrunedCheckpoint to serialize rapid clear->delete saves',
  );
  assert.match(
    sessionSource,
    /if\s*\(!manualModeRef\.current\s*&&\s*pruned\.removedNodeIds\.length === 0\)\s*\{\s*preemptInFlight\(\);/,
    'expected empty-cell delete in auto mode to abort stale in-flight stream before persisting',
  );
});

test('BUG-176bba-R1-1: cutting and pasting sentence shared by parent-child nodes restores both nodes and full tree topology', () => {
  const shared = '彻底推翻此前引入 TiDB 分布式数据库和 PgBouncer 连接池的错误方案';
  const rest = '。我的判断是：本期坚决留在单机 PostgreSQL 加只读副本架构，彻底放弃 TiDB 迁移和 PgBouncer 中间件。';
  const q4 = '我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰';
  const q3 = '因为当前 QPS 远低于单机上限';
  const q6 = '跨机房延迟反而拖垮核心交易';
  const tail = `${rest}${q4}，${q3}，${q6}。`;
  const fullBody = `${shared}${tail}`;
  const afterCutBody = tail.slice(1); // 剪去首句及其句号
  const pastedAtStartBody = `${shared}${afterCutBody}`;

  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '数据库架构方案取舍', parent_id: null, evidence: makeEv(fullBody, shared) },
      { id: 'n2', kind: 'option', label: 'TiDB 分布式 + PgBouncer 连接池', parent_id: 'n1', evidence: makeEv(fullBody, shared) },
      { id: 'n3', kind: 'fact', label: '当前 QPS 远低于单机上限', parent_id: 'n2', evidence: makeEv(fullBody, q3) },
      { id: 'n4', kind: 'option', label: '单机 PG + 只读副本 + 异步削峰', parent_id: 'n1', evidence: makeEv(fullBody, q4) },
      {
        id: 'n5',
        kind: 'conclusion',
        label: '留在单机 PG 加只读副本架构',
        parent_id: 'n4',
        evidence: makeEv(fullBody, '本期坚决留在单机 PostgreSQL 加只读副本架构'),
      },
      { id: 'n6', kind: 'con', label: '跨机房延迟拖垮核心交易', parent_id: 'n1', evidence: makeEv(fullBody, q6) },
    ],
    edges: [
      { id: 'e_n1_n2', from: 'n1', to: 'n2', relation: '弃用' },
      { id: 'e_n1_n4', from: 'n1', to: 'n4', relation: '采纳' },
      { id: 'e_n1_n6', from: 'n1', to: 'n6', relation: '原因' },
      { id: 'e_n2_n3', from: 'n2', to: 'n3', relation: '容量' },
      { id: 'e_n4_n5', from: 'n4', to: 'n5', relation: '拍板' },
    ],
  };

  const pruned = pruneGraphForText(graph, afterCutBody);
  assert.equal(pruned.changed, true);
  assert.deepEqual(new Set(pruned.removedNodeIds), new Set(['n1', 'n2']));
  assert.deepEqual(
    new Set(pruned.graph.nodes.map((n) => n.id)),
    new Set(['n3', 'n4', 'n5', 'n6']),
  );

  const t0 = 100_000;
  const tombstones = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: { n1: { x: 100, y: 50 }, n2: { x: 240, y: 180 } },
    prevCollapsed: new Set(['n2']),
    removedNodeIds: pruned.removedNodeIds,
    prevBody: fullBody,
    postBody: afterCutBody,
    clearAllBatch: false,
    nowMs: t0,
  });

  const restored = restoreGraphFromTombstones({
    graph: pruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: pastedAtStartBody,
    tombstones,
    nowMs: t0 + 3_000,
  });
  assert.equal(restored.changed, true);
  assert.equal(restored.fullyCovered, true);
  assert.deepEqual(new Set(restored.restoredNodeIds), new Set(['n1', 'n2']));
  assert.deepEqual(restored.pinnedPositions.n2, { x: 240, y: 180 });
  assert.equal(restored.collapsedNodeIds.has('n2'), true);

  const byId = new Map(restored.graph.nodes.map((n) => [n.id, n]));
  assert.equal(byId.get('n1')?.parent_id, null);
  assert.equal(byId.get('n2')?.parent_id, 'n1');
  assert.equal(byId.get('n3')?.parent_id, 'n2');
  assert.equal(byId.get('n4')?.parent_id, 'n1');
  assert.equal(byId.get('n5')?.parent_id, 'n4');
  assert.equal(byId.get('n6')?.parent_id, 'n1');

  const roots = restored.graph.nodes.filter((n) => n.parent_id === null);
  assert.deepEqual(roots.map((n) => n.id), ['n1']);

  const edgeIds = new Set(restored.graph.edges.map((e) => `${e.from}->${e.to}`));
  assert.deepEqual(
    edgeIds,
    new Set(['n1->n2', 'n1->n4', 'n1->n6', 'n2->n3', 'n4->n5']),
  );

  // 对照：中间节点被剪枝并触发临时重挂祖先 e_n0_n4 后再粘回，应恢复 e_n1_n4 并清理临时跳过边 e_n0_n4
  const midS0 = '核心议题：支付网关架构选型。';
  const midS1 = '中间评估：先引入网关限流中间件做削峰。';
  const midS2 = '子方案：按租户维度的动态令牌桶限流。';
  const midFull = `${midS0}${midS1}${midS2}`;
  const midCut = `${midS0}${midS2}`;
  const midGraph: ThinkingGraphState = {
    nodes: [
      { id: 'n0', kind: 'issue', label: '支付网关选型', parent_id: null, evidence: makeEv(midFull, midS0) },
      { id: 'n1', kind: 'option', label: '网关限流中间件', parent_id: 'n0', evidence: makeEv(midFull, midS1) },
      { id: 'n4', kind: 'fact', label: '动态令牌桶限流', parent_id: 'n1', evidence: makeEv(midFull, midS2) },
    ],
    edges: [
      { id: 'e_n0_n1', from: 'n0', to: 'n1', relation: '方案' },
      { id: 'e_n1_n4', from: 'n1', to: 'n4', relation: '细节' },
    ],
  };
  const midPruned = pruneGraphForText(midGraph, midCut);
  assert.deepEqual(midPruned.removedNodeIds, ['n1']);
  assert.equal(midPruned.graph.nodes.find((n) => n.id === 'n4')?.parent_id, 'n0');
  assert.equal(midPruned.graph.edges.some((e) => e.from === 'n0' && e.to === 'n4'), true);
  const midTombs = capturePrunedTombstones({
    existing: [],
    prevGraph: midGraph,
    prevPinned: {},
    prevCollapsed: new Set(),
    removedNodeIds: midPruned.removedNodeIds,
    prevBody: midFull,
    postBody: midCut,
    clearAllBatch: false,
    nowMs: t0,
  });
  const midRestored = restoreGraphFromTombstones({
    graph: midPruned.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: `${midS1}${midS0}${midS2}`,
    tombstones: midTombs,
    nowMs: t0 + 1_500,
  });
  assert.equal(midRestored.graph.nodes.find((n) => n.id === 'n4')?.parent_id, 'n1');
  assert.deepEqual(
    new Set(midRestored.graph.edges.map((e) => `${e.from}->${e.to}`)),
    new Set(['n0->n1', 'n1->n4']),
  );
});

test('BUG-176bba-R1-3: short-quote semantic reversal prunes immediately and detached quotes never create unprunable zombies', () => {
  const quote15 = '此外还需补充两项监控指标';
  const bodyOriginal = `结论：保留单机 PostgreSQL 方案。${quote15}：第一是连接池等待耗时告警。`;
  const bodyReversed = '结论：保留单机 PostgreSQL 方案。彻底取消上述两项监控指标：第一是连接池等待耗时告警。';
  const bodyDeleted = '结论：保留单机 PostgreSQL 方案。第一是连接池等待耗时告警。';
  const bodyMinorEdit = '结论：保留单机 PostgreSQL 方案。此外还需取消两项监控指标：第一是连接池等待耗时告警。';

  // 1) 中短引文（<=16字）仅剩半程子串「两项监控指标」（6/12 = 50%）时不得误判仍受支撑
  assert.equal(isEvidenceQuoteSupported(bodyReversed, quote15), false);
  assert.equal(isEvidenceQuoteSupported('改为采用单机 PostgreSQL 配合 Vitess', 'Vitess 分片方案'), false);
  // 2) 允许 1-2 个错字级别编辑及末尾保留 >= 75% 的短引文
  assert.equal(isEvidenceQuoteSupported('此外还需补充两项监空指标', quote15), true);
  assert.equal(isEvidenceQuoteSupported('此外还需补充两项监控', quote15), true);

  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'conclusion',
        label: '保留单机 PG',
        parent_id: null,
        evidence: makeEv(bodyOriginal, '保留单机 PostgreSQL 方案'),
      },
      {
        id: 'n15',
        kind: 'action',
        label: '补充三项监控指标',
        parent_id: 'n1',
        evidence: makeEv(bodyOriginal, quote15),
      },
    ],
    edges: [{ id: 'e_n1_n15', from: 'n1', to: 'n15', relation: '待办' }],
  };

  // 3) 反向改写后立即剪枝 n15（不剥离 evidence 留下空引文卡），删净后不残留，且 20s 墓碑可撤回恢复
  const afterReverse = pruneGraphForText(graph, bodyReversed);
  assert.equal(afterReverse.changed, true);
  assert.deepEqual(afterReverse.removedNodeIds, ['n15']);
  assert.equal(afterReverse.graph.nodes.some((n) => n.id === 'n15'), false);
  const afterDelete = pruneGraphForText(afterReverse.graph, bodyDeleted);
  assert.equal(afterDelete.graph.nodes.some((n) => n.id === 'n15'), false);

  const t0 = 200_000;
  const tombs = capturePrunedTombstones({
    existing: [],
    prevGraph: graph,
    prevPinned: {},
    prevCollapsed: new Set(),
    removedNodeIds: afterReverse.removedNodeIds,
    prevBody: bodyOriginal,
    postBody: bodyReversed,
    clearAllBatch: false,
    nowMs: t0,
  });
  const undone = restoreGraphFromTombstones({
    graph: afterReverse.graph,
    pinnedPositions: {},
    collapsedNodeIds: new Set(),
    rawText: bodyOriginal,
    tombstones: tombs,
    nowMs: t0 + 2_000,
  });
  assert.equal(undone.changed, true);
  assert.equal(undone.restoredNodeIds.includes('n15'), true);
  assert.equal(undone.graph.nodes.find((n) => n.id === 'n15')?.parent_id, 'n1');

  // 4) 极端 2 字编辑暂保场景：第 1 步清空 evidence 防错位高亮且 wire 序列化不泄露瞬态字段；第 2 步删净整句后必须清除 n15
  const afterMinor = pruneGraphForText(graph, bodyMinorEdit);
  assert.deepEqual(afterMinor.removedNodeIds, []);
  const minorN15 = afterMinor.graph.nodes.find((n) => n.id === 'n15');
  assert.ok(minorN15);
  assert.equal(minorN15.evidence, undefined);
  const wire = serializeGraphForWire(afterMinor.graph, {});
  assert.equal('detached_evidence_quote' in (wire.nodes.find((n) => n.id === 'n15') ?? {}), false);

  const afterMinorThenDelete = pruneGraphForText(afterMinor.graph, bodyDeleted);
  assert.deepEqual(afterMinorThenDelete.removedNodeIds, ['n15']);
  assert.equal(afterMinorThenDelete.graph.nodes.some((n) => n.id === 'n15'), false);

  // 5) 极端 2 字编辑后直接 Cmd+Z 改回原文：自动恢复 n15.evidence 偏移
  const afterMinorThenUndo = pruneGraphForText(afterMinor.graph, bodyOriginal);
  assert.deepEqual(afterMinorThenUndo.removedNodeIds, []);
  const restoredEv = afterMinorThenUndo.graph.nodes.find((n) => n.id === 'n15')?.evidence;
  assert.deepEqual(restoredEv, makeEv(bodyOriginal, quote15));
});

test('BUG-176bba-R4-2: empty-body clear strips stale diary_body evidence/source_id on non-body nodes and persists checkpoint', () => {
  const staleNonBodyGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n4',
        kind: 'fact',
        label: '日均订单约 8 万（含大促预估）',
        parent_id: null,
        origin: 'node_input',
        stage: 'committed',
        evidence: {
          start: 44,
          end: 55,
          quote: '目前日均订单约 8 万',
          source_type: 'diary_body',
        },
      },
      {
        id: 'd_0cf5bf_2',
        kind: 'con',
        label: '分布式事务失败致超卖与状态悬挂',
        parent_id: null,
        origin: 'ai_diverged',
        stage: 'candidate',
        evidence: {
          start: 30,
          end: 43,
          quote: '拆分为订单与库存两个微服务',
          source_type: 'diary_body',
          source_id: 'n1',
        },
      },
      {
        id: 'ref_fact',
        kind: 'fact',
        label: '外部文献引文保留',
        parent_id: null,
        origin: 'reference',
        stage: 'committed',
        evidence: {
          start: 0,
          end: 8,
          quote: '文献原文片段保留',
          source_type: 'inbox_doc',
          source_id: 'doc-1',
        },
      },
    ],
    edges: [],
  };

  // Even when removedNodeIds is empty, clearing to '' must strip stale diary_body evidence and report changed=true
  const cleared = pruneGraphForText(staleNonBodyGraph, '');
  assert.equal(cleared.changed, true);
  assert.deepEqual(cleared.removedNodeIds, []);
  const n4After = cleared.graph.nodes.find((n) => n.id === 'n4');
  const d2After = cleared.graph.nodes.find((n) => n.id === 'd_0cf5bf_2');
  const refAfter = cleared.graph.nodes.find((n) => n.id === 'ref_fact');
  assert.ok(n4After && d2After && refAfter);
  assert.equal(n4After.evidence, undefined);
  assert.equal(d2After.evidence, undefined);
  assert.equal(d2After.detached_evidence_quote, undefined);
  assert.equal(refAfter.evidence?.source_type, 'inbox_doc');
  assert.equal(refAfter.evidence?.source_id, 'doc-1');

  // Partial non-empty text: surviving non-body node whose quote remains gets reanchored and dangling source_id cleared
  const partialText = '保留下来的原句：订单与库存隔离。';
  const partialGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n_gone',
        kind: 'issue',
        label: '已删除议题',
        parent_id: null,
        origin: 'body',
        evidence: { start: 0, end: 8, quote: '已删除的旧首句内容' },
      },
      {
        id: 'd_keep',
        kind: 'pro',
        label: '故障隔离',
        parent_id: null,
        origin: 'ai_diverged',
        stage: 'committed',
        evidence: {
          start: 99,
          end: 106,
          quote: '订单与库存隔离',
          source_type: 'diary_body',
          source_id: 'n_gone',
        },
      },
      {
        id: 'n_stale',
        kind: 'fact',
        label: '旧事实',
        parent_id: null,
        origin: 'node_input',
        stage: 'committed',
        evidence: {
          start: 0,
          end: 9,
          quote: '已删除的旧首句内容',
          source_type: 'diary_body',
        },
      },
    ],
    edges: [],
  };
  const partialPruned = pruneGraphForText(partialGraph, partialText);
  assert.equal(partialPruned.changed, true);
  assert.deepEqual(partialPruned.removedNodeIds, ['n_gone']);
  const dKeep = partialPruned.graph.nodes.find((n) => n.id === 'd_keep');
  assert.ok(dKeep?.evidence);
  assert.equal(
    Array.from(partialText).slice(dKeep.evidence.start, dKeep.evidence.end).join(''),
    '订单与库存隔离',
  );
  assert.equal(dKeep.evidence.source_id, undefined);
  assert.equal(partialPruned.graph.nodes.find((n) => n.id === 'n_stale')?.evidence, undefined);

  const sessionSource = fs.readFileSync(
    new URL('./useThinkingSession.ts', import.meta.url),
    'utf8',
  );
  assert.match(
    sessionSource,
    /const\s+clearBodyNodesImmediately\s*=\s*useCallback\([\s\S]*?persistPrunedCheckpoint\('',\s*pruned\.graph,\s*archivePromise\)/,
    'expected clearBodyNodesImmediately to persist empty-body checkpoint chained after archivePromise',
  );
});

test('BUG-176bba-R4-3: clearing cell 1 preserves minimal structural ancestors for non-source protected children and cleans stale evidence', () => {
  const c1 = createThinkingCell(
    '核心议题：半年订单涨到 50 万时单库如何扩展？目前日均订单约 8 万，方案 A：拆分为订单与库存两个微服务。',
    'cell-1',
  );
  const c2 = createThinkingCell(
    '关于「半年订单涨到 50 万时单库如何扩展」，我的判断是：通过读写分离与按月分区表先扛到 50 万。',
    'cell-2',
  );
  const prevCells = [c1, c2];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string, sourceId?: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return {
      start,
      end: start + Array.from(quote).length,
      quote,
      source_type: 'diary_body' as const,
      ...(sourceId ? { source_id: sourceId } : {}),
    };
  };

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '半年订单涨到 50 万单库扩展', parent_id: null, origin: 'body', evidence: makeEv(prevBody, '半年订单涨到 50 万时单库如何扩展？') },
      { id: 'n2', kind: 'option', label: '单库垂直升级', parent_id: 'n1', origin: 'body', evidence: makeEv(prevBody, '核心议题：半年订单涨到 50 万时') },
      { id: 'n3', kind: 'option', label: '订单与库存双微服务', parent_id: 'n1', origin: 'body', evidence: makeEv(prevBody, '拆分为订单与库存两个微服务') },
      { id: 'n4', kind: 'fact', label: '日均订单约 8 万（含大促预估）', parent_id: 'n1', origin: 'node_input', stage: 'committed', evidence: { start: 44, end: 55, quote: '目前日均订单约 8 万', source_type: 'diary_body' } },
      { id: 'd_0cf5bf_1', kind: 'pro', label: '订单与库存独立扩容与故障隔离', parent_id: 'n3', origin: 'ai_diverged', stage: 'committed' },
      { id: 'd_0cf5bf_2', kind: 'con', label: '分布式事务失败致超卖', parent_id: 'n3', origin: 'ai_diverged', stage: 'candidate', evidence: { start: 30, end: 43, quote: '拆分为订单与库存两个微服务', source_type: 'diary_body', source_id: 'n1' } },
      { id: 'd_0cf5bf_3', kind: 'action', label: '跨服务扣减依赖事件驱动', parent_id: 'n3', origin: 'ai_diverged', stage: 'candidate' },
      { id: 'n_manual_my5oloay_yira', kind: 'fact', label: '库存扣减使用 Redis Lua 预扣', parent_id: 'n3', origin: 'node_input', stage: 'committed' },
      { id: 'n9', kind: 'ghost_question', label: '待思考边界', parent_id: 'n1', origin: 'body' },
      { id: 'n10', kind: 'conclusion', label: '读写分离与按月分区表先扛到 50 万', parent_id: 'n1', origin: 'body', evidence: makeEv(prevBody, '通过读写分离与按月分区表先扛到 50 万') },
    ],
    edges: [
      { id: 'e_n1_n2', from: 'n1', to: 'n2', relation: '方案' },
      { id: 'e_n1_n3', from: 'n1', to: 'n3', relation: '方案' },
      { id: 'e_n1_n4', from: 'n1', to: 'n4', relation: '事实' },
      { id: 'e_n3_d1', from: 'n3', to: 'd_0cf5bf_1', relation: '优势' },
      { id: 'e_n3_d2', from: 'n3', to: 'd_0cf5bf_2', relation: '风险' },
      { id: 'e_n3_d3', from: 'n3', to: 'd_0cf5bf_3', relation: '行动' },
      { id: 'e_n3_m', from: 'n3', to: 'n_manual_my5oloay_yira', relation: '补充' },
      { id: 'e_n1_n9', from: 'n1', to: 'n9', relation: '盲点' },
      { id: 'e_n1_n10', from: 'n1', to: 'n10', relation: '结论' },
    ],
  };

  const owners = new Map<string, string>([
    ['n1', 'cell-1'],
    ['n2', 'cell-1'],
    ['n3', 'cell-1'],
    ['n9', 'cell-2'],
    ['n10', 'cell-2'],
  ]);

  const afterC1Cells = [{ ...c1, text: '' }, c2];
  const afterC1Body = serializeCells(afterC1Cells);
  const res = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans: computeCellSpans(afterC1Cells),
    nextBody: afterC1Body,
    changedCellId: 'cell-1',
    action: 'clear',
    cellOwnerMap: owners,
  });

  // Leaf body sibling n2 is removed; structural ancestors n1 and n3 stay intact for protected children
  assert.deepEqual(res.removedNodeIds, ['n2']);
  assert.equal(res.nextOwnerMap.has('n1'), false);
  assert.equal(res.nextOwnerMap.has('n3'), false);

  const byId = new Map(res.graph.nodes.map((n) => [n.id, n]));
  assert.equal(byId.get('n1')?.parent_id, null);
  assert.equal(byId.get('n1')?.evidence, undefined);
  assert.match(byId.get('n1')?.note ?? '', /来源正文已清空/);
  assert.equal(byId.get('n3')?.parent_id, 'n1');
  assert.equal(byId.get('n3')?.evidence, undefined);
  assert.match(byId.get('n3')?.note ?? '', /来源正文已清空/);
  assert.equal(byId.get('n4')?.parent_id, 'n1');
  assert.equal(byId.get('n4')?.evidence, undefined);
  assert.equal(byId.get('d_0cf5bf_2')?.evidence, undefined);
  for (const childId of ['d_0cf5bf_1', 'd_0cf5bf_2', 'd_0cf5bf_3', 'n_manual_my5oloay_yira']) {
    assert.equal(byId.get(childId)?.parent_id, 'n3', `expected ${childId} to remain under n3`);
  }

  // Clearing cell 2 afterwards removes n9/n10, keeps n1 -> n3 -> 4 children and n1 -> n4 intact
  const afterBoth = pruneGraphForText(res.graph, '');
  assert.deepEqual(new Set(afterBoth.removedNodeIds), new Set(['n9', 'n10']));
  const byIdBoth = new Map(afterBoth.graph.nodes.map((n) => [n.id, n]));
  assert.equal(byIdBoth.get('n3')?.parent_id, 'n1');
  assert.equal(byIdBoth.get('n4')?.parent_id, 'n1');
  for (const childId of ['d_0cf5bf_1', 'd_0cf5bf_2', 'd_0cf5bf_3', 'n_manual_my5oloay_yira']) {
    assert.equal(byIdBoth.get(childId)?.parent_id, 'n3');
  }
});


