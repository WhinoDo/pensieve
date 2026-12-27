import assert from 'node:assert/strict';
import test from 'node:test';
import {
  CELL_OWNER_MAP_STORAGE_PREFIX,
  buildCellNodeIndex,
  computeCellSpans,
  createThinkingCell,
  lookupCellLayoutSnapshot,
  mapGlobalCpSpanToCellUtf16,
  planGhostInsertionInCells,
  pruneCellOwnerMapForNodes,
  pruneGraphForCellChange,
  readStoredCellOwnerMap,
  rememberCellLayoutSnapshot,
  resolveEditedCellId,
  resolveSingleEditedCellId,
  restoreCellsForBody,
  serializeCells,
  shiftGraphEvidenceForCellEdit,
  splitBodyIntoCells,
  writeStoredCellOwnerMap,
} from './thinkingCells.ts';
import { verifyCodePointEvidence, type ThinkingGraphState } from '../thinking/types.ts';

test('splitBodyIntoCells and serializeCells round-trip losslessly and protect legacy templates', () => {
  // 1) 空文本
  const emptyCells = splitBodyIntoCells('');
  assert.equal(emptyCells.length, 1);
  assert.equal(serializeCells(emptyCells), '');

  // 2) 多段自由写作（含 emoji 与 3+ 连续换行）
  const multi = '第一段💡议题\n第二行细节\n\n第二段方案\n\n\n第三段结论';
  const split = splitBodyIntoCells(multi);
  assert.equal(split.length, 3);
  assert.equal(serializeCells(split), multi);
  assert.equal(split[0]?.text, '第一段💡议题\n第二行细节');
  assert.equal(split[1]?.text, '第二段方案\n');
  assert.equal(split[2]?.text, '第三段结论');

  // 3) 缓存 cells 与 body 严格一致时保留原格 ID 与格内空行
  const manual = [
    createThinkingCell('A\n\n格内保留空行', 'c1'),
    createThinkingCell('B', 'c2'),
  ];
  const restored = restoreCellsForBody(serializeCells(manual), manual);
  assert.deepEqual(
    restored.map((c) => c.id),
    ['c1', 'c2'],
  );
  assert.equal(restored[0]?.text, 'A\n\n格内保留空行');

  // 4) 缓存失配时自动按 body 重新切分
  const fallback = restoreCellsForBody('X\n\nY', manual);
  assert.equal(fallback.length, 2);
  assert.equal(fallback[0]?.text, 'X');
  assert.equal(fallback[1]?.text, 'Y');

  // 5) 含旧版模板头日记保持单格，不拆碎模板
  const legacy = '【开头】\n日期：2026-12-20\n\n【状态】\n精力：好\n\n【内容】\n今日复盘。';
  const legacyCells = splitBodyIntoCells(legacy);
  assert.equal(legacyCells.length, 1);
  assert.equal(legacyCells[0]?.text, legacy);
});

test('pruneGraphForCellChange deletes only target cell body cards, preserves non-body nodes, and shifts downstream offsets with Unicode emoji', () => {
  const c1 = createThinkingCell('议题💡：思考格同步设计', 'cell-1');
  const c2 = createThinkingCell('方案：清空单格零延迟移除', 'cell-2');
  const c3 = createThinkingCell('结论：下方格偏移精确平移', 'cell-3');
  const prevCells = [c1, c2, c3];
  const prevSpans = computeCellSpans(prevCells);
  const fullBody = serializeCells(prevCells);
  const cp1Start = prevSpans[0]!.cpStart;
  const cp1End = prevSpans[0]!.cpEnd;
  const cp2Start = prevSpans[1]!.cpStart;
  const cp2End = prevSpans[1]!.cpEnd;
  const cp3Start = prevSpans[2]!.cpStart;
  const cp3End = prevSpans[2]!.cpEnd;

  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '思考格同步设计',
        parent_id: null,
        origin: 'body',
        evidence: { start: cp1Start, end: cp1End, quote: c1.text },
      },
      {
        id: 'n2',
        kind: 'option',
        label: '清空单格零延迟移除',
        parent_id: 'n1',
        origin: 'body',
        evidence: { start: cp2Start, end: cp2End, quote: c2.text },
      },
      {
        id: 'n2_ind',
        kind: 'fact',
        label: '单格无 quote 归纳卡',
        parent_id: 'n1',
        origin: 'body',
      },
      {
        id: 'g2',
        kind: 'ghost_question',
        label: '待思考：如何处理删格？',
        parent_id: 'n2',
      },
      {
        id: 'n2_manual',
        kind: 'fact',
        label: '手改保留卡',
        parent_id: 'n2',
        origin: 'node_input',
        evidence: { start: cp2Start, end: cp2End, quote: c2.text },
      },
      {
        id: 'n3',
        kind: 'conclusion',
        label: '下方格偏移精确平移',
        parent_id: 'n1',
        origin: 'body',
        evidence: { start: cp3Start, end: cp3End, quote: c3.text },
      },
      {
        id: 'src1',
        kind: 'source',
        label: '外部文献源',
        parent_id: 'n2',
        origin: 'reference',
      },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '方案' },
      { id: 'e1i', from: 'n1', to: 'n2_ind', relation: '归纳' },
      { id: 'e2g', from: 'n2', to: 'g2', relation: '追问' },
      { id: 'e2m', from: 'n2', to: 'n2_manual', relation: '手改' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '结论' },
      { id: 'e2s', from: 'n2', to: 'src1', relation: '文献', edge_kind: 'reference_link' },
    ],
  };

  const ownerMap = new Map<string, string>([['n2_ind', 'cell-2']]);
  const index = buildCellNodeIndex(graph, prevSpans, ownerMap);
  assert.deepEqual(new Set(index.nodeIdsByCellId.get('cell-2')), new Set(['n2', 'n2_ind', 'g2']));
  assert.equal(index.cellIdByNodeId.get('n2_manual'), undefined);
  assert.equal(index.cellIdByNodeId.get('src1'), undefined);
  assert.equal(fullBody.length > 0, true);

  // 1) 删除第 2 格：仅移除 n2 / n2_ind / g2；n1 / n3 / n2_manual / src1 完好保留，且 n3 偏移左移精准命中新正文
  const afterDeleteCells = [c1, c3];
  const nextSpans = computeCellSpans(afterDeleteCells);
  const nextBody = serializeCells(afterDeleteCells);
  const deleted = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    changedCellId: 'cell-2',
    action: 'delete',
    cellOwnerMap: ownerMap,
  });

  assert.equal(deleted.changed, true);
  assert.deepEqual(new Set(deleted.removedNodeIds), new Set(['n2', 'n2_ind', 'g2']));
  assert.equal(deleted.nextOwnerMap.has('n2_ind'), false);

  const survivingIds = new Set(deleted.graph.nodes.map((n) => n.id));
  assert.deepEqual(survivingIds, new Set(['n1', 'n2_manual', 'n3', 'src1']));
  const n3After = deleted.graph.nodes.find((n) => n.id === 'n3')!;
  assert.equal(n3After.evidence?.start, nextSpans[1]!.cpStart);
  assert.equal(n3After.evidence?.end, nextSpans[1]!.cpEnd);
  assert.equal(Array.from(nextBody).slice(n3After.evidence!.start, n3After.evidence!.end).join(''), c3.text);

  // 受保护的手改卡平滑重挂到存活祖先 n1
  assert.equal(deleted.graph.nodes.find((n) => n.id === 'n2_manual')?.parent_id, 'n1');

  // 2) 在第 1 格内局部大幅改写（replace）：仅影响 cell-1，cell-3 纹丝不动且偏移跟随平移
  const c1Edited = createThinkingCell('全新议题：改写第一格测试', 'cell-1');
  const editedCells = [c1Edited, c3];
  const editedSpans = computeCellSpans(editedCells);
  const editedBody = serializeCells(editedCells);
  const replaced = pruneGraphForCellChange({
    graph: deleted.graph,
    prevSpans: nextSpans,
    nextSpans: editedSpans,
    nextBody: editedBody,
    changedCellId: 'cell-1',
    action: 'replace',
    cellOwnerMap: deleted.nextOwnerMap,
  });
  assert.equal(replaced.changed, true);
  assert.deepEqual(replaced.removedNodeIds, ['n1']);
  const n3AfterEdit = replaced.graph.nodes.find((n) => n.id === 'n3')!;
  assert.equal(n3AfterEdit.evidence?.start, editedSpans[1]!.cpStart);
  assert.equal(Array.from(editedBody).slice(n3AfterEdit.evidence!.start, n3AfterEdit.evidence!.end).join(''), c3.text);

  // 3) 上方格普通追加字数：shiftGraphEvidenceForCellEdit 实时平移下方格证据偏移
  const c1Longer = createThinkingCell('全新议题：改写第一格测试并追加说明文字', 'cell-1');
  const longerCells = [c1Longer, c3];
  const longerSpans = computeCellSpans(longerCells);
  const longerBody = serializeCells(longerCells);
  const shifted = shiftGraphEvidenceForCellEdit({
    graph: replaced.graph,
    prevSpans: editedSpans,
    nextSpans: longerSpans,
    nextBody: longerBody,
    cellOwnerMap: replaced.nextOwnerMap,
  });
  assert.equal(shifted.changed, true);
  const n3Shifted = shifted.graph.nodes.find((n) => n.id === 'n3')!;
  assert.equal(n3Shifted.evidence?.start, longerSpans[1]!.cpStart);
  const localSpan = mapGlobalCpSpanToCellUtf16(longerSpans[1]!, n3Shifted.evidence!.start, n3Shifted.evidence!.end);
  assert.deepEqual(localSpan, { start: 0, end: c3.text.length });
});

