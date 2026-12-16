import type { LabelRow } from '../types/label';
import { workflowLabelOf } from '../types/label';

/** 单条生成结果卡片，与旧页 preview-card 等价：目标 / 场景徽标 / 能量与可用时间 / 候选行动列表。 */
export function PreviewCard({ row }: { row: LabelRow }) {
  return (
    <article className="preview-card">
      <div className="row between">
        <strong>{row.state.current_goal || row.id}</strong>
        <span className="badge">{workflowLabelOf(row.workflow)}</span>
      </div>
      <div className="small muted">
        {row.state.energy} · 可用 {row.state.available_minutes} 分
      </div>
      <ul className="compact">
        {row.state.tasks.map((task, index) => (
          <li key={`${task.id}-${index}`}>
            {task.id} · {task.action}
          </li>
        ))}
      </ul>
    </article>
  );
}
