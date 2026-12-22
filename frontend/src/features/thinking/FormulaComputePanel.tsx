import { useEffect, useMemo, useState } from 'react';
import {
  evaluateFormula,
  inspectFormula,
  transformFormula,
  variableToLatex,
  type FormulaAnalysis,
  type FormulaEquivalenceStatus,
  type FormulaEvalResult,
  type FormulaTransformResult,
} from './formulaCompute';
import { FormulaRenderer } from './FormulaRenderer';
import { normalizeLatexInput } from './types';

export interface FormulaComputePanelProps {
  latex: string;
  parentEquivalence?: FormulaEquivalenceStatus;
  parentFormulaLabel?: string;
  onDeriveChildFormula?: (options: {
    label: string;
    latex: string;
    relation: string;
    note?: string;
  }) => Promise<void> | void;
}

/**
 * 选中 formula 卡片时在 NodeFocusBar 中按需展开的计算验算台：
 * - 自由变量实时试算（仅在展开且用户需要时动态加载 @cortex-js/compute-engine）；
 * - 一键化简（simplify）与展开（expand），支持一键派生为下游 formula 子卡；
 * - 展示与父 formula 卡片的代数恒等校验状态。
 */
export function FormulaComputePanel({
  latex,
  parentEquivalence,
  parentFormulaLabel,
  onDeriveChildFormula,
}: FormulaComputePanelProps) {
  const cleanedLatex = useMemo(() => normalizeLatexInput(latex), [latex]);
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [analysis, setAnalysis] = useState<FormulaAnalysis | null>(null);
  const [bindings, setBindings] = useState<Record<string, string>>({});
  const [evalResult, setEvalResult] = useState<FormulaEvalResult | null>(null);
  const [transformResult, setTransformResult] = useState<FormulaTransformResult | null>(null);
  const [transforming, setTransforming] = useState(false);
  const [deriving, setDeriving] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);

  // 公式文本变更时重置变形预览与错误状态，并按需重新解析自由变量
  useEffect(() => {
    setTransformResult(null);
    setEvalResult(null);
    if (!open || !cleanedLatex) {
      if (!cleanedLatex) setAnalysis(null);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setLoadFailed(false);
    inspectFormula(cleanedLatex)
      .then((res) => {
        if (cancelled) return;
        setAnalysis(res);
        setBindings((prev) => {
          const next: Record<string, string> = {};
          for (const v of res.variables) {
            next[v] = prev[v] ?? '';
          }
          return next;
        });
      })
      .catch(() => {
        if (cancelled) return;
        setLoadFailed(true);
        setAnalysis(null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [open, cleanedLatex]);

  // 所有自由变量均有输入（或为无变量常量式）时实时 0ms 计算结果
  useEffect(() => {
    if (!open || !analysis || !analysis.valid) {
      setEvalResult(null);
      return;
    }
    const ready =
      analysis.isConstant ||
      analysis.variables.every((name) => (bindings[name] ?? '').trim().length > 0);
    if (!ready) {
      setEvalResult(null);
      return;
    }
    let cancelled = false;
    evaluateFormula(cleanedLatex, bindings)
      .then((res) => {
        if (!cancelled) setEvalResult(res);
      })
      .catch(() => {
        if (!cancelled) {
          setEvalResult({
            ok: false,
            lhsSymbol: null,
            isEquationCheck: false,
            exactLatex: '',
            numericLatex: '',
            error: '求值失败，请检查输入范围',
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [open, analysis, bindings, cleanedLatex]);

  const handleTransform = async (mode: 'simplify' | 'expand') => {
    if (!cleanedLatex || transforming) return;
    setTransforming(true);
    try {
      const res = await transformFormula(cleanedLatex, mode);
      setTransformResult(res);
    } finally {
      setTransforming(false);
    }
  };

  const handleDerive = async () => {
    if (!transformResult?.ok || !transformResult.changed || !onDeriveChildFormula || deriving) {
      return;
    }
    setDeriving(true);
    try {
      const isSimplify = transformResult.mode === 'simplify';
      await onDeriveChildFormula({
        label: isSimplify ? '化简结果' : '展开结果',
        latex: transformResult.latex,
        relation: isSimplify ? '等价化简' : '展开变形',
        note: `由上层公式一键${isSimplify ? '代数化简' : '展开'}派生（Compute Engine）。`,
      });
      setTransformResult(null);
    } finally {
      setDeriving(false);
    }
  };

  if (!cleanedLatex) return null;

  const equivBadge =
    parentEquivalence === 'equivalent'
      ? { cls: 'is-equiv', text: '≡ 与父公式恒等' }
      : parentEquivalence === 'different'
        ? { cls: 'is-diff', text: '≠ 与父公式不等价' }
        : null;

  return (
    <div className="tg-formula-calc nodrag" aria-label="公式计算与验算">
      <div className="tg-formula-calc-head">
        <button
          type="button"
          className={`tg-formula-calc-toggle${open ? ' is-open' : ''}`}
          aria-expanded={open}
          onClick={() => setOpen((prev) => !prev)}
        >
          <span aria-hidden="true">ƒ(x)</span>
          <span>{open ? '收起验算台' : '试算与代数变形'}</span>
          <span aria-hidden="true">{open ? '▴' : '▾'}</span>
        </button>

        {equivBadge ? (
          <span
            className={`tg-formula-equiv-pill ${equivBadge.cls}`}
            title={
              parentFormulaLabel
                ? `与父公式「${parentFormulaLabel}」的代数比对结果`
                : '与父公式的代数比对结果'
            }
          >
            {equivBadge.text}
          </span>
        ) : null}
      </div>

      {open ? (
        <div className="tg-formula-calc-body">
          {loading ? (
            <p className="tg-formula-calc-hint">正在加载符号计算引擎…</p>
          ) : loadFailed ? (
            <p className="tg-formula-calc-error">计算引擎加载失败，请重试</p>
          ) : analysis && !analysis.valid ? (
            <p className="tg-formula-calc-error">{analysis.error ?? '当前公式暂不支持计算'}</p>
          ) : analysis ? (
            <>
              {analysis.variables.length > 0 ? (
                <div className="tg-formula-vars-grid">
                  {analysis.variables.map((sym) => (
                    <label key={sym} className="tg-formula-var-item">
                      <span className="tg-formula-var-label">
                        <FormulaRenderer latex={variableToLatex(sym)} displayMode={false} compact />
                      </span>
                      <input
                        type="text"
                        inputMode="decimal"
                        className="tg-formula-var-input"
                        placeholder="数值/分数"
                        aria-label={`变量 ${sym} 取值`}
                        value={bindings[sym] ?? ''}
                        onChange={(e) =>
                          setBindings((prev) => ({ ...prev, [sym]: e.target.value }))
                        }
                      />
                    </label>
                  ))}
                </div>
              ) : (
                <p className="tg-formula-calc-hint">无自由变量，已直接计算常数结果</p>
              )}

              {evalResult ? (
                evalResult.ok ? (
                  <div className="tg-formula-eval-result" role="status">
                    {evalResult.isEquationCheck ? (
                      <div className="tg-formula-eval-eq">
                        <span>
                          左 = <FormulaRenderer latex={evalResult.numericLatex} displayMode={false} compact />
                        </span>
                        <span>
                          右 ={' '}
                          <FormulaRenderer
                            latex={evalResult.rhsNumericLatex ?? ''}
                            displayMode={false}
                            compact
                          />
                        </span>
                        {evalResult.equationHolds !== undefined ? (
                          <span
                            className={`tg-formula-eq-verdict ${evalResult.equationHolds ? 'is-true' : 'is-false'}`}
                          >
                            {evalResult.equationHolds ? '✓ 成立' : '✕ 不成立'}
                          </span>
                        ) : null}
                      </div>
                    ) : (
                      <div className="tg-formula-eval-line">
                        {evalResult.lhsSymbol ? (
                          <span className="tg-formula-eval-lhs">
                            <FormulaRenderer
                              latex={`${variableToLatex(evalResult.lhsSymbol)} =`}
                              displayMode={false}
                              compact
                            />
                          </span>
                        ) : (
                          <span className="tg-formula-eval-lhs">=</span>
                        )}
                        <FormulaRenderer latex={evalResult.exactLatex} displayMode={false} compact />
                        {evalResult.numericLatex && evalResult.numericLatex !== evalResult.exactLatex ? (
                          <span className="tg-formula-eval-approx">
                            ≈ <FormulaRenderer latex={evalResult.numericLatex} displayMode={false} compact />
                          </span>
                        ) : null}
                      </div>
                    )}
                  </div>
                ) : (
                  <p className="tg-formula-calc-error">{evalResult.error}</p>
                )
              ) : null}

              <div className="tg-formula-transform-row">
                <button
                  type="button"
                  className="tg-formula-transform-btn"
                  disabled={transforming || !analysis.canTransform}
                  onClick={() => void handleTransform('simplify')}
                >
                  {transforming ? '计算中…' : '⇄ 化简'}
                </button>
                <button
                  type="button"
                  className="tg-formula-transform-btn"
                  disabled={transforming || !analysis.canTransform}
                  onClick={() => void handleTransform('expand')}
                >
                  ⊞ 展开
                </button>
              </div>

              {transformResult ? (
                transformResult.ok ? (
                  transformResult.changed ? (
                    <div className="tg-formula-transform-preview">
                      <div className="tg-formula-transform-math">
                        <FormulaRenderer latex={transformResult.latex} displayMode compact />
                      </div>
                      {onDeriveChildFormula ? (
                        <button
                          type="button"
                          className="tg-formula-derive-btn"
                          disabled={deriving}
                          onClick={() => void handleDerive()}
                        >
                          {deriving ? '派生中…' : '↘ 派生为子卡'}
                        </button>
                      ) : null}
                    </div>
                  ) : (
                    <p className="tg-formula-calc-hint">
                      当前公式已是{transformResult.mode === 'simplify' ? '最简' : '展开'}形式
                    </p>
                  )
                ) : (
                  <p className="tg-formula-calc-error">{transformResult.error}</p>
                )
              ) : null}
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