test('planGhostInsertionInCells reuses existing cell, fills trailing empty cell, or appends dedicated answer cell', () => {
  const prefix = '关于「边界条件」，我的判断是：';
  const nonEmpty = [createThinkingCell('主议题内容', 'c1')];
  const appended = planGhostInsertionInCells(nonEmpty, prefix, -1, -1);
  assert.equal(appended.mode, 'append');
  assert.equal(appended.cells.length, 2);
  assert.equal(appended.cells[1]?.text, prefix);
  assert.equal(appended.focusUtf16Offset, prefix.length);

  const withEmptyTail = [createThinkingCell('主议题内容', 'c1'), createThinkingCell('', 'c2')];
  const filled = planGhostInsertionInCells(withEmptyTail, prefix, -1, -1);
  assert.equal(filled.mode, 'fill-empty');
  assert.equal(filled.cells.length, 2);
  assert.equal(filled.cellId, 'c2');
  assert.equal(filled.cells[1]?.text, prefix);

  const existingBody = serializeCells(appended.cells);
  const start = existingBody.indexOf(prefix);
  const reused = planGhostInsertionInCells(appended.cells, prefix, start, start + prefix.length);
  assert.equal(reused.mode, 'existing');
  assert.equal(reused.cellId, appended.cellId);
});

test('200-cell Emoji surrogate-pair document: binary-search span lookup, local evidence shift, and zero-alloc deletion diff stay exact', async () => {
  const { findCellSpanForUtf16Offset } = await import('./thinkingCells.ts');
  const { detectTextDeletion, nonWhitespaceLength } = await import('../thinking/prune.ts');
  const { verifyCodePointEvidence } = await import('../thinking/types.ts');

  const cells = Array.from({ length: 120 }, (_, i) =>
    createThinkingCell(
      `第 ${i + 1} 格纪要 🚀：关键结论「P99_${i + 1} 延迟收敛在 2ms 内」经实测成立 🔬。`,
      `c_${i}`,
    ),
  );
  const prevSpans = computeCellSpans(cells);
  const prevBody = serializeCells(cells);

  // Verify binary search hits exact span & inter-cell separator gap snaps to preceding cell
  const sp60 = prevSpans[60]!;
  assert.equal(findCellSpanForUtf16Offset(prevSpans, sp60.utf16Start)?.id, 'c_60');
  assert.equal(findCellSpanForUtf16Offset(prevSpans, sp60.utf16End)?.id, 'c_60');
  assert.equal(findCellSpanForUtf16Offset(prevSpans, sp60.utf16End + 1)?.id, 'c_60');

  const nodes = prevSpans.map((sp, i) => {
    const quote = `P99_${i + 1} 延迟收敛在 2ms 内`;
    const uIdx = sp.text.indexOf(quote);
    const cpPrefix = Array.from(sp.text.slice(0, uIdx)).length;
    const cpQuote = Array.from(quote).length;
    return {
      id: `n_${i}`,
      kind: 'conclusion' as const,
      label: `结论 #${i + 1}`,
      parent_id: i === 0 ? null : 'n_0',
      origin: 'body' as const,
      stage: 'committed' as const,
      evidence: {
        start: sp.cpStart + cpPrefix,
        end: sp.cpStart + cpPrefix + cpQuote,
        quote,
      },
    };
  });

  // Insert Emoji + CJK in cell 0 -> shifts all 119 downstream cells by exact code points (not UTF-16 units!)
  const nextCells = cells.map((c, i) => (i === 0 ? { ...c, text: `⚡${c.text}🎯` } : c));
  const nextSpans = computeCellSpans(nextCells);
  const nextBody = serializeCells(nextCells);

  const diff = detectTextDeletion(prevBody, nextBody);
  assert.equal(diff.hasRemovalOrEdit, false);
  assert.equal(diff.addedChars, 2);
  assert.equal(nonWhitespaceLength(nextBody) - nonWhitespaceLength(prevBody), 2);

  const shifted = shiftGraphEvidenceForCellEdit({
    graph: { nodes, edges: [] },
    prevSpans,
    nextSpans,
    nextBody,
    cellOwnerMap: new Map(),
  });
  assert.equal(shifted.changed, true);
  for (const node of shifted.graph.nodes) {
    assert.notEqual(verifyCodePointEvidence(nextBody, node.evidence), null, `Failed on ${node.id}`);
  }
});

