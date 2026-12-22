import type { ComputeEngine, Expression } from '@cortex-js/compute-engine';
import { normalizeLatexInput, type ThinkingGraphState } from './types.ts';

type ComputeEngineModule = typeof import('@cortex-js/compute-engine');

export type FormulaTransformMode = 'simplify' | 'expand';
export type FormulaEquivalenceStatus = 'equivalent' | 'different' | 'unknown';

export interface FormulaAnalysis {
  valid: boolean;
  latex: string;
  isEquation: boolean;
  /** 若为 `y = f(x)` 形式（左侧为单符号），记录左侧符号名 */
  lhsSymbol: string | null;
  /** 用于代入求值的自由变量（按字典序去重，最多 8 个） */
  variables: string[];
  /** 是否不含自由变量、可直接求值 */
  isConstant: boolean;
  /** 可用化简/展开的结果预计算提示 */
  canTransform: boolean;
  /** 若当前公式含有不可解析错误，给出简要提示 */
  error?: string;
}

export interface FormulaEvalResult {
  ok: boolean;
  lhsSymbol: string | null;
  /** 等式两侧均为复合表达式时标记为方程核验 */
  isEquationCheck: boolean;
  exactLatex: string;
  numericLatex: string;
  /** 双边方程代入数值后左右是否相等 */
  equationHolds?: boolean;
  rhsExactLatex?: string;
  rhsNumericLatex?: string;
  error?: string;
}

export interface FormulaTransformResult {
  ok: boolean;
  mode: FormulaTransformMode;
  latex: string;
  changed: boolean;
  error?: string;
}

const MAX_DISPLAY_VARIABLES = 8;
const MAX_EQUIV_CACHE_SIZE = 256;
const BUILTIN_CONSTANT_SYMBOLS = new Set([
  'Pi',
  'ExponentialE',
  'ImaginaryUnit',
  'GoldenRatio',
  'EulerGamma',
  'CatalanConstant',
  'Infinity',
  'NaN',
  'True',
  'False',
  'Nothing',
]);
const NUMERIC_INPUT_RE = /^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\s*\/\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)))?\s*$/;

let cachedModulePromise: Promise<ComputeEngineModule> | null = null;
let cachedEngine: ComputeEngine | null = null;
const equivalenceCache = new Map<string, FormulaEquivalenceStatus>();

export async function loadComputeEngineModule(): Promise<ComputeEngineModule> {
  if (!cachedModulePromise) {
    cachedModulePromise = import('@cortex-js/compute-engine').catch((err) => {
      cachedModulePromise = null;
      throw err;
    });
  }
  return cachedModulePromise;
}

async function getEngine(): Promise<{ mod: ComputeEngineModule; ce: ComputeEngine }> {
  const mod = await loadComputeEngineModule();
  if (!cachedEngine) {
    cachedEngine = new mod.ComputeEngine();
  }
  return { mod, ce: cachedEngine };
}

function cacheEquivalence(key: string, status: FormulaEquivalenceStatus): FormulaEquivalenceStatus {
  if (equivalenceCache.size >= MAX_EQUIV_CACHE_SIZE) {
    const oldest = equivalenceCache.keys().next().value;
    if (oldest !== undefined) {
      equivalenceCache.delete(oldest);
    }
  }
  equivalenceCache.set(key, status);
  return status;
}

function getEquationSides(
  mod: ComputeEngineModule,
  expr: Expression,
): [Expression, Expression] | null {
  if (!mod.isFunction(expr, 'Equal') || expr.ops.length !== 2) return null;
  const [lhs, rhs] = expr.ops;
  return lhs && rhs ? [lhs, rhs] : null;
}

function isSimpleSymbolExpr(expr: Expression): boolean {
  return expr.operator === 'Symbol' && expr.isValid && !BUILTIN_CONSTANT_SYMBOLS.has(expr.latex);
}

function hasErrorOrNothing(expr: Expression): boolean {
  if (!expr.isValid) return true;
  const serialized = JSON.stringify(expr.json);
  return (
    serialized.includes('"Error"') ||
    serialized.includes('"Nothing"') ||
    expr.latex.includes('\\text{Error}')
  );
}

function extractVariables(expr: Expression): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const name of expr.unknowns) {
    const trimmed = name.trim();
    if (!trimmed || BUILTIN_CONSTANT_SYMBOLS.has(trimmed) || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
    if (out.length >= MAX_DISPLAY_VARIABLES) break;
  }
  return out;
}

