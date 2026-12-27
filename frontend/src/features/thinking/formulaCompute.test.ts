import assert from 'node:assert/strict';
import test from 'node:test';
import {
  checkFormulaEquivalence,
  collectFormulaChildPairs,
  evaluateFormula,
  inspectFormula,
  parseBindingInput,
  transformFormula,
} from './formulaCompute.ts';
import type { ThinkingGraphState } from './types.ts';

test('parseBindingInput accepts integers, decimals, scientific notation, and simple fractions', () => {
  assert.deepEqual(parseBindingInput('42'), { valid: true, expr: '42' });
  assert.deepEqual(parseBindingInput(' -3.14 '), { valid: true, expr: '-3.14' });
  assert.deepEqual(parseBindingInput('1e-3'), { valid: true, expr: '1e-3' });
  assert.deepEqual(parseBindingInput('1/3'), { valid: true, expr: '\\frac{1}{3}' });
  assert.equal(parseBindingInput('1/0').valid, false);
  assert.equal(parseBindingInput('abc').valid, false);
  assert.equal(parseBindingInput('').valid, false);
});

test('inspectFormula extracts free variables, handles equations, and excludes constants', async () => {
  const scaled = await inspectFormula(String.raw`\frac{q k}{\sqrt{d_k}}`);
  assert.equal(scaled.valid, true);
  assert.equal(scaled.isEquation, false);
  assert.deepEqual(scaled.variables, ['d_k', 'k', 'q']);

  const circle = await inspectFormula(String.raw`A = \pi r^2`);
  assert.equal(circle.valid, true);
  assert.equal(circle.isEquation, true);
  assert.equal(circle.lhsSymbol, 'A');
  assert.deepEqual(circle.variables, ['r']);

  const euler = await inspectFormula(String.raw`e^{i\pi} + 1`);
  assert.equal(euler.valid, true);
  assert.equal(euler.isConstant, true);
  assert.deepEqual(euler.variables, []);

  const broken = await inspectFormula(String.raw`\frac{`);
  assert.equal(broken.valid, false);
});

test('evaluateFormula returns exact fraction and numeric approximation', async () => {
  const frac = await evaluateFormula(String.raw`x + \frac{1}{6}`, { x: '1/3' });
  assert.equal(frac.ok, true);
  assert.equal(frac.exactLatex, String.raw`\frac{1}{2}`);
  assert.equal(frac.numericLatex, '0.5');

  const scaled = await evaluateFormula(String.raw`s = \frac{q k}{\sqrt{d_k}}`, {
    q: '2',
    k: '8',
    d_k: '4',
  });
  assert.equal(scaled.ok, true);
  assert.equal(scaled.lhsSymbol, 's');
  assert.equal(scaled.numericLatex, '8');

  const eqCheck = await evaluateFormula(String.raw`a^2 + b^2 = c^2`, { a: '3', b: '4', c: '5' });
  assert.equal(eqCheck.ok, true);
  assert.equal(eqCheck.isEquationCheck, true);
  assert.equal(eqCheck.equationHolds, true);
});

test('transformFormula simplifies and expands expressions and equations', async () => {
  const expanded = await transformFormula('(x+1)^2', 'expand');
  assert.equal(expanded.ok, true);
  assert.equal(expanded.changed, true);
  assert.equal(expanded.latex, 'x^2+2x+1');

  const simplified = await transformFormula(String.raw`\frac{x^2-1}{x-1}`, 'simplify');
  assert.equal(simplified.ok, true);
  assert.equal(simplified.changed, true);
  assert.equal(simplified.latex, 'x+1');

  const eqExpanded = await transformFormula('y = (x+1)^2', 'expand');
  assert.equal(eqExpanded.ok, true);
  assert.equal(eqExpanded.changed, true);
  assert.equal(eqExpanded.latex, 'y = x^2+2x+1');
});

test('checkFormulaEquivalence detects algebraic identities, rearranged equations, and avoids false positives', async () => {
  assert.equal(await checkFormulaEquivalence('(x+1)^2', 'x^2 + 2x + 1'), 'equivalent');
  assert.equal(await checkFormulaEquivalence(String.raw`\sin^2(x)+\cos^2(x)`, '1'), 'equivalent');
  assert.equal(await checkFormulaEquivalence('y = 2(x+1)', 'y = 2x + 2'), 'equivalent');
  assert.equal(await checkFormulaEquivalence('a + b = c', 'a = c - b'), 'equivalent');
  assert.equal(await checkFormulaEquivalence('y = (x+1)^2', 'x^2 + 2x + 1'), 'equivalent');
  assert.equal(await checkFormulaEquivalence('2x + 1', '2x + 3'), 'different');
  assert.equal(await checkFormulaEquivalence(String.raw`\frac{`, 'x + 1'), 'unknown');

  const graph: ThinkingGraphState = {
    nodes: [
      { id: 'f1', kind: 'formula', label: '平方展开', parent_id: null, latex: '(x+1)^2' },
      { id: 'f2', kind: 'formula', label: '展开式', parent_id: 'f1', latex: 'x^2+2x+1' },
      { id: 'n1', kind: 'fact', label: '备注', parent_id: 'f1' },
    ],
    edges: [],
  };
  assert.equal(collectFormulaChildPairs(graph).length, 1);
});

test('BUG-299cb0-R3-4: inspectFormula excludes physical units and English connector words from free variables', async () => {
  const legacyN6 = String.raw`L \le \sqrt{2 M_{kv}/(d_h \cdot n_{layers})} , \alpha = 1/\sqrt{d_k} , M_{total} = (2 b s h l)/1024^3 + \sqrt{d_k \cdot \epsilon} \le 48 GB`;
  const analysisN6 = await inspectFormula(legacyN6);
  assert.equal(analysisN6.valid, true);
  assert.equal(analysisN6.variables.includes('G'), false);
  assert.equal(analysisN6.variables.includes('B'), false);

  const restoredN6 = String.raw`L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}} ; \quad \alpha = \frac{1}{\sqrt{d_k}} ; \quad M_{total} = \frac{2 b s h l}{1024^3} + \sqrt{d_k \cdot \epsilon} \le 48\text{ GB}`;
  const analysisRestored = await inspectFormula(restoredN6);
  assert.equal(analysisRestored.valid, true);
  assert.equal(analysisRestored.variables.includes('G'), false);
  assert.equal(analysisRestored.variables.includes('B'), false);

  const latency = await inspectFormula(String.raw`T_{p99} \le 12.5\text{ ms}`);
  assert.equal(latency.valid, true);
  assert.deepEqual(latency.variables, ['T_p99']);

  const legacyN7 = String.raw`L = \lambda W, when \lambda < \mu (1 - \rho_0), W_q = \rho/(\mu - \lambda) + \sqrt{\sigma_s^2/(2n)}`;
  const analysisN7 = await inspectFormula(legacyN7);
  assert.equal(analysisN7.variables.includes('w'), false);
  assert.equal(analysisN7.variables.includes('h'), false);
  assert.equal(analysisN7.variables.includes('e'), false);
});
