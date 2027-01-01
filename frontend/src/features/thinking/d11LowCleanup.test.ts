import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

import { formatCardQuotePreview } from './cardQuotePreview.ts';
import { computeJudgmentBranchProjection } from './graphNavigation.ts';
import type { ThinkingGraphState } from './types.ts';

test('BUG-36f765-R1-6: ThinkingGraphPane hides empty starter CTAs during initial gating/streaming', () => {
  const src = fs.readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  assert.match(
    src,
    /telemetry\.phase\s*!==\s*'gating'\s*&&\s*telemetry\.phase\s*!==\s*'streaming'[\s\S]{0,220}className="tg-empty-actions"/,
    'tg-empty-actions must be hidden while initial gating or streaming is in flight',
  );
});

test('BUG-36f765-R1-7: computeJudgmentBranchProjection tracks concludedIssueIds and ThinkingCardNode distinguishes body conclusion from undecided options', () => {
  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'issue', label: '队列选型', parent_id: null, origin: 'body', stage: 'committed' },
      { id: 'n2', kind: 'option', label: '方案 Kafka', parent_id: 'n1', origin: 'body', stage: 'committed' },
      { id: 'n3', kind: 'option', label: '方案 NATS', parent_id: 'n1', origin: 'body', stage: 'committed' },
      { id: 'n4', kind: 'conclusion', label: '先采用 NATS JetStream', parent_id: 'n1', origin: 'body', stage: 'committed' },
    ],
    edges: [],
  };
  const proj = computeJudgmentBranchProjection(graph, new Set());
  assert.equal(proj.weighableIssueOptionCounts.get('n1'), 2);
  assert.equal(proj.decidedIssueIds.has('n1'), false);
  assert.equal(proj.concludedIssueIds.has('n1'), true);

  const cardSrc = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.match(cardSrc, /hasBodyConclusion/);
  assert.match(cardSrc, /正文已下结论/);
});

test('BUG-36f765-R3-8: formatCardQuotePreview strips raw LaTeX blocks on formula cards and ThinkingCardNode renders shownQuote', () => {
  assert.equal(
    formatCardQuotePreview('$$\\frac{1}{n}\\sum_{i=1}^n x_i$$', { isFormula: true, hasLatex: true }),
    '',
  );
  assert.equal(
    formatCardQuotePreview('推导方差公式：$$\\sigma^2 = \\frac{1}{N}\\sum x_i^2$$，收敛稳定。', {
      isFormula: true,
      hasLatex: true,
    }),
    '推导方差公式：收敛稳定。',
  );
  assert.equal(
    formatCardQuotePreview('普通事实节点保留原始引文。', { isFormula: false, hasLatex: false }),
    '普通事实节点保留原始引文。',
  );

  const cardSrc = fs.readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.match(cardSrc, /formatCardQuotePreview/);
  assert.match(cardSrc, /“\{shownQuote\}”/);
});

test('BUG-36f765-R4-5: .tg-cell-toolbar stays single-row nowrap and .tg-cell-stack reserves bottom padding for scroll hint', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const toolbarMatch = css.match(/\.tg-cell-toolbar\s*\{([^}]*)\}/);
  assert.ok(toolbarMatch?.[1], 'expected .tg-cell-toolbar rule');
  assert.match(toolbarMatch[1], /flex-wrap:\s*nowrap/, '.tg-cell-toolbar should avoid 2-row wrapping');

  const stackMatch = css.match(/^\.tg-cell-stack\s*\{([^}]*)\}/m);
  assert.ok(stackMatch?.[1], 'expected .tg-cell-stack rule');
  assert.match(
    stackMatch[1],
    /padding:\s*10px\s+10px\s+(2[89]|3\d)px/,
    '.tg-cell-stack should reserve >=28px bottom padding to clear ↓ 向下滚动 pill',
  );
});
