import assert from 'node:assert/strict';
import test from 'node:test';
import katex from 'katex';
import {
  buildCandidateCardFromSearchHit,
  buildExcerptStudyCardFromChunk,
  filterReferenceChunks,
  parsePluginReferenceDetail,
  parseReferenceChunkSegments,
  parseWorkspaceSearchHits,
} from './studyReader.ts';

test('parseWorkspaceSearchHits & buildCandidateCardFromSearchHit preserve dev_status, latex, and candidate isolation fence', () => {
  const hits = parseWorkspaceSearchHits({
    hits: [
      {
        kind: 'card',
        id: 'board-old:n-pitfall-1',
        board_id: 'board-old',
        node_id: 'n-pitfall-1',
        title: 'SQLite NOT EXISTS 在 2000 检查点上退化为二次方扫描',
        snippet: '画板《检索调优》 · server/thinking_graph.py:4518',
        badge: '检索踩坑',
        card_kind: 'con',
        dev_status: 'pitfall',
        latex: 'T(C) = \\mathcal{O}(C \\cdot K)',
        note: 'server/thinking_graph.py:4518',
      },
      {
        kind: 'inbox',
        id: 'doc-radix-01',
        doc_id: 'doc-radix-01',
        title: 'SGLang RadixAttention Paper Notes',
        snippet: 'LRU eviction over immutable prefix blocks...',
        badge: '资料库',
      },
    ],
  });

  assert.equal(hits.length, 2);
  const cardCand = buildCandidateCardFromSearchHit(hits[0]!, new Set(), 'dbg_root');
  assert.equal(cardCand.stage, 'candidate');
  assert.equal(cardCand.kind, 'con');
  assert.equal(cardCand.dev_status, 'pitfall');
  assert.equal(cardCand.icon, undefined);
  assert.equal(cardCand.parent_id, 'dbg_root');
  assert.equal(cardCand.latex, 'T(C) = \\mathcal{O}(C \\cdot K)');

  const docCand = buildCandidateCardFromSearchHit(hits[1]!, new Set([cardCand.id]), null);
  assert.equal(docCand.stage, 'candidate');
  assert.equal(docCand.origin, 'reference');
  assert.equal(docCand.personal_eligible, false);
  assert.deepEqual(docCand.ref_doc_ids, ['doc-radix-01']);
});

test('parsePluginReferenceDetail, filterReferenceChunks, and buildExcerptStudyCardFromChunk verify emoji code-point inbox_doc slices & extract LaTeX', () => {
  const fullContent =
    '# 1. 前缀树机理\n\n🚀 RadixAttention 在多轮树状推理中共享不可变 KV 前缀块。\n\n# 2. 注意力缩放推导\n\n缩放点积注意力公式为 $$\\operatorname{Attention}(Q,K,V)=\\operatorname{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V$$ 防止方差随维度增长导致梯度消失。';
  const cpArray = Array.from(fullContent);
  const c2Text =
    '缩放点积注意力公式为 $$\\operatorname{Attention}(Q,K,V)=\\operatorname{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V$$ 防止方差随维度增长导致梯度消失。';
  const c2Utf16Idx = fullContent.indexOf(c2Text);
  const c2CpStart = Array.from(fullContent.slice(0, c2Utf16Idx)).length;
  const c2CpEnd = c2CpStart + Array.from(c2Text).length;

  const detail = parsePluginReferenceDetail({
    doc_id: 'doc-study-01',
    title: 'RadixAttention & Attention Scaling 精读笔记',
    content: fullContent,
    outline: [
      { level: 1, heading: '1. 前缀树机理', char_start: 0 },
      { level: 1, heading: '2. 注意力缩放推导', char_start: 40 },
    ],
    chunks: [
      {
        chunk_id: 'chk-0',
        chunk_index: 0,
        heading: '1. 前缀树机理',
        char_start: 12,
        char_end: 50,
        chunk_text: '🚀 RadixAttention 在多轮树状推理中共享不可变 KV 前缀块。',
      },
      {
        chunk_id: 'chk-1',
        chunk_index: 1,
        heading: '2. 注意力缩放推导',
        char_start: c2CpStart,
        char_end: c2CpEnd,
        chunk_text: c2Text,
      },
    ],
  });

  assert.ok(detail);
  const filtered = filterReferenceChunks(detail, 'softmax', '2. 注意力缩放推导');
  assert.equal(filtered.length, 1);

  const formulaCard = buildExcerptStudyCardFromChunk({
    detail,
    chunk: filtered[0]!,
    targetKind: 'formula',
    parentNodeId: 'n-study-root',
    existingIds: new Set(),
  });

  assert.equal(formulaCard.kind, 'formula');
  assert.equal(formulaCard.icon, undefined);
  assert.equal(formulaCard.origin, 'reference');
  assert.equal(formulaCard.personal_eligible, false);
  assert.deepEqual(formulaCard.ref_doc_ids, ['doc-study-01']);
  assert.ok(formulaCard.latex?.includes('\\operatorname{Attention}'));
  assert.ok(formulaCard.evidence);
  assert.equal(formulaCard.evidence.source_type, 'inbox_doc');
  assert.equal(
    cpArray.slice(formulaCard.evidence.start, formulaCard.evidence.end).join(''),
    formulaCard.evidence.quote,
  );
});

test('BUG-oop3wb-R2-5: parseReferenceChunkSegments splits block/inline LaTeX for KaTeX while preserving literal text, code spans, and currency', () => {
  const demoChunk =
    '在分支因子为 B、共享前缀长度为 L_p 的树状发散中，注意力预填充计算复杂度降低为 $$C_{\\text{prefill}} = \\mathcal{O}(L_{\\text{total}} - (B - 1)\\cdot L_p)$$ 显著缩短首字延迟（TTFT）。';
  const segs = parseReferenceChunkSegments(demoChunk);
  assert.deepEqual(
    segs.map((s) => s.type),
    ['text', 'math', 'text'],
  );
  assert.equal(segs[1]?.type, 'math');
  assert.equal(segs[1]?.displayMode, true);
  assert.equal(segs[1]?.latex, 'C_{\\text{prefill}} = \\mathcal{O}(L_{\\text{total}} - (B - 1)\\cdot L_p)');
  const renderedBlock = katex.renderToString(segs[1]!.latex, {
    displayMode: true,
    throwOnError: false,
    strict: 'ignore',
    trust: false,
  });
  assert.ok(renderedBlock.includes('katex'));
  assert.equal(renderedBlock.includes('katex-error'), false);

  const mixed =
    '行内 $L_p \\ge 16$ 与 \\(B=4\\) 和块级 \\[H = \\frac{a}{b}\\]，保留 `$x$` 代码、emoji 🚀 与金额 $100 到 $200。';
  const mixedSegs = parseReferenceChunkSegments(mixed);
  const mathSegs = mixedSegs.filter((s) => s.type === 'math');
  assert.deepEqual(
    mathSegs.map((s) => ({ latex: s.latex, displayMode: s.displayMode })),
    [
      { latex: 'L_p \\ge 16', displayMode: false },
      { latex: 'B=4', displayMode: false },
      { latex: 'H = \\frac{a}{b}', displayMode: true },
    ],
  );
  const joinedRaw = mixedSegs.map((s) => (s.type === 'text' ? s.text : '')).join('');
  assert.ok(joinedRaw.includes('`$x$`'));
  assert.ok(joinedRaw.includes('🚀'));
  assert.ok(joinedRaw.includes('$100 到 $200'));
});