test('rememberCellLayoutSnapshot and lookupCellLayoutSnapshot preserve empty middle cells across reset and checkpoint restore', () => {
  const store = new Map<string, string>();
  const prevStorage = (globalThis as { localStorage?: Storage }).localStorage;
  (globalThis as { localStorage?: unknown }).localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, val: string) => {
      store.set(key, val);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
  };
  try {
    const cellsWithEmptyMiddle = [
      createThinkingCell('🚀👨‍💻 压测记录 🛠️✨：第一格复合表情符号', 'c_emoji'),
      createThinkingCell('', 'c_empty_mid'),
      createThinkingCell('[P0] 阻断级崩溃缺陷与 [0, 1] 概率区间约束', 'c_brackets'),
    ];
    const body = serializeCells(cellsWithEmptyMiddle);
    assert.equal(body.includes('\n\n\n\n'), true);

    rememberCellLayoutSnapshot('diary-2026-12-06', body, cellsWithEmptyMiddle);
    const snapshot = lookupCellLayoutSnapshot('diary-2026-12-06', body);
    assert.ok(snapshot);
    // 验证紧凑存储零正文副本：存储 JSON 中不含完整正文文本
    const rawStored = store.get('pensieve-cell-layout-history-v1:diary-2026-12-06') ?? '';
    assert.equal(rawStored.includes('概率区间约束'), false);

    // 验证当 primary cached 为非空但失配的占位格（如 [{id:'init', text:''}]）时，restoreCellsForBody 通过 fallbackScopeKey 自动回查成功
    const mismatchedPrimary = [createThinkingCell('', 'init_placeholder')];
    const restored = restoreCellsForBody(body, mismatchedPrimary, 'diary-2026-12-06');
    assert.equal(restored.length, 3);
    assert.deepEqual(
      restored.map((c) => ({ id: c.id, text: c.text })),
      [
        { id: 'c_emoji', text: '🚀👨‍💻 压测记录 🛠️✨：第一格复合表情符号' },
        { id: 'c_empty_mid', text: '' },
        { id: 'c_brackets', text: '[P0] 阻断级崩溃缺陷与 [0, 1] 概率区间约束' },
      ],
    );
  } finally {
    if (prevStorage === undefined) {
      delete (globalThis as { localStorage?: Storage }).localStorage;
    } else {
      (globalThis as { localStorage?: Storage }).localStorage = prevStorage;
    }
  }
});

test('resolveNodeCellId attributes un-evidenced multi-cell body cards to their lexical source cell over stale activeRunCellId ownerMap', () => {
  const cells = [
    createThinkingCell(
      '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦 今天先排查渲染引擎的代理对与复合 Emoji 索引问题，确认多字节字符长度计算是否准确。',
      'cell-1',
    ),
    createThinkingCell('', 'cell-2'),
    createThinkingCell('   ', 'cell-3'),
    createThinkingCell(
      '[P0] 修复跨思考格映射在复合 Emoji 下的偏移漏洞，避免高亮错位。\n[0, 1] 区间边界必须与 Python Code Point 切片保持一致，不能吞掉左括号。\n[2027] 完成全链路回归校验，并把测试结论归档到年度技术报告。',
      'cell-4',
    ),
  ];
  const spans = computeCellSpans(cells);
  const graph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '渲染引擎代理与复合 Emoji 索引问题排查',
        parent_id: null,
        origin: 'body',
      },
      {
        id: 'n2',
        kind: 'action',
        label: '代理对映射漏洞修复',
        parent_id: 'n1',
        origin: 'body',
      },
      {
        id: 'n3',
        kind: 'fact',
        label: '区间边界与 Python 切片一致',
        parent_id: 'n1',
        origin: 'body',
      },
      {
        id: 'n4',
        kind: 'action',
        label: '完成全链路回归校验',
        parent_id: 'n1',
        origin: 'body',
      },
      {
        id: 'n_ind',
        kind: 'fact',
        label: '单格无 quote 归纳卡',
        parent_id: 'n1',
        origin: 'body',
      },
    ],
    edges: [],
  };
  const staleOwnerMap = new Map<string, string>([
    ['n1', 'cell-4'],
    ['n2', 'cell-4'],
    ['n3', 'cell-4'],
    ['n4', 'cell-4'],
    ['n_ind', 'cell-2'],
  ]);

  const index = buildCellNodeIndex(graph, spans, staleOwnerMap);
  assert.equal(index.cellIdByNodeId.get('n1'), 'cell-1');
  assert.equal(index.cellIdByNodeId.get('n2'), 'cell-4');
  assert.equal(index.cellIdByNodeId.get('n3'), 'cell-4');
  assert.equal(index.cellIdByNodeId.get('n4'), 'cell-4');
  assert.equal(index.cellIdByNodeId.get('n_ind'), 'cell-2');
  assert.deepEqual(index.nodeIdsByCellId.get('cell-1'), ['n1']);
  assert.deepEqual(new Set(index.nodeIdsByCellId.get('cell-4')), new Set(['n2', 'n3', 'n4']));
});

