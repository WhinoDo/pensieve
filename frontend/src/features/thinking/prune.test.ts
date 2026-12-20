import assert from 'node:assert/strict';
import test from 'node:test';
import {
  areNormalizedTextsCharEquivalent,
  capturePrunedTombstones,
  detectTextDeletion,
  hasMatchingPrunedTombstone,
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
