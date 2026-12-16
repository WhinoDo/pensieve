/**
 * 应用层领域类型：FastAPI 响应多为 dict[str, Any]，OpenAPI 里只能得到
 * `{ [key: string]: unknown }`。这里给出旧页真实使用的结构（server/schema.py
 * validate_row 为准），并用窄化函数在边界处校验——避免 any，也避免盲目强转。
 *
 * 一律使用 type alias（而非 interface）：对象字面量类型可赋给
 * Record<string, unknown>，接口不行——API 请求体直传行对象时依赖这一点。
 */

export type Workflow = 'morning_plan' | 'conflict' | 'rest_vs_work';

export const WORKFLOWS: readonly Workflow[] = ['morning_plan', 'conflict', 'rest_vs_work'];

export const WORKFLOW_LABELS: Record<Workflow, string> = {
  morning_plan: '下一件事',
  conflict: '任务冲突',
  rest_vs_work: '工作与休息',
};

/** 题型与旧栈 js/core.js 的 keys()/answer() 对齐：choice / score / noul。 */
export type Question =
  | { type: 'choice'; instructions: string; criteria: Record<string, string> }
  | { type: 'score'; instructions: string; criteria: string[] }
  | { type: 'noul'; instructions: string; criteria?: Record<string, string> };

export type GoldEntry = { answer: string | number | boolean; probabilities: Record<string, number> };

export interface TaskItem {
  id: string;
  action: string;
  duration_minutes: number | null;
  deadline: string | null;
  delay_cost: string | null;
}

export interface RowState {
  datetime: string;
  available_minutes: number;
  energy: string;
  current_goal: string;
  constraints: string[];
  tasks: TaskItem[];
  /** 旧契约允许的可选上下文（旧栈 fromEditor 在非空时写入）。 */
  context?: string;
}

/** 一条标注记录行（schema v2）。annotation / feedback 由旧栈写入，可能存在。 */
export type LabelRow = {
  schema_version: 2;
  id: string;
  group_id: string;
  observed_at: string;
  source: string;
  reviewed: boolean;
  label_version: string;
  workflow: string;
  state: RowState;
  questions: Record<string, Question>;
  gold: Record<string, GoldEntry>;
  annotation?: { reason?: string } & Record<string, unknown>;
  feedback?: Record<string, unknown>;
};

/** /api/records 返回的列表元素：行 + 跳过标记 + CAS 令牌。 */
export type RecordItem = { row: LabelRow; skipped?: boolean; version?: string };

export interface Stats {
  formal: number;
  pending: number;
  skipped: number;
  goal: number;
  by_workflow: Record<string, number>;
}

export interface GenerateResult {
  method: string;
  accepted: number;
  rejected: number;
  rows: LabelRow[];
  prompt_used: boolean;
}

export interface CoverageGap {
  dimension: string;
  value: string;
  count: number;
}

export interface CoverageReport {
  threshold: number;
  dimensions: Record<string, Record<string, number>>;
  gaps: CoverageGap[];
}

/** 出题请求体（与服务端 GenerateBody 对齐；openapi 类型驱动路径，仅校验 body 形状）。 */
export interface GenerateBody {
  count: number;
  method: 'auto' | 'llm' | 'template';
  prompt: string;
  workflows: string[] | null;
  gaps: { dimension: string; value: string }[];
}

// —— 边界窄化：response json 是 unknown，这里做结构性检查 ——

export function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isTaskItem(value: unknown): value is TaskItem {
  if (!isObject(value)) return false;
  return typeof value.id === 'string' && typeof value.action === 'string';
}

/** 题目结构窄化：instructions 必须是文本；type 缺省按旧栈约定视为 noul。 */
export function isQuestion(value: unknown): value is Question {
  if (!isObject(value)) return false;
  if (typeof value.instructions !== 'string') return false;
  if (value.type === 'choice') {
    return isObject(value.criteria) &&
      Object.values(value.criteria).every((item) => typeof item === 'string');
  }
  if (value.type === 'score') {
    return Array.isArray(value.criteria) &&
      value.criteria.every((item) => typeof item === 'string');
  }
  if (value.type !== 'noul' && value.type !== undefined) return false;
  // noul（含缺省题型）：criteria 可省略，出现时必须是字符串键值对（与旧栈 keys 对齐）。
  return value.criteria === undefined || value.criteria === null ||
    (isObject(value.criteria) &&
      Object.values(value.criteria).every((item) => typeof item === 'string'));
}