test('BUG-4048cb-R2-2: resolveEditedCellId tracks actual diff span and owner-mapped synonym cards clear cleanly with cell 2', () => {
  const c1 = createThinkingCell(
    '核心议题：本地知识库是否应该默认开启全量向量索引？核心约束：内存占用必须严格控制在 512MB 以内，且冷启动延迟不能超过 300 毫秒。',
    'cell-1',
  );
  const c2 = createThinkingCell(
    '从资源上限来看，离线检索系统应当将常驻内存压到半个 G 以下，同时保证程序刚打开时在 0.3 秒内响应完毕。',
    'cell-2',
  );
  const prevBody = `${c1.text}\n\n`;
  const nextBody = serializeCells([c1, c2]);
  const spans = computeCellSpans([c1, c2]);

  assert.equal(resolveEditedCellId(prevBody, nextBody, spans, 'cell-1'), 'cell-2');
  assert.equal(resolveSingleEditedCellId(prevBody, nextBody, spans), 'cell-2');
  assert.equal(resolveEditedCellId(c1.text, `${c1.text}\n\n`, spans, 'cell-1'), 'cell-1');
  assert.equal(resolveSingleEditedCellId(c1.text, `${c1.text}\n\n`, spans), null);
  assert.equal(resolveEditedCellId('', nextBody, spans, 'cell-1'), 'cell-1');
  assert.equal(resolveSingleEditedCellId('', nextBody, spans), null);

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '议题', parent_id: null, evidence: { start: 5, end: 15, quote: c1.text.slice(5, 15) } },
      { id: 'n2', kind: 'option', label: '全量', parent_id: 'n1', evidence: { start: 15, end: 25, quote: c1.text.slice(15, 25) } },
      { id: 'n3', kind: 'option', label: '增量', parent_id: 'n1', evidence: { start: 25, end: 35, quote: c1.text.slice(25, 35) } },
      { id: 'n4', kind: 'con', label: '内存高', parent_id: 'n2', evidence: { start: 30, end: 48, quote: c1.text.slice(30, 48) } },
      { id: 'n5', kind: 'pro', label: '延迟低', parent_id: 'n3', evidence: { start: 52, end: 64, quote: c1.text.slice(52, 64) } },
      { id: 'n6', kind: 'fact', label: '内存限制 512MB', parent_id: 'n1' },
      { id: 'n7', kind: 'fact', label: '冷启动延迟 300ms', parent_id: 'n1' },
      { id: 'n8', kind: 'fact', label: '内存压到半个G', parent_id: 'n1', evidence: { start: spans[1]!.cpStart, end: spans[1]!.cpStart + 10, quote: c2.text.slice(0, 10) } },
      { id: 'n9', kind: 'fact', label: '0.3秒内响应', parent_id: 'n1', evidence: { start: spans[1]!.cpStart + 15, end: spans[1]!.cpStart + 25, quote: c2.text.slice(15, 25) } },
    ],
    edges: [],
  };
  const ownerMap = new Map<string, string>([
    ['n6', 'cell-2'],
    ['n7', 'cell-2'],
  ]);
  const idx = buildCellNodeIndex(graph, spans, ownerMap);
  assert.equal(idx.nodeIdsByCellId.get('cell-1')?.length, 5);
  assert.deepEqual(new Set(idx.nodeIdsByCellId.get('cell-2')), new Set(['n6', 'n7', 'n8', 'n9']));

  const cleared = pruneGraphForCellChange({
    graph,
    prevSpans: spans,
    nextSpans: computeCellSpans([c1, { ...c2, text: '' }]),
    nextBody: `${c1.text}\n\n`,
    changedCellId: 'cell-2',
    action: 'clear',
    cellOwnerMap: ownerMap,
  });
  assert.deepEqual(new Set(cleared.removedNodeIds), new Set(['n6', 'n7', 'n8', 'n9']));
  assert.equal(cleared.graph.nodes.length, 5);
  assert.equal(cleared.nextOwnerMap.size, 0);
});