/** 将用户输入的变量值（整数、小数、科学计数法或简单分数 `a/b`）转为安全数值或表达式。 */
export function parseBindingInput(raw: string): { valid: boolean; expr?: string } {
  const cleaned = raw.trim();
  if (!cleaned) return { valid: false };
  const match = NUMERIC_INPUT_RE.exec(cleaned);
  if (!match) return { valid: false };
  const num = Number(match[1]);
  if (!Number.isFinite(num)) return { valid: false };
  if (match[2] !== undefined) {
    const den = Number(match[2]);
    if (!Number.isFinite(den) || den === 0) return { valid: false };
    return { valid: true, expr: `\\frac{${match[1]}}{${match[2]}}` };
  }
  return { valid: true, expr: match[1] };
}

/** 格式化显示变量名（将 `d_k` 转成适合 KaTeX 渲染的 LaTeX 字符串）。 */
export function variableToLatex(symbol: string): string {
  const idx = symbol.indexOf('_');
  if (idx > 0 && idx < symbol.length - 1) {
    const base = symbol.slice(0, idx);
    const sub = symbol.slice(idx + 1).replace(/^{|}$/g, '');
    return `${base}_{${sub}}`;
  }
  return symbol;
}

/** 判断两个表达式是否代数恒等（宁可返回 unknown，绝不误报 equivalent）。 */
function compareExpressions(
  mod: ComputeEngineModule,
  ce: ComputeEngine,
  left: Expression,
  right: Expression,
): FormulaEquivalenceStatus {
  if (hasErrorOrNothing(left) || hasErrorOrNothing(right)) {
    return 'unknown';
  }
  if (left.latex.trim() === right.latex.trim() && left.latex.trim().length > 0) {
    return 'equivalent';
  }
  const directEq = left.isEqual(right);
  if (directEq === true) return 'equivalent';
  if (directEq === false) return 'different';

  try {
    const diff = ce.function('Subtract', [left, right]);
    const simplified = mod.simplify(diff);
    if (simplified.latex.trim() === '0' || simplified.isEqual(0) === true) {
      return 'equivalent';
    }
    const expanded = mod.simplify(mod.expandAll(diff));
    if (expanded.latex.trim() === '0' || expanded.isEqual(0) === true) {
      return 'equivalent';
    }
    if (
      expanded.isNumber === true &&
      !expanded.latex.includes('\\infty') &&
      !expanded.latex.includes('NaN') &&
      expanded.isEqual(0) === false
    ) {
      return 'different';
    }
  } catch {
    return 'unknown';
  }
  return 'unknown';
}

export async function inspectFormula(rawLatex: string): Promise<FormulaAnalysis> {
  const latex = normalizeLatexInput(rawLatex);
  if (!latex) {
    return {
      valid: false,
      latex: '',
      isEquation: false,
      lhsSymbol: null,
      variables: [],
      isConstant: false,
      canTransform: false,
      error: '公式内容为空',
    };
  }
  const { mod, ce } = await getEngine();
  try {
    const parsed = ce.parse(latex);
    if (hasErrorOrNothing(parsed)) {
      return {
        valid: false,
        latex,
        isEquation: false,
        lhsSymbol: null,
        variables: [],
        isConstant: false,
        canTransform: false,
        error: '当前 LaTeX 存在未闭合或无法解析的语法，暂时无法计算',
      };
    }
    const sides = getEquationSides(mod, parsed);
    if (sides) {
      const [lhs, rhs] = sides;
      const lhsIsSymbol = isSimpleSymbolExpr(lhs);
      const variables = lhsIsSymbol ? extractVariables(rhs) : extractVariables(parsed);
      return {
        valid: true,
        latex,
        isEquation: true,
        lhsSymbol: lhsIsSymbol ? lhs.latex : null,
        variables,
        isConstant: variables.length === 0,
        canTransform: true,
      };
    }
    const variables = extractVariables(parsed);
    return {
      valid: true,
      latex,
      isEquation: false,
      lhsSymbol: null,
      variables,
      isConstant: variables.length === 0,
      canTransform: true,
    };
  } catch {
    return {
      valid: false,
      latex,
      isEquation: false,
      lhsSymbol: null,
      variables: [],
      isConstant: false,
      canTransform: false,
      error: '解析公式时出现异常',
    };
  }
}

