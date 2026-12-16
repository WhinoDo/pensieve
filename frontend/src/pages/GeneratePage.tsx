import { useState } from 'react';
import { Link } from 'react-router-dom';
import { coverage, generate } from '../api/client';
import {
  type CoverageGap,
  type CoverageReport,
  type GenerateBody,
  type GenerateResult,
  type LabelRow,
  WORKFLOWS,
  WORKFLOW_LABELS,
} from '../types/label';
import { useToast } from '../ui/toast';
import { CoveragePanel } from './CoveragePanel';
import { PreviewCard } from './PreviewCard';

type Method = 'auto' | 'llm' | 'template';
type EnergyFilter = '' | 'low' | 'normal' | 'high';
type PressureFilter = '' | 'low' | 'medium' | 'high';
type InfoFilter = '' | 'complete' | 'missing';

/** 「智能出题」新栈试点：表单 + 结果列表 + 覆盖缺口条件面板，用户流与旧页等价。 */
export function GeneratePage() {
  const [prompt, setPrompt] = useState('');
  const [count, setCount] = useState(5);
  const [method, setMethod] = useState<Method>('auto');
  const [workflow, setWorkflow] = useState('');
  const [energy, setEnergy] = useState<EnergyFilter>('');
  const [pressure, setPressure] = useState<PressureFilter>('');
  const [info, setInfo] = useState<InfoFilter>('');
  const [status, setStatus] = useState('');
  const [preview, setPreview] = useState<LabelRow[]>([]);
  const [report, setReport] = useState<CoverageReport | null>(null);
  const [running, setRunning] = useState(false);
  const [loadingCoverage, setLoadingCoverage] = useState(false);
  const toast = useToast();

  function collectGaps(): GenerateBody['gaps'] {
    const gaps: NonNullable<GenerateBody['gaps']> = [];
    if (energy) gaps.push({ dimension: 'energy', value: energy });
    if (pressure) gaps.push({ dimension: 'time_pressure', value: pressure });
    if (info) gaps.push({ dimension: 'info_gap', value: info });
    return gaps;
  }

  async function runGenerate() {
    setStatus('正在出题…');
    setRunning(true);
    try {
      const body: GenerateBody = {
        count,
        method,
        prompt,
        workflows: workflow ? [workflow] : null,
        gaps: collectGaps(),
      };
      const result: GenerateResult = await generate(body);
      const usedPrompt = result.prompt_used ? '，已应用场景提示词' : '';
      setStatus(
        `已生成 ${result.accepted} 题（${result.method}${usedPrompt}），拒绝 ${result.rejected} 条。已写入待答队列。`,
      );
      setPreview(result.rows);
      toast.show(`已加入 ${result.accepted} 道待答题`);
    } catch (cause) {
      // 错误走 toast（与 loadCoverage 同一口径），状态栏只留友好提示。
      // 不透传后端原始 message：后端错误详情可能含内部路径/配置信息。
      setStatus('出题失败，请稍后重试');
      toast.show('出题失败，请稍后重试');
    } finally {
      setRunning(false);
    }
  }

  async function loadCoverage() {
    // 进行中忽略重复点击：避免较慢的旧响应在新响应之后落盘覆盖。
    if (loadingCoverage) return;
    setLoadingCoverage(true);
    try {
      setReport(await coverage());
    } catch (cause) {
      toast.show(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoadingCoverage(false);
    }
  }

  function applyGap(gap: CoverageGap) {
    let applied = false;
    if (gap.dimension === 'energy' && isEnergy(gap.value)) {
      setEnergy(gap.value);
      applied = true;
    }
    if (gap.dimension === 'time_pressure' && isPressure(gap.value)) {
      setPressure(gap.value);
      applied = true;
    }
    if (gap.dimension === 'info_gap' && isInfo(gap.value)) {
      setInfo(gap.value);
      applied = true;
    }
    // 只有确实写入了一个条件才提示，未知维度不弹成功提示。
    if (applied) toast.show('已应用到侧重条件');
  }

  return (
    <div className="generate-page">
      <div className="page-heading">
        <h1>智能出题</h1>
        <p className="muted label">
          用场景提示词描述想要的决策情境，生成合成题并写入待答队列。
        </p>
      </div>

      <div className="generate-layout">
        <section className="panel generate-form">
          <div className="panel-head">
            <h2>场景提示词</h2>
          </div>
          <div className="panel-body stack">
            <label>
              你希望考察什么场景？
              <textarea
                rows={8}
                value={prompt}
                onChange={(event) => setPrompt(event.target.value)}
                placeholder="例如：周末在家，想把厨房彻底收拾一遍，但朋友约下午出门看电影；昨晚没睡好，只想少做决定。请构造 2–3 个候选行动的取舍题，时间压力中等，允许信息不全。"
              />
            </label>
            <p className="small muted">
              提示词会注入 MiMo 出题提示。可写生活阶段、精力状态、常见冲突、想避免的假对立等。留空则按覆盖缺口自动出题。
            </p>
            <div className="form-grid">
              <label>
                生成数量
                <input
                  type="number"
                  min={1}
                  max={30}
                  value={count}
                  onChange={(event) => {
                    // 输入可能为空或非法（Number('') === 0、NaN 都会进请求体），无效值不更新。
                    const parsed = Number(event.target.value);
                    if (event.target.value === '' || !Number.isFinite(parsed)) return;
                    setCount(Math.min(30, Math.max(1, Math.round(parsed))));
                  }}
                />
              </label>
              <label>
                出题方式
                <select
                  value={method}
                  onChange={(event) => setMethod(event.target.value as Method)}
                >
                  <option value="auto">自动（优先 MiMo）</option>
                  <option value="llm">仅 MiMo</option>
                  <option value="template">仅模板</option>
                </select>
              </label>
              <label>
                侧重场景
                <select
                  value={workflow}
                  onChange={(event) => setWorkflow(event.target.value)}
                >
                  <option value="">全部场景</option>
                  {WORKFLOWS.map((name) => (
                    <option key={name} value={name}>{WORKFLOW_LABELS[name]}</option>
                  ))}
                </select>
              </label>
              <label>
                能量档
                <select
                  value={energy}
                  onChange={(event) => setEnergy(event.target.value as EnergyFilter)}
                >
                  <option value="">不限</option>
                  <option value="low">低精力</option>
                  <option value="normal">正常</option>
                  <option value="high">高精力</option>
                </select>
              </label>
              <label>
                时间压力
                <select
                  value={pressure}
                  onChange={(event) => setPressure(event.target.value as PressureFilter)}
                >
                  <option value="">不限</option>
                  <option value="low">宽松</option>
                  <option value="medium">中等</option>
                  <option value="high">紧张</option>
                </select>
              </label>
              <label>
                信息完整度
                <select
                  value={info}
                  onChange={(event) => setInfo(event.target.value as InfoFilter)}
                >
                  <option value="">不限</option>
                  <option value="complete">信息较全</option>
                  <option value="missing">允许信息缺失</option>
                </select>
              </label>
            </div>
            <div className="row between">
              <button
                type="button"
                disabled={loadingCoverage}
                onClick={() => void loadCoverage()}
              >
                查看覆盖缺口
              </button>
              <button
                type="button"
                className="primary"
                disabled={running}
                onClick={() => void runGenerate()}
              >
                生成题目
              </button>
            </div>
            <p className="note-box label" role="status" data-testid="generate-status">
              {status}
            </p>
          </div>
        </section>

        <aside className="panel generate-side">
          <div className="panel-head">
            <h2>结果预览</h2>
          </div>
          <div className="panel-body">
            <p className="small muted">
              生成后会写入待答队列，可切回「标注」继续作答。
            </p>
            <div className="preview-list">
              {preview.map((row) => (
                <PreviewCard key={row.id} row={row} />
              ))}
            </div>
            <div className="row row-actions">
              <Link className="button-link primary" to="/label">
                去答题
              </Link>
            </div>
          </div>
        </aside>
      </div>

      {report ? (
        <CoveragePanel
          report={report}
          onClose={() => setReport(null)}
          onApplyGap={applyGap}
        />
      ) : null}
    </div>
  );
}

function isEnergy(value: string): value is EnergyFilter {
  return value === '' || value === 'low' || value === 'normal' || value === 'high';
}

function isPressure(value: string): value is PressureFilter {
  return (
    value === '' || value === 'low' || value === 'medium' || value === 'high'
  );
}

function isInfo(value: string): value is InfoFilter {
  return value === '' || value === 'complete' || value === 'missing';
}