test('BUG-16039f-R2-1: persisted cellOwnerMap survives reload/nav with verbatim duplicate cells and clears cell 1 cleanly', () => {
  const store = new Map<string, string>();
  const prevStorage = (globalThis as { localStorage?: Storage }).localStorage;
  (globalThis as { localStorage?: unknown }).localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, val: string) => {
      store.set(key, val);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
  };
  try {
    const scope = 'diary-2026-10-02';
    const sentence =
      '核心议题：桌面端本地检索索引架构怎么选型？硬约束：常驻内存必须严格控制在 150MB 以内，且冷启动耗时不能超过 300 毫秒。';
    const c1 = createThinkingCell(sentence, 'cell-1');
    const c2 = createThinkingCell(sentence, 'cell-2');

    const initialOwners = new Map<string, string>([
      ['n1', 'cell-1'],
      ['n2', 'cell-1'],
      ['n3', 'cell-1'],
      ['n_stale', 'cell-1'],
    ]);
    writeStoredCellOwnerMap(scope, initialOwners);
    assert.equal(store.has(`${CELL_OWNER_MAP_STORAGE_PREFIX}${scope}`), true);

    // 模拟切页返回/刷新后从 localStorage 恢复，并按图谱存活节点裁剪失效键
    const restored = readStoredCellOwnerMap(scope);
    assert.equal(restored.get('n1'), 'cell-1');
    const pruned = pruneCellOwnerMapForNodes(restored, new Set(['n1', 'n2', 'n3']));
    assert.ok(pruned);
    assert.equal(pruned.has('n_stale'), false);
    writeStoredCellOwnerMap(scope, pruned);

    // 追加逐字完全相同的思考格 2，并写入其新生无 evidence 卡片归属
    const nextOwners = readStoredCellOwnerMap(scope);
    nextOwners.set('n4', 'cell-2');
    nextOwners.set('n6', 'cell-2');
    writeStoredCellOwnerMap(scope, nextOwners);

    const spans = computeCellSpans([c1, c2]);
    const graph: ThinkingGraphState = {
      nodes: [
        { id: 'n1', kind: 'issue', label: '桌面端本地检索索引架构选型', parent_id: null, origin: 'body' },
        { id: 'n2', kind: 'option', label: '内存优化索引', parent_id: 'n1', origin: 'body' },
        { id: 'n3', kind: 'option', label: '计算密集型索引', parent_id: 'n1', origin: 'body' },
        { id: 'n4', kind: 'pro', label: '内存占用低', parent_id: 'n2', origin: 'body' },
        { id: 'n6', kind: 'pro', label: '计算密集型高效', parent_id: 'n3', origin: 'body' },
      ],
      edges: [
        { id: 'e12', from: 'n1', to: 'n2', relation: '方案' },
        { id: 'e13', from: 'n1', to: 'n3', relation: '方案' },
        { id: 'e24', from: 'n2', to: 'n4', relation: '优势' },
        { id: 'e36', from: 'n3', to: 'n6', relation: '优势' },
      ],
    };

    const rehydratedOwners = readStoredCellOwnerMap(scope);
    const index = buildCellNodeIndex(graph, spans, rehydratedOwners);
    assert.deepEqual(new Set(index.nodeIdsByCellId.get('cell-1')), new Set(['n1', 'n2', 'n3']));
    assert.deepEqual(new Set(index.nodeIdsByCellId.get('cell-2')), new Set(['n4', 'n6']));

    // 清空思考格 1：n1/n2/n3 必须被完整删除，cell-2 的 n4/n6 保留且不得被级联误删或吸收 n1/n2/n3
    const cleared = pruneGraphForCellChange({
      graph,
      prevSpans: spans,
      nextSpans: computeCellSpans([createThinkingCell('', 'cell-1'), c2]),
      nextBody: `\n\n${c2.text}`,
      changedCellId: 'cell-1',
      action: 'clear',
      cellOwnerMap: rehydratedOwners,
    });
    assert.deepEqual(new Set(cleared.removedNodeIds), new Set(['n1', 'n2', 'n3']));
    assert.deepEqual(new Set(cleared.graph.nodes.map((n) => n.id)), new Set(['n4', 'n6']));
    assert.equal(cleared.nextOwnerMap.get('n4'), 'cell-2');
    assert.equal(cleared.nextOwnerMap.get('n6'), 'cell-2');
    assert.equal(cleared.nextOwnerMap.has('n1'), false);

    // 坏 JSON 安全回退为空映射，空映射写入时移除 storage key
    store.set(`${CELL_OWNER_MAP_STORAGE_PREFIX}${scope}`, '{broken');
    assert.equal(readStoredCellOwnerMap(scope).size, 0);
    writeStoredCellOwnerMap(scope, new Map());
    assert.equal(store.has(`${CELL_OWNER_MAP_STORAGE_PREFIX}${scope}`), false);
  } finally {
    if (prevStorage === undefined) {
      delete (globalThis as { localStorage?: Storage }).localStorage;
    } else {
      (globalThis as { localStorage?: Storage }).localStorage = prevStorage;
    }
  }
});

test('BUG-16039f-R2-2: resolveNodeCellId never steals cell-2 directOwner cards to un-evidenced cell-1 and clear cell-1 preserves cell-2 child cards', () => {
  const c1 = createThinkingCell(
    '核心议题：桌面端本地检索索引架构怎么选型？硬约束：常驻内存必须严格控制在 150MB 以内，且冷启动耗时不能超过 300 毫秒。',
    'cell-1',
  );
  const c2 = createThinkingCell(
    '另外要注意，离线搜索方案的内存开销上限绝不能突破 150MB 红线，而且应用冷启动时间必须压在 0.3 秒以下。',
    'cell-2',
  );
  const spans = computeCellSpans([c1, c2]);
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '桌面端本地检索索引架构选型', parent_id: null, origin: 'body' },
      { id: 'n3', kind: 'option', label: '多索引分片', parent_id: 'n1', origin: 'body' },
      { id: 'n10', kind: 'pro', label: '单索引内存占用低', parent_id: 'n1', origin: 'body' },
      { id: 'n11', kind: 'con', label: '分片管理复杂', parent_id: 'n3', origin: 'body' },
    ],
    edges: [
      { id: 'e13', from: 'n1', to: 'n3', relation: '方案' },
      { id: 'e110', from: 'n1', to: 'n10', relation: '优势' },
      { id: 'e311', from: 'n3', to: 'n11', relation: '短板' },
    ],
  };

  // 场景 A：第 1 格无 evidence 但持有 directOwner（持久化恢复后）
  const ownersWithCell1 = new Map<string, string>([
    ['n1', 'cell-1'],
    ['n3', 'cell-1'],
    ['n10', 'cell-2'],
    ['n11', 'cell-2'],
  ]);
  const indexA = buildCellNodeIndex(graph, spans, ownersWithCell1);
  assert.equal(indexA.cellIdByNodeId.get('n10'), 'cell-2');
  assert.equal(indexA.cellIdByNodeId.get('n11'), 'cell-2');
  assert.deepEqual(new Set(indexA.nodeIdsByCellId.get('cell-1')), new Set(['n1', 'n3']));
  assert.deepEqual(new Set(indexA.nodeIdsByCellId.get('cell-2')), new Set(['n10', 'n11']));

  // 清空第 1 格时，仅删 n1/n3，第 2 格的 n10 与挂在 n3 下的 n11 必须保留且 n11 平滑重挂为根节点
  const clearedA = pruneGraphForCellChange({
    graph,
    prevSpans: spans,
    nextSpans: computeCellSpans([createThinkingCell('', 'cell-1'), c2]),
    nextBody: `\n\n${c2.text}`,
    changedCellId: 'cell-1',
    action: 'clear',
    cellOwnerMap: ownersWithCell1,
  });
  assert.deepEqual(new Set(clearedA.removedNodeIds), new Set(['n1', 'n3']));
  assert.deepEqual(new Set(clearedA.graph.nodes.map((n) => n.id)), new Set(['n10', 'n11']));
  assert.equal(clearedA.graph.nodes.find((n) => n.id === 'n11')?.parent_id, null);

  // 场景 B：兼容旧会话（第 1 格无 evidence 且丢失 directOwner），n10 仍不得被词法匹配强行夺走
  const ownersCell2Only = new Map<string, string>([
    ['n10', 'cell-2'],
    ['n11', 'cell-2'],
  ]);
  const indexB = buildCellNodeIndex(graph, spans, ownersCell2Only);
  assert.equal(indexB.cellIdByNodeId.get('n10'), 'cell-2');
  assert.equal(indexB.cellIdByNodeId.get('n11'), 'cell-2');

  // 场景 C：即使第 1 格没有任何卡片，弱词法（仅 2 个 bigram 命中）也不得覆盖第 2 格的 directOwner
  const sparseGraph: ThinkingGraphState = {
    nodes: [{ id: 'n10', kind: 'pro', label: '单索引内存占用低', parent_id: null, origin: 'body' }],
    edges: [],
  };
  const indexC = buildCellNodeIndex(sparseGraph, spans, new Map([['n10', 'cell-2']]));
  assert.equal(indexC.cellIdByNodeId.get('n10'), 'cell-2');
});