export async function evaluateFormula(
  rawLatex: string,
  bindings: Readonly<Record<string, string>>,
): Promise<FormulaEvalResult> {
  const latex = normalizeLatexInput(rawLatex);
  if (!latex) {
    return { ok: false, lhsSymbol: null, isEquationCheck: false, exactLatex: '', numericLatex: '', error: '公式为空' };
  }
  const { mod, ce } = await getEngine();
  const parsed = ce.parse(latex);
  if (hasErrorOrNothing(parsed)) {
    return { ok: false, lhsSymbol: null, isEquationCheck: false, exactLatex: '', numericLatex: '', error: '公式语法有误' };
  }

  const subMap: Record<string, Expression> = {};
  for (const [key, rawVal] of Object.entries(bindings)) {
    const parsedVal = parseBindingInput(rawVal);
    if (!parsedVal.valid || !parsedVal.expr) {
      return {
        ok: false,
        lhsSymbol: null,
        isEquationCheck: false,
        exactLatex: '',
        numericLatex: '',
        error: `变量 ${key} 的输入值「${rawVal}」不是有效数字或分数`,
      };
    }
    subMap[key] = ce.parse(parsedVal.expr);
  }

  const hasSubs = Object.keys(subMap).length > 0;
  const applySubs = (target: Expression): Expression => (hasSubs ? target.subs(subMap) : target);

  try {
    const sides = getEquationSides(mod, parsed);
    if (sides) {
      const [lhs, rhs] = sides;
      if (isSimpleSymbolExpr(lhs)) {
        const substituted = applySubs(rhs);
        const exact = substituted.evaluate();
        const numeric = substituted.N();
        return {
          ok: !hasErrorOrNothing(exact),
          lhsSymbol: lhs.latex,
          isEquationCheck: false,
          exactLatex: exact.latex,
          numericLatex: numeric.latex,
        };
      }
      const subL = applySubs(lhs);
      const subR = applySubs(rhs);
      const exactL = subL.evaluate();
      const exactR = subR.evaluate();
      const numL = subL.N();
      const numR = subR.N();
      const eq = exactL.isEqual(exactR);
      return {
        ok: !hasErrorOrNothing(exactL) && !hasErrorOrNothing(exactR),
        lhsSymbol: null,
        isEquationCheck: true,
        exactLatex: exactL.latex,
        numericLatex: numL.latex,
        rhsExactLatex: exactR.latex,
        rhsNumericLatex: numR.latex,
        equationHolds: eq === true ? true : eq === false ? false : undefined,
      };
    }

    const substituted = applySubs(parsed);
    const exact = substituted.evaluate();
    const numeric = substituted.N();
    return {
      ok: !hasErrorOrNothing(exact),
      lhsSymbol: null,
      isEquationCheck: false,
      exactLatex: exact.latex,
      numericLatex: numeric.latex,
    };
  } catch {
    return {
      ok: false,
      lhsSymbol: null,
      isEquationCheck: false,
      exactLatex: '',
      numericLatex: '',
      error: '数值求值失败，请检查定义域（如除零或负数开偶次方）',
    };
  }
}

export async function transformFormula(
  rawLatex: string,
  mode: FormulaTransformMode,
): Promise<FormulaTransformResult> {
  const latex = normalizeLatexInput(rawLatex);
  if (!latex) {
    return { ok: false, mode, latex: '', changed: false, error: '公式为空' };
  }
  const { mod, ce } = await getEngine();
  try {
    const parsed = ce.parse(latex);
    if (hasErrorOrNothing(parsed)) {
      return { ok: false, mode, latex: '', changed: false, error: '当前公式无法解析，请先修正 LaTeX 语法' };
    }
    const run = (expr: Expression): Expression =>
      mode === 'simplify' ? mod.simplify(expr) : mod.expandAll(expr);

    let resultLatex = '';
    const sides = getEquationSides(mod, parsed);
    if (sides) {
      const [lhs, rhs] = sides;
      const nextLhs = isSimpleSymbolExpr(lhs) ? lhs : run(lhs);
      const nextRhs = run(rhs);
      resultLatex = `${nextLhs.latex} = ${nextRhs.latex}`;
    } else {
      resultLatex = run(parsed).latex;
    }

    const cleaned = normalizeLatexInput(resultLatex);
    if (!cleaned) {
      return { ok: false, mode, latex: '', changed: false, error: '未能生成有效变形结果' };
    }
    const compactBefore = latex.replace(/\s+/g, '');
    const compactAfter = cleaned.replace(/\s+/g, '');
    return {
      ok: true,
      mode,
      latex: cleaned,
      changed: compactBefore !== compactAfter,
    };
  } catch {
    return { ok: false, mode, latex: '', changed: false, error: '符号变形过程中出现异常' };
  }
}

