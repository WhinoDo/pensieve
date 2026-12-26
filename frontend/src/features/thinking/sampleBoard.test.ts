import assert from 'node:assert/strict';
import test from 'node:test';
import { evaluateGraphFormulaEquivalences } from './formulaCompute.ts';
import { buildSampleShowcaseBoard } from './sampleBoard.ts';
import type { ThinkingGraphState } from './types.ts';

function assertGraphEvidenceAndTree(body: string, graph: ThinkingGraphState): void {
  const codePoints = Array.from(body);
  const nodeIds = new Set(graph.nodes.map((n) => n.id));
  assert.equal(nodeIds.size, graph.nodes.length, 'node IDs must be unique');

  for (const node of graph.nodes) {
    if (node.parent_id !== null) {
      assert.ok(nodeIds.has(node.parent_id), `missing parent_id ${node.parent_id} for ${node.id}`);
    }
    if (node.kind !== 'ghost_question' && node.origin === 'body') {
      assert.ok(node.evidence, `body node ${node.id} must carry evidence span`);
      const { start, end, quote } = node.evidence;
      assert.ok(start >= 0 && end > start && end <= codePoints.length, `bounds invalid on ${node.id}`);
      assert.equal(
        codePoints.slice(start, end).join(''),
        quote,
        `Unicode code-point slice mismatch on ${node.id}`,
      );
    }
  }

  for (const edge of graph.edges) {
    assert.ok(nodeIds.has(edge.from), `edge ${edge.id} missing source ${edge.from}`);
    assert.ok(nodeIds.has(edge.to), `edge ${edge.id} missing target ${edge.to}`);
  }
}

test('buildSampleShowcaseBoard preserves checkpoint prefix and Unicode code-point evidence slices', () => {
  const sample = buildSampleShowcaseBoard();

  assert.ok(sample.title.includes('示例'));
  assert.ok(sample.stage1Body.length > 40);
  assert.ok(sample.finalBody.length > sample.stage1Body.length);
  assert.equal(
    sample.finalBody.startsWith(sample.stage1Body),
    true,
    'Checkpoint #2 body must preserve Checkpoint #1 prefix byte-for-byte',
  );

  assertGraphEvidenceAndTree(sample.stage1Body, sample.stage1Graph);
  assertGraphEvidenceAndTree(sample.finalBody, sample.finalGraph);

  const kinds = new Set(sample.finalGraph.nodes.map((n) => n.kind));
  for (const required of ['issue', 'option', 'pro', 'con', 'formula', 'conclusion', 'ghost_question'] as const) {
    assert.equal(kinds.has(required), true, `sample board should showcase ${required} card`);
  }
});

test('buildSampleShowcaseBoard formula cards pass symbolic algebraic equivalence', async () => {
  const sample = buildSampleShowcaseBoard();
  const equivalences = await evaluateGraphFormulaEquivalences(sample.finalGraph);
  const formulaChildren = sample.finalGraph.nodes.filter(
    (n) => n.kind === 'formula' && n.parent_id !== null,
  );
  const childOfFormula = formulaChildren.find((child) =>
    sample.finalGraph.nodes.some((p) => p.id === child.parent_id && p.kind === 'formula'),
  );
  assert.ok(childOfFormula, 'must include a parent-child formula derivation pair');
  assert.equal(equivalences[childOfFormula.id], 'equivalent');
});