test('BUG-299cb0-R1-1: shiftGraphEvidenceForCellEdit clears mismatched evidence after mid-sentence insertion', () => {
  const prevText =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而考虑引入 Kafka 批量削峰。';
  const nextText =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而如果不加限流直接考虑引入 Kafka 批量削峰。';
  const q1 =
    '为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而考虑引入 Kafka 批量削峰';
  const prevCells = [createThinkingCell(prevText, 'cell-1')];
  const nextCells = [createThinkingCell(nextText, 'cell-1')];
  const prevSpans = computeCellSpans(prevCells);
  const nextSpans = computeCellSpans(nextCells);

  const res = shiftGraphEvidenceForCellEdit({
    graph: {
      nodes: [
        {
          id: 'n1',
          kind: 'issue',
          label: '数据库锁竞争与 Kafka 削峰',
          parent_id: null,
          evidence: { start: 0, end: Array.from(q1).length, quote: q1 },
        },
      ],
      edges: [],
    },
    prevSpans,
    nextSpans,
    nextBody: nextText,
    cellOwnerMap: new Map(),
  });
  assert.equal(res.changed, true);
  assert.equal(res.graph.nodes[0]?.evidence, undefined);
});

test('BUG-299cb0-R4-1: inserting blank sandwich cell shifts downstream code-point evidence offsets by +2', () => {
  const c0 = createThinkingCell('🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀', 'cell-0');
  const c1 = createThinkingCell('   ', 'cell-1');
  const c2 = createThinkingCell('', 'cell-2');
  const q2 = '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。';
  const q3 = '[2027] 路线图保留多端离线同步接口。';
  const c3 = createThinkingCell(`${q2}\n[0, 1] 状态机只允许从 0 单调递增到 1。\n${q3}`, 'cell-3');

  const prevCells = [c0, c1, c2, c3];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '表情记录', parent_id: null, evidence: makeEv(prevBody, '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦') },
      { id: 'n2', kind: 'fact', label: '首屏延迟约束', parent_id: 'n1', evidence: makeEv(prevBody, q2) },
      { id: 'n3', kind: 'fact', label: '离线同步接口', parent_id: 'n1', evidence: makeEv(prevBody, q3) },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '' },
    ],
  };

  const inserted = createThinkingCell('', 'cell-new');
  const nextCells = [c0, c1, inserted, c2, c3];
  const nextBody = serializeCells(nextCells);
  const nextSpans = computeCellSpans(nextCells);

  const shifted = shiftGraphEvidenceForCellEdit({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    cellOwnerMap: new Map(),
  });
  assert.equal(shifted.changed, true);

  const n1 = shifted.graph.nodes.find((n) => n.id === 'n1')!;
  const n2 = shifted.graph.nodes.find((n) => n.id === 'n2')!;
  const n3 = shifted.graph.nodes.find((n) => n.id === 'n3')!;
  // 上游格 0 偏移不变，下游格 3 平移 +2 码点
  assert.equal(n1.evidence?.start, graph.nodes[0]!.evidence?.start);
  assert.equal(n2.evidence?.start, graph.nodes[1]!.evidence!.start + 2);
  assert.equal(n2.evidence?.end, graph.nodes[1]!.evidence!.end + 2);
  assert.equal(n3.evidence?.start, graph.nodes[2]!.evidence!.start + 2);
  assert.equal(n3.evidence?.end, graph.nodes[2]!.evidence!.end + 2);
  assert.ok(verifyCodePointEvidence(nextBody, n2.evidence));
  assert.ok(verifyCodePointEvidence(nextBody, n3.evidence));
});

test('BUG-299cb0-R4-2: deleting ZWJ emoji from cell 0 prunes n1 without stealing it to cell 4, and stripping evidence preserves directOwner', () => {
  const emojiLine = '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦';
  const c0 = createThinkingCell(`${emojiLine}\n\n🏳️‍🌈👩‍🚀`, 'cell-0');
  const c1 = createThinkingCell('   ', 'cell-1');
  const c2 = createThinkingCell('', 'cell-2');
  const c3 = createThinkingCell('', 'cell-3');
  const q2 = '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。';
  const q3 = '[2027] 路线图保留多端离线同步接口。';
  const c4 = createThinkingCell(`${q2}\n[0, 1] 状态机只允许从 0 单调递增到 1。\n${q3}`, 'cell-4');

  const prevCells = [c0, c1, c2, c3, c4];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '首屏延迟优化方案选型', parent_id: null, evidence: makeEv(prevBody, emojiLine) },
      { id: 'n2', kind: 'fact', label: '首屏延迟约束', parent_id: 'n1', evidence: makeEv(prevBody, q2) },
      { id: 'n3', kind: 'fact', label: '离线同步接口', parent_id: 'n1', evidence: makeEv(prevBody, q3) },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '' },
    ],
  };

  // A) Backspace 删去末尾 👨‍👩‍👧‍👦 后，纯 Emoji 证据不再受支撑，n1 必须立即被剪除，且格 4 保持 2 卡
  const c0After = createThinkingCell('🚀👨‍💻🛠️✨\n\n🏳️‍🌈👩‍🚀', 'cell-0');
  const nextCells = [c0After, c1, c2, c3, c4];
  const nextBody = serializeCells(nextCells);
  const nextSpans = computeCellSpans(nextCells);
  const pruned = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    changedCellId: 'cell-0',
    action: 'replace',
    cellOwnerMap: new Map(),
  });
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, ['n1']);
  assert.deepEqual(
    new Set(pruned.graph.nodes.map((n) => n.id)),
    new Set(['n2', 'n3']),
  );
  const idxAfterPrune = buildCellNodeIndex(pruned.graph, nextSpans, pruned.nextOwnerMap);
  assert.equal(idxAfterPrune.nodeIdsByCellId.get('cell-0')?.length ?? 0, 0);
  assert.deepEqual(new Set(idxAfterPrune.nodeIdsByCellId.get('cell-4')), new Set(['n2', 'n3']));

  // B) 当普通节点因句中插入丢失 evidence 但仍保留时，shiftGraphEvidenceForCellEdit 须把原归属 cell-0 持久化进 nextOwnerMap，防止飘移到已有 2 卡的 cell-4
  const c0Text = '关于首屏优化需要先确认当前基线指标与渲染管线瓶颈。';
  const c0Inserted = '关于首屏优化需要先额外确认当前基线指标与渲染管线瓶颈。';
  const textPrevCells = [createThinkingCell(c0Text, 'cell-0'), c4];
  const textNextCells = [createThinkingCell(c0Inserted, 'cell-0'), c4];
  const textPrevBody = serializeCells(textPrevCells);
  const textNextBody = serializeCells(textNextCells);
  const textPrevSpans = computeCellSpans(textPrevCells);
  const textNextSpans = computeCellSpans(textNextCells);
  const driftGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '首屏延迟优化方案选型',
        parent_id: null,
        evidence: makeEv(textPrevBody, c0Text.slice(0, -1)),
      },
      { id: 'n2', kind: 'fact', label: '首屏延迟约束', parent_id: 'n1', evidence: makeEv(textPrevBody, q2) },
      { id: 'n3', kind: 'fact', label: '离线同步接口', parent_id: 'n1', evidence: makeEv(textPrevBody, q3) },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '' },
    ],
  };
  const shifted = shiftGraphEvidenceForCellEdit({
    graph: driftGraph,
    prevSpans: textPrevSpans,
    nextSpans: textNextSpans,
    nextBody: textNextBody,
    cellOwnerMap: new Map(),
  });
  assert.equal(shifted.changed, true);
  assert.equal(shifted.graph.nodes.find((n) => n.id === 'n1')?.evidence, undefined);
  assert.equal(shifted.nextOwnerMap?.get('n1'), 'cell-0');
  const idxAfterShift = buildCellNodeIndex(
    shifted.graph,
    textNextSpans,
    shifted.nextOwnerMap ?? new Map(),
  );
  assert.deepEqual(idxAfterShift.nodeIdsByCellId.get('cell-0'), ['n1']);
  assert.deepEqual(new Set(idxAfterShift.nodeIdsByCellId.get('cell-4')), new Set(['n2', 'n3']));
});