export async function checkFormulaEquivalence(
  rawParentLatex: string,
  rawChildLatex: string,
): Promise<FormulaEquivalenceStatus> {
  const parentLatex = normalizeLatexInput(rawParentLatex);
  const childLatex = normalizeLatexInput(rawChildLatex);
  if (!parentLatex || !childLatex) return 'unknown';

  const cacheKey = `${parentLatex}\0${childLatex}`;
  const cached = equivalenceCache.get(cacheKey);
  if (cached !== undefined) return cached;

  const { mod, ce } = await getEngine();
  try {
    const pExpr = ce.parse(parentLatex);
    const cExpr = ce.parse(childLatex);
    if (hasErrorOrNothing(pExpr) || hasErrorOrNothing(cExpr)) {
      return cacheEquivalence(cacheKey, 'unknown');
    }

    const pSides = getEquationSides(mod, pExpr);
    const cSides = getEquationSides(mod, cExpr);

    if (pSides && cSides) {
      const [pL, pR] = pSides;
      const [cL, cR] = cSides;
      const lhsCmp = compareExpressions(mod, ce, pL, cL);
      if (lhsCmp === 'equivalent') {
        return cacheEquivalence(cacheKey, compareExpressions(mod, ce, pR, cR));
      }
      // 支持等式移项（如 a+b=c 与 a=c-b）
      const pDiff = ce.function('Subtract', [pL, pR]);
      const cDiff = ce.function('Subtract', [cL, cR]);
      const directShift = compareExpressions(mod, ce, pDiff, cDiff);
      if (directShift === 'equivalent') {
        return cacheEquivalence(cacheKey, 'equivalent');
      }
      const negShift = compareExpressions(mod, ce, pDiff, ce.function('Negate', [cDiff]));
      if (negShift === 'equivalent') {
        return cacheEquivalence(cacheKey, 'equivalent');
      }
      return cacheEquivalence(cacheKey, 'unknown');
    }

    if (pSides && !cSides) {
      const [pL, pR] = pSides;
      if (isSimpleSymbolExpr(pL)) {
        return cacheEquivalence(cacheKey, compareExpressions(mod, ce, pR, cExpr));
      }
      return cacheEquivalence(cacheKey, 'unknown');
    }

    if (!pSides && cSides) {
      const [cL, cR] = cSides;
      if (isSimpleSymbolExpr(cL)) {
        return cacheEquivalence(cacheKey, compareExpressions(mod, ce, pExpr, cR));
      }
      return cacheEquivalence(cacheKey, 'unknown');
    }

    return cacheEquivalence(cacheKey, compareExpressions(mod, ce, pExpr, cExpr));
  } catch {
    return cacheEquivalence(cacheKey, 'unknown');
  }
}

/**
 * 批量校验图谱中所有「父子均为 formula 且双方 latex 非空」的节点，
 * 返回 nodeId -> equivalenceStatus；无此类节点时不触发引擎加载。
 */
export function collectFormulaChildPairs(
  graph: ThinkingGraphState,
): Array<{ childId: string; parentLatex: string; childLatex: string }> {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  const pairs: Array<{ childId: string; parentLatex: string; childLatex: string }> = [];
  for (const node of graph.nodes) {
    if (node.kind !== 'formula' || !node.parent_id || !node.latex?.trim()) continue;
    const parent = byId.get(node.parent_id);
    if (!parent || parent.kind !== 'formula' || !parent.latex?.trim()) continue;
    pairs.push({
      childId: node.id,
      parentLatex: parent.latex,
      childLatex: node.latex,
    });
  }
  return pairs;
}

export async function evaluateGraphFormulaEquivalences(
  graph: ThinkingGraphState,
): Promise<Record<string, FormulaEquivalenceStatus>> {
  const pairs = collectFormulaChildPairs(graph);
  if (pairs.length === 0) return {};
  const result: Record<string, FormulaEquivalenceStatus> = {};
  for (const pair of pairs) {
    result[pair.childId] = await checkFormulaEquivalence(pair.parentLatex, pair.childLatex);
  }
  return result;
}
