import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildCellNodeIndex,
  computeCellSpans,
  createThinkingCell,
  mapGlobalCpSpanToCellUtf16,
  planGhostInsertionInCells,
  pruneGraphForCellChange,
  restoreCellsForBody,
  serializeCells,
  shiftGraphEvidenceForCellEdit,
  splitBodyIntoCells,
} from './thinkingCells.ts';
import type { ThinkingGraphState } from '../thinking/types.ts';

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