test('BUG-299cb0-R4-4: trimming cell 0 emoji and adding newlines keeps untouched cell 3 card n4 with shifted evidence', () => {
  const c0Prev = createThinkingCell('🚀👨‍👩‍👧‍👦🎉\n\n🏳️‍🌈\n🚀👨‍💻🛠️✨👨‍👩‍👧‍👦', 'cell-0');
  const c1 = createThinkingCell('🏳️‍🌈👩‍🚀🧑‍🔬', 'cell-1');
  const c2 = createThinkingCell('   \n\n\n\n   \n\n', 'cell-2');
  const q2 = '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。';
  const q4 = '状态机只允许从 0 单调递增到 1。';
  const q3 = '✨ [2027] 路线图保留多端离线同步接口。';
  const c3 = createThinkingCell(
    `🚀👨‍💻 ${q2}\n👨‍👩‍👧‍👦 [0, 1] ${q4}\n${q3}`,
    'cell-3',
  );
  const prevCells = [c0Prev, c1, c2, c3];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '首屏延迟优化方案选型', parent_id: null, evidence: makeEv(prevBody, '🚀👨‍💻🛠️✨👨‍👩‍👧‍👦') },
      { id: 'n2', kind: 'option', label: '方案 A：直出推理', parent_id: 'n1', evidence: makeEv(prevBody, q2) },
      { id: 'n3', kind: 'option', label: '方案 B：离线同步', parent_id: 'n1', evidence: makeEv(prevBody, q3) },
      { id: 'n4', kind: 'con', label: '实时性牺牲', parent_id: 'n3', evidence: makeEv(prevBody, q4) },
    ],
    edges: [
      { id: 'e12', from: 'n1', to: 'n2', relation: '' },
      { id: 'e13', from: 'n1', to: 'n3', relation: '' },
      { id: 'e34', from: 'n3', to: 'n4', relation: '' },
    ],
  };

  const nextCells = [createThinkingCell('🧑‍🚀\n\n\n\n🚀✨', 'cell-0'), c1, c2, c3];
  const nextBody = serializeCells(nextCells);
  const nextSpans = computeCellSpans(nextCells);
  const pruned = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    changedCellId: 'cell-0',
    action: 'replace',
    cellOwnerMap: new Map(),
  });
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, ['n1']);
  const n4 = pruned.graph.nodes.find((n) => n.id === 'n4');
  assert.ok(n4);
  assert.deepEqual(n4.evidence, makeEv(nextBody, q4));
  assert.ok(verifyCodePointEvidence(nextBody, n4.evidence));
});

test('BUG-299cb0-R4-5: stripping leading emoji prefix in cell 3 reanchors n3.evidence instead of clearing it', () => {
  const c0 = createThinkingCell('🚀👨‍💻🛠️✨👨‍👩‍👧‍👦', 'cell-0');
  const c1 = createThinkingCell('🏳️‍🌈👩‍🚀🧑‍🔬', 'cell-1');
  const c2 = createThinkingCell('   \n\n\n\n   \n\n', 'cell-2');
  const oldQ3 = '✨ [2027] 路线图保留多端离线同步接口。';
  const coreQ3 = '[2027] 路线图保留多端离线同步接口。';
  const c3Prev = createThinkingCell(
    '🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。\n' + oldQ3,
    'cell-3',
  );
  const c3Next = createThinkingCell(
    '[P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n[0, 1] 状态机只允许从 0 单调递增到 1。\n' + coreQ3,
    'cell-3',
  );
  const prevCells = [c0, c1, c2, c3Prev];
  const nextCells = [c0, c1, c2, c3Next];
  const prevBody = serializeCells(prevCells);
  const nextBody = serializeCells(nextCells);
  const prevSpans = computeCellSpans(prevCells);
  const nextSpans = computeCellSpans(nextCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n3', kind: 'option', label: '方案 B：离线同步', parent_id: null, evidence: makeEv(prevBody, oldQ3) },
    ],
    edges: [],
  };

  const pruned = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    changedCellId: 'cell-3',
    action: 'replace',
    cellOwnerMap: new Map(),
  });
  assert.equal(pruned.changed, true);
  assert.deepEqual(pruned.removedNodeIds, []);
  const n3 = pruned.graph.nodes[0];
  assert.ok(n3?.evidence);
  assert.deepEqual(n3.evidence, makeEv(nextBody, coreQ3));
  assert.ok(verifyCodePointEvidence(nextBody, n3.evidence));
});

