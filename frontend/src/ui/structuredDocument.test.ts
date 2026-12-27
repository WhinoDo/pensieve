import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';
import {
  buildSafeChunkSlice,
  computeInlineHighlightSlices,
  countCodePoints,
  formatPlainExcerptSummary,
  parseInlineTokens,
  parseStructuredDocument,
  resolveChunkAnchors,
  sanitizeLinkHref,
} from './structuredDocument.ts';

function sliceByCp(text: string, start: number, end: number): string {
  return Array.from(text).slice(start, end).join('');
}

describe('structuredDocument parser (BUG-oop3wb-R1-5)', () => {
  it('解析多级标题、多行 $$ 公式与长缩进 python/typescript 围栏代码块并保持精确码点偏移', () => {
    const doc = [
      '# RadixAttention 与前缀缓存命中率白皮书（2026 修订版）',
      '',
      '## 1. 核心架构假设与前缀树不变性',
      '',
      '🚀 在大规模多轮推演场景中，历史 Checkpoint 保持 `append-only`，满足 $P_i \\subset \\mathcal{T}_{i-1}$。',
      '',
      '$$H_{\\text{hit}} = \\frac{\\sum_{i=1}^{N} \\text{LCP}(P_i, \\mathcal{T}_{i-1})}',
      '{\\sum_{i=1}^{N} |P_i|} \\ge 0.82$$',
      '',
      '### 1.1 驱逐策略与热节点权重',
      '',
      '```python',
      'def select_eviction_victim(radix_root, watermark_bytes: int, min_pinned_depth: int = 2) -> list[str]:',
      '    if node.ref_count == 0 and depth >= min_pinned_depth and not node.children:',
      '        effective_score = node.last_access_ts - 0.35 * node.recompute_cost_ms + 12.0 * node.prefix_hit_ratio_ema',
      '    return []',
      '```',
      '',
      '```typescript',
      'export function resolvePrefixKey(tokens: readonly number[], namespacePrefix: string): string {',
      '  return `${namespacePrefix}:${tokens.join(",")}`;',
      '}',
      '```',
    ].join('\n');

    const blocks = parseStructuredDocument(doc);
    assert.deepEqual(
      blocks.map((b) => b.type),
      ['heading', 'heading', 'paragraph', 'math', 'heading', 'code', 'code'],
    );

    const h1 = blocks[0]!;
    assert.equal(h1.type, 'heading');
    assert.equal(h1.level, 1);
    assert.equal(h1.text, 'RadixAttention 与前缀缓存命中率白皮书（2026 修订版）');
    assert.equal(sliceByCp(doc, h1.cpStart, h1.cpEnd), '# RadixAttention 与前缀缓存命中率白皮书（2026 修订版）');

    const h2 = blocks[1]!;
    assert.equal(h2.type, 'heading');
    assert.equal(h2.level, 2);

    const para = blocks[2]!;
    assert.equal(para.type, 'paragraph');
    assert.ok(para.inlines.some((t) => t.type === 'code' && t.text === 'append-only'));
    assert.ok(para.inlines.some((t) => t.type === 'math' && t.latex.includes('\\mathcal{T}_{i-1}')));
    assert.equal(sliceByCp(doc, para.cpStart, para.cpEnd).startsWith('🚀'), true);

    const math = blocks[3]!;
    assert.equal(math.type, 'math');
    assert.ok(math.latex.includes('H_{\\text{hit}}'));
    assert.ok(math.latex.includes('\\ge 0.82'));
    assert.equal(
      sliceByCp(doc, math.cpStart, math.cpEnd),
      '$$H_{\\text{hit}} = \\frac{\\sum_{i=1}^{N} \\text{LCP}(P_i, \\mathcal{T}_{i-1})}\n{\\sum_{i=1}^{N} |P_i|} \\ge 0.82$$',
    );

    const h3 = blocks[4]!;
    assert.equal(h3.type, 'heading');
    assert.equal(h3.level, 3);

    const py = blocks[5]!;
    assert.equal(py.type, 'code');
    assert.equal(py.language, 'python');
    assert.ok(py.code.includes('    if node.ref_count == 0'));
    assert.ok(py.code.includes('        effective_score = node.last_access_ts'));
    assert.equal(sliceByCp(doc, py.codeCpStart, py.codeCpEnd), py.code);

    const ts = blocks[6]!;
    assert.equal(ts.type, 'code');
    assert.equal(ts.language, 'typescript');
    assert.ok(ts.code.includes('  return `${namespacePrefix}:${tokens.join(",")}`;'));
    assert.equal(sliceByCp(doc, ts.codeCpStart, ts.codeCpEnd), ts.code);
  });

  it('正确解析单行 $$...$$、独立围栏 $$ 与 \\[...\\]，并支持引用块、列表、表格与安全链接', () => {
    const doc = [
      '$$E = mc^2$$',
      '',
      '$$',
      'a^2 + b^2 = c^2',
      '$$',
      '',
      '> 第一行引用 **重点**',
      '> 第二行引用 *斜体*',
      '',
      '- 项目一 [官网](https://example.com)',
      '- 项目二 [危险](javascript:alert(1))',
      '',
      '| 指标 | 阈值 |',
      '| :--- | ---: |',
      '| 命中率 | 82% |',
    ].join('\n');

    const blocks = parseStructuredDocument(doc);
    assert.deepEqual(
      blocks.map((b) => b.type),
      ['math', 'math', 'blockquote', 'list', 'table'],
    );
    assert.equal(blocks[0]!.type === 'math' && blocks[0]!.latex, 'E = mc^2');
    assert.equal(blocks[1]!.type === 'math' && blocks[1]!.latex, 'a^2 + b^2 = c^2');
    assert.equal(blocks[3]!.type === 'list' && blocks[3]!.items.length, 2);
    assert.equal(blocks[4]!.type === 'table' && blocks[4]!.rows.length, 1);

    assert.equal(sanitizeLinkHref('https://example.com/a'), 'https://example.com/a');
    assert.equal(sanitizeLinkHref('mailto:dev@example.com'), 'mailto:dev@example.com');
    assert.equal(sanitizeLinkHref('#section-1'), '#section-1');
    assert.equal(sanitizeLinkHref('javascript:alert(1)'), null);
    assert.equal(sanitizeLinkHref('data:text/html,<script>'), null);
  });

  it('避免将普通货币价格 $100 与 $200 误判为行内公式，但保留真实行内公式与未闭合代码块兜底', () => {
    const priceTokens = parseInlineTokens('预算从 $100 提到 $200，且阈值 $x = 0.90$。', 0);
    const mathTokens = priceTokens.filter((t) => t.type === 'math');
    assert.equal(mathTokens.length, 1);
    assert.equal(mathTokens[0]!.type === 'math' && mathTokens[0]!.latex, 'x = 0.90');

    const summary = formatPlainExcerptSummary('预算从 $100 提到 $200，且阈值 $x = 0.90$。');
    assert.match(summary, /\$100/);
    assert.match(summary, /\$200/);
    assert.match(summary, /x = 0\.90/);
    assert.doesNotMatch(summary, /\$x/);

    const unclosed = '```python\ndef f():\n    return 1';
    const blocks = parseStructuredDocument(unclosed);
    assert.equal(blocks.length, 1);
    assert.equal(blocks[0]!.type, 'code');
    assert.equal(blocks[0]!.type === 'code' && blocks[0]!.code, 'def f():\n    return 1');
  });

  it('在包含 emoji 代理对与 CRLF 换行时保持高亮切片与原文码点完全一致', () => {
    const doc = '🎯 标题\r\n\r\n正文包含目标关键词 radix_hit 和结尾。';
    const target = '目标关键词 radix_hit';
    const cpStart = Array.from(doc.slice(0, doc.indexOf(target))).length;
    const cpEnd = cpStart + countCodePoints(target);
    const blocks = parseStructuredDocument(doc);
    const para = blocks.find((b) => b.type === 'paragraph' && b.text.includes('radix_hit'));
    assert.ok(para);
    assert.equal(sliceByCp(doc, para.cpStart, para.cpEnd), '正文包含目标关键词 radix_hit 和结尾。');

    const slices = computeInlineHighlightSlices(
      '正文包含目标关键词 radix_hit 和结尾。',
      para.cpStart,
      { start: cpStart, end: cpEnd },
    );
    assert.equal(slices.length, 3);
    assert.equal(slices[1]!.highlighted, true);
    assert.equal(slices[1]!.text, target);
  });
});

