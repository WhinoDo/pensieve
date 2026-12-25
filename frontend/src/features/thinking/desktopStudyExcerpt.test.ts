import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  buildDesktopExcerptPayload,
  extractLatexFromSelection,
  findActiveOutlineHeading,
  resolveExactSelectionCodePointSpan,
  summarizeAssistantAnswerForCandidateCard,
} from './desktopStudyExcerpt.ts';

describe('desktopStudyExcerpt', () => {
  it('anchors duplicate selections to the occurrence closest to DOM Range UTF-16 offset with exact emoji code points', () => {
    const doc =
      '🚀 第一章导论：RadixAttention 树状前缀缓存可以避免重复 Prefill 计算。\n\n' +
      '🧪 第四章实验：在高并发多分支回退下，RadixAttention 树状前缀缓存可以避免重复 Prefill 计算，命中率达 91%。';
    const phrase = 'RadixAttention 树状前缀缓存可以避免重复 Prefill 计算';
    const secondUtf16 = doc.lastIndexOf(phrase);
    assert.ok(secondUtf16 > 40);

    const span = resolveExactSelectionCodePointSpan(doc, `  ${phrase}  `, secondUtf16 - 2);
    assert.ok(span);
    assert.equal(Array.from(doc).slice(span.start, span.end).join(''), phrase);
    // Must point to the 2nd occurrence in Chapter 4, not Chapter 1!
    assert.ok(span.start > 30);
  });

  it('extracts LaTeX formulas and builds structured excerpt card metadata with chapter heading tags', () => {
    const quote = '树状前缀命中率满足 $$H_{\\text{prefix}} = \\frac{|Q \\cap T|}{|Q|}$$ 且无需改写历史字节。';
    assert.equal(
      extractLatexFromSelection(quote),
      'H_{\\text{prefix}} = \\frac{|Q \\cap T|}{|Q|}',
    );

    const heading = findActiveOutlineHeading(
      [
        { level: 1, heading: '1. 背景', char_start: 0 },
        { level: 2, heading: '2. 树状前缀定理', char_start: 40 },
      ],
      65,
    );
    assert.equal(heading, '2. 树状前缀定理');

    const payload = buildDesktopExcerptPayload({
      quote,
      docTitle: 'SGLang 论文精读',
      heading,
      targetKind: 'formula',
    });
    assert.equal(payload.spawnCardKind, 'formula');
    assert.equal(payload.spawnLatex, 'H_{\\text{prefix}} = \\frac{|Q \\cap T|}{|Q|}');
    assert.match(payload.spawnLabel, /树状前缀/);
  });

  it('distills CardQaPanel assistant answers into candidate specs by question/answer semantics', () => {
    const blindspot = summarizeAssistantAnswerForCandidateCard(
      '**核心隐患**：当旁路未确认文献直接拼入系统提示词时，会破坏 KV Cache 根前缀一致性。',
      '它隐含了哪些前提假设或潜在盲区？',
    );
    assert.equal(blindspot.kind, 'con');
    assert.equal(blindspot.tag, '潜在盲区');
    assert.match(blindspot.label, /核心隐患/);
  });
});
