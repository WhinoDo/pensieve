import type { CoverageGap, CoverageReport } from '../types/label';

/** 摘要下方最多展示的缺口条数（与旧页口径一致）。 */
const MAX_VISIBLE_GAPS = 12;

interface CoveragePanelProps {
  report: CoverageReport;
  onClose: () => void;
  onApplyGap: (gap: CoverageGap) => void;
}

/** 摘要按维度拆成多行：HTML 会折叠换行符，join('\n') 的分行需由真实元素承载。 */
function dimensionLines(report: CoverageReport): string[] {
  return Object.entries(report.dimensions).map(([dim, counts]) =>
    `${dim} — ${Object.entries(counts)
      .map(([key, value]) => `${key}:${value}`)
      .join(' · ')}`,
  );
}

/** 覆盖缺口条件面板（对应旧页 Show 挂载）：摘要 + 前 12 条可点击缺口 chip。 */
export function CoveragePanel({ report, onClose, onApplyGap }: CoveragePanelProps) {
  const gaps = report.gaps.slice(0, MAX_VISIBLE_GAPS);
  return (
    <section className="panel" data-testid="coverage-panel">
      <div className="panel-head row between">
        <h2>覆盖缺口</h2>
        <button type="button" onClick={onClose}>收起</button>
      </div>
      <div className="panel-body">
        <div className="small muted dimensions">
          {dimensionLines(report).map((line) => (
            <div key={line}>{line}</div>
          ))}
        </div>
        <div className="chip-row">
          {gaps.map((gap, index) => (
            <button
              type="button"
              key={`${gap.dimension}:${gap.value}:${index}`}
              className="chip chip-action"
              onClick={() => onApplyGap(gap)}
            >
              {gap.dimension}={gap.value}（{gap.count}）
            </button>
          ))}
        </div>
        <p className="small muted apply-hint">点击缺口可填入侧重条件。</p>
      </div>
    </section>
  );
}