export function isLabelRow(value: unknown): value is LabelRow {
  if (!isObject(value)) return false;
  const state = value.state;
  if (
    typeof value.id !== 'string' ||
    typeof value.workflow !== 'string' ||
    typeof value.reviewed !== 'boolean' ||
    !isObject(state) ||
    typeof state.datetime !== 'string' ||
    typeof state.current_goal !== 'string' ||
    typeof state.energy !== 'string' ||
    typeof state.available_minutes !== 'number' ||
    !Array.isArray(state.constraints) ||
    !state.constraints.every((item) => typeof item === 'string') ||
    !Array.isArray(state.tasks) ||
    !state.tasks.every(isTaskItem) ||
    !isObject(value.gold)
  ) {
    return false;
  }
  if (!isObject(value.questions) || Object.keys(value.questions).length === 0) return false;
  return Object.values(value.questions).every(isQuestion);
}

export function isRecordItem(value: unknown): value is RecordItem {
  if (!isObject(value)) return false;
  return isLabelRow(value.row) && (value.skipped === undefined || typeof value.skipped === 'boolean')
    && (value.version === undefined || typeof value.version === 'string');
}

export function parseRecordList(payload: unknown): RecordItem[] {
  if (!isObject(payload) || !Array.isArray(payload.records)) {
    throw new Error('记录接口返回结构异常');
  }
  // 不静默丢弃畸形条目：单条结构异常直接报错并带上下标，便于定位。
  return payload.records.map((item, index) => {
    if (!isRecordItem(item)) {
      throw new Error(`记录接口返回结构异常（第 ${index + 1} 条）`);
    }
    return item;
  });
}

/** 每日目标数兜底值：与旧栈展示口径一致。 */
const DEFAULT_GOAL = 30;

export function parseStats(payload: unknown): Stats {
  if (!isObject(payload)) throw new Error('统计接口返回结构异常');
  const byWorkflow: Record<string, number> = {};
  if (isObject(payload.by_workflow)) {
    for (const [key, count] of Object.entries(payload.by_workflow)) {
      if (typeof count === 'number') byWorkflow[key] = count;
    }
  }
  const num = (value: unknown, fallback: number) =>
    typeof value === 'number' ? value : fallback;
  return {
    formal: num(payload.formal, 0),
    pending: num(payload.pending, 0),
    skipped: num(payload.skipped, 0),
    goal: num(payload.goal, DEFAULT_GOAL),
    by_workflow: byWorkflow,
  };
}

export function parseGenerateResult(payload: unknown): GenerateResult {
  if (!isObject(payload) || !Array.isArray(payload.rows)) {
    throw new Error('生成接口返回结构异常');
  }
  const rows = payload.rows.filter(isLabelRow);
  return {
    method: typeof payload.method === 'string' ? payload.method : String(payload.method ?? ''),
    accepted: typeof payload.accepted === 'number' ? payload.accepted : rows.length,
    rejected: typeof payload.rejected === 'number' ? payload.rejected : 0,
    rows,
    prompt_used: payload.prompt_used === true,
  };
}

export function parseCoverage(payload: unknown): CoverageReport {
  if (!isObject(payload) || !isObject(payload.dimensions) || !Array.isArray(payload.gaps)) {
    throw new Error('覆盖接口返回结构异常');
  }
  const dimensions: Record<string, Record<string, number>> = {};
  for (const [dim, counts] of Object.entries(payload.dimensions)) {
    if (!isObject(counts)) continue;
    const typed: Record<string, number> = {};
    for (const [key, count] of Object.entries(counts)) {
      if (typeof count === 'number') typed[key] = count;
    }
    dimensions[dim] = typed;
  }
  const gaps = payload.gaps.filter((gap): gap is CoverageGap => {
    if (!isObject(gap)) return false;
    return (
      typeof gap.dimension === 'string' &&
      typeof gap.value === 'string' &&
      typeof gap.count === 'number'
    );
  });
  const threshold = typeof payload.threshold === 'number' ? payload.threshold : 0;
  return { threshold, dimensions, gaps };
}

/** 答题面板取当前问题：优先 next_action，否则第一个（与旧页一致）。 */
export function currentQuestion(
  row: LabelRow,
): { qid: string; question: Question } | null {
  const entries = Object.entries(row.questions);
  if (entries.length === 0) return null;
  const chosen = entries.find(([qid]) => qid === 'next_action') ?? entries[0];
  if (!chosen) return null;
  const [qid, question] = chosen;
  return { qid, question };
}

/** 选项统一成 [key, 描述]：choice 用 criteria 键值，score 用下标，noul 用 false/true。 */
export function criteriaEntries(question: Question): [string, string][] {
  if (question.type === 'choice') return Object.entries(question.criteria);
  if (question.type === 'score') return question.criteria.map((label, index) => [String(index), label]);
  const criteria = question.criteria ?? {};
  return [
    ['false', criteria['false'] ?? '否'],
    ['true', criteria['true'] ?? '是'],
  ];
}

/** workflow 英文名转中文标签；未知值原样返回（模型输出兜底）。 */
export function workflowLabelOf(name: string): string {
  return (WORKFLOWS as readonly string[]).includes(name)
    ? WORKFLOW_LABELS[name as Workflow]
    : name;
}