describe('formatPlainExcerptSummary (BUG-oop3wb-R1-5)', () => {
  it('清理列表摘要中的 Markdown 标题符号、反引号、围栏与原始/截断 $$ LaTeX，同时保留下划线检索标识', () => {
    const preview =
      '# 信息熵下界与多源证据切片 Unicode 区间校验规范 ## 1. 半开区间不变量 每条原文证据切片必须严格满足 Python/JS 码点一致的半开区间 `raw.slice(start, end) === quote`，且禁止跨文档拼接偏移量。$$H(X)...';
    const cleaned = formatPlainExcerptSummary(preview);
    assert.doesNotMatch(cleaned, /(^|\s)#{1,6}(\s|$)/);
    assert.doesNotMatch(cleaned, /`/);
    assert.doesNotMatch(cleaned, /\$\$/);
    assert.match(cleaned, /raw\.slice\(start, end\) === quote/);
    assert.match(cleaned, /H\(X\)/);

    const searchHit =
      '深水区关键标记：```python\nradix_deep_hit_token_77\n``` 命中 $$H_{\\text{hit}} = \\frac{a}{b} \\ge 0.82$$';
    const cleanedHit = formatPlainExcerptSummary(searchHit);
    assert.match(cleanedHit, /radix_deep_hit_token_77/);
    assert.doesNotMatch(cleanedHit, /```/);
    assert.doesNotMatch(cleanedHit, /\$\$/);
    assert.doesNotMatch(cleanedHit, /\\text\{/);
    assert.match(cleanedHit, /≥\s*0\.82/);
  });
});

describe('resolveChunkAnchors & buildSafeChunkSlice (BUG-oop3wb-R1-5)', () => {
  it('按文档块顺序将 retrieval chunks 映射到首个重叠块，且切片严格满足码点半开区间', () => {
    const doc = [
      '# 第一章',
      '',
      '🚀 前缀命中率公式 $$H_{\\text{hit}} = \\frac{a}{b}$$',
      '',
      '## 第二章',
      '',
      '第二章正文说明。',
    ].join('\n');
    const blocks = parseStructuredDocument(doc);
    const ch1Start = 0;
    const ch2Idx = doc.indexOf('## 第二章');
    const ch2Start = countCodePoints(doc.slice(0, ch2Idx));
    const totalCp = countCodePoints(doc);

    const anchored = resolveChunkAnchors(blocks, [
      { chunk_id: 'c0', chunk_index: 0, heading: '第一章', char_start: ch1Start, char_end: ch2Start, chunk_text: sliceByCp(doc, ch1Start, ch2Start) },
      { chunk_id: 'c1', chunk_index: 1, heading: '第二章', char_start: ch2Start, char_end: totalCp, chunk_text: sliceByCp(doc, ch2Start, totalCp) },
    ]);

    assert.equal(anchored.byBlockIndex.get(0)?.[0]?.chunkId, 'c0');
    assert.equal(anchored.byBlockIndex.get(0)?.[0]?.hasLatex, true);
    assert.equal(anchored.byBlockIndex.get(2)?.[0]?.chunkId, 'c1');

    const safe = buildSafeChunkSlice(doc, ch1Start, ch2Start, 400);
    assert.ok(safe);
    assert.equal(sliceByCp(doc, safe.start, safe.end), safe.quote);
  });
});

describe('/inbox 与 ReferenceReaderDrawer 集成契约 (BUG-oop3wb-R1-5)', () => {
  it('InboxPage 详情抽屉与列表摘要接入 StructuredDocumentView、formatPlainExcerptSummary 与渲染/原文切换', () => {
    const inbox = fs.readFileSync(new URL('../features/imports/InboxPage.tsx', import.meta.url), 'utf8');
    assert.match(inbox, /StructuredDocumentView/);
    assert.match(inbox, /formatPlainExcerptSummary/);
    assert.match(inbox, /渲染阅读/);
    assert.match(inbox, /原文/);
    assert.match(inbox, /inbox-original-view-mode/);
  });

  it('ReferenceReaderDrawer 接入 StructuredDocumentView、渲染/原文划选切换与块级提炼入口', () => {
    const reader = fs.readFileSync(
      new URL('../features/thinking/ReferenceReaderDrawer.tsx', import.meta.url),
      'utf8',
    );
    assert.match(reader, /StructuredDocumentView/);
    assert.match(reader, /渲染阅读/);
    assert.match(reader, /原文划选/);
    assert.match(reader, /onSelectBlockForDistill/);
    assert.match(reader, /markRef/);
  });
});