test('BUG-20a4e0-R1-1: modifying cell 1 keeps untouched cell 2/3 body cards even with stale offsets or removed parent', () => {
  const c1Old = createThinkingCell(
    '我们计划把核心订单服务从单体数据库迁移到多活分布式架构，但目前还没决定具体选型方案（TiDB 还是 CockroachDB）、跨机房延迟预算以及灰度回滚方案。',
    'c1',
  );
  const c2 = createThinkingCell(
    '我打算今年把团队的前端工程全面迁移到微前端架构，但是还没想清楚子应用通信隔离、构建产物共享依赖版本冲突，以及最重要的——怎么证明迁移后研发效率真的提升了？有哪些我忽略的盲点问题？',
    'c2',
  );
  const c3 = createThinkingCell(
    '如何量化评估迁移后的研发效率提升？我的评估方案是追踪构建耗时中位数下降 40%、PR 合并周期从 3 天降至 1 天，以及子应用独立发布频次翻倍。',
    'c3',
  );
  const prevCells = [c1Old, c2, c3];
  const prevBody = serializeCells(prevCells);
  const prevSpans = computeCellSpans(prevCells);
  const makeEv = (text: string, quote: string) => {
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    return { start, end: start + Array.from(quote).length, quote };
  };
  const qMicro = '我打算今年把团队的前端工程全面迁移到微前端架构';
  const qOpt = '但是还没想清楚子应用通信隔离、构建产物共享依赖版本冲突';
  const qPr = 'PR 合并周期从 3 天降至 1 天';

  // 故意让 n1_t1 的 start/end 漂移落入 c1（模拟前序回退/异步偏移未对齐），但 quote 原文仍唯独位于未改动的 c2
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '核心订单服务架构选型', parent_id: null, evidence: makeEv(prevBody, '我们计划把核心订单服务从单体数据库迁移到多活分布式架构') },
      { id: 'n2', kind: 'option', label: 'CockroachDB 分布式数据库', parent_id: 'n1', evidence: makeEv(prevBody, 'TiDB 还是 CockroachDB') },
      { id: 'n4', kind: 'pro', label: '强一致性支持', parent_id: 'n2', evidence: makeEv(prevBody, '跨机房延迟预算以及灰度回滚方案') },
      { id: 'd_1', kind: 'option', label: 'AWS Aurora全局数据库集群', parent_id: 'n1', origin: 'ai_diverged', stage: 'committed' },
      { id: 'd_3', kind: 'option', label: '自建 MySQL 分库分表过渡方案', parent_id: 'n1', origin: 'ai_diverged', stage: 'committed' },
      { id: 'm_1', kind: 'fact', label: '云厂商锁态风险提示', parent_id: 'n1', origin: 'node_input', stage: 'committed' },
      { id: 'n1_t1', kind: 'issue', label: '前端工程微前端架构选型', parent_id: null, evidence: { start: 0, end: 12, quote: qMicro } },
      { id: 'n2_t2', kind: 'option', label: '微前端架构迁移', parent_id: 'n1_t1', evidence: makeEv(prevBody, qOpt) },
      { id: 'n3', kind: 'ghost_question', label: '迁移后效率提升证明', parent_id: 'n2_t2', insert_skeleton: '关于「迁移后效率提升证明」，我的判断是：' },
      { id: 'n6', kind: 'fact', label: '构建耗时中位数下降 40%', parent_id: 'n2_t2' },
      { id: 'n7', kind: 'fact', label: 'PR 合并周期缩短至 1 天', parent_id: 'n2_t2', evidence: makeEv(prevBody, qPr) },
      { id: 'n8', kind: 'fact', label: '子应用独立发布频次翻倍', parent_id: 'n2_t2' },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n2', relation: '' },
      { id: 'e2', from: 'n2', to: 'n4', relation: '' },
      { id: 'e3', from: 'n1', to: 'd_1', relation: '' },
      { id: 'e4', from: 'n1', to: 'd_3', relation: '' },
      { id: 'e5', from: 'n1', to: 'm_1', relation: '' },
      { id: 'e6', from: 'n1_t1', to: 'n2_t2', relation: '' },
      { id: 'e7', from: 'n2_t2', to: 'n3', relation: '' },
      { id: 'e8', from: 'n2_t2', to: 'n6', relation: '' },
      { id: 'e9', from: 'n2_t2', to: 'n7', relation: '' },
      { id: 'e10', from: 'n2_t2', to: 'n8', relation: '' },
    ],
  };

  // buildCellNodeIndex 须通过 quote 内容回校验把漂移的 n1_t1 归回 c2
  const idx = buildCellNodeIndex(graph, prevSpans, new Map());
  assert.equal(idx.cellIdByNodeId.get('n1_t1'), 'c2');

  const nextCells = [{ ...c1Old, text: '今天下午和运维同事喝咖啡聊了聊周末爬山的天气。' }, c2, c3];
  const nextSpans = computeCellSpans(nextCells);
  const nextBody = serializeCells(nextCells);
  const pruned = pruneGraphForCellChange({
    graph,
    prevSpans,
    nextSpans,
    nextBody,
    changedCellId: 'c1',
    action: 'replace',
    cellOwnerMap: new Map(),
  });
  assert.deepEqual(new Set(pruned.removedNodeIds), new Set(['n1', 'n2', 'n4']));
  const keptIds = new Set(pruned.graph.nodes.map((n) => n.id));
  for (const id of ['d_1', 'd_3', 'm_1', 'n1_t1', 'n2_t2', 'n3', 'n6', 'n7', 'n8']) {
    assert.ok(keptIds.has(id), `expected ${id} to survive cell 1 replacement`);
  }
  for (const id of ['d_1', 'd_3', 'm_1']) {
    assert.equal(pruned.graph.nodes.find((n) => n.id === id)?.parent_id, null);
  }
  const n1t1 = pruned.graph.nodes.find((n) => n.id === 'n1_t1');
  assert.ok(verifyCodePointEvidence(nextBody, n1t1?.evidence));
});

