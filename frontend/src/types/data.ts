/**
 * schema v2 数据层：旧栈 js/core.js（PensieveData）标注相关子集的 TypeScript 移植。
 * 校验文案与转换规则逐条对齐，保证新旧行为等价；仅服务端校验兜底之外的前置反馈。
 */
import {
  type GoldEntry,
  type LabelRow,
  type Question,
  isObject,
} from './label';

export const WORKFLOW_KEYS = ['morning_plan', 'conflict', 'rest_vs_work'] as const;
export const SOURCE_KEYS = ['real', 'reconstructed', 'synthetic'] as const;
/** 演示数据来源：不计入正式来源，但校验与统计需识别（与旧栈 sources.demo 一致）。 */
export const DEMO_SOURCE = 'demo';

export type SourceKind = (typeof SOURCE_KEYS)[number];

/** 与旧栈 js/core.js 约定一致的业务常量：改动须同步旧栈与展示口径。 */
const TIME_ZONE_SHANGHAI = 'Asia/Shanghai';
const TIME_OFFSET_SHANGHAI = '+08:00';
const UNKNOWN_DELAY_COST = '未知';
const DEFAULT_WORKFLOW = 'morning_plan';
const DEFAULT_SOURCE = 'real';
const DEFAULT_LABEL_VERSION = 'v1';

export type EditorTask = {
  /** 稳定的行标识：React key 与增删定位都用它，不用下标也不用可编辑的 key。 */
  uid: string;
  key: string;
  action: string;
  duration: string;
  deadline: string;
  delay: string;
};

export type EditorDraft = {
  id: string;
  group_id: string;
  datetime: string;
  workflow: string;
  source: string;
  label_version: string;
  available: string;
  energy: string;
  goal: string;
  constraints: string;
  context: string;
  tasks: EditorTask[];
};

export function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function uuid(): string {
  // randomUUID 仅在安全上下文可用；非 HTTPS / 旧运行时退回时间戳+随机数（与旧栈一致）。
  return (
    globalThis.crypto?.randomUUID?.() ||
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
  );
}

/** 校验失败即抛错；用断言签名让调用点获得类型收窄（与 if 条件同一套 CFA）。 */
function assert(ok: boolean, message: string): asserts ok {
  if (!ok) throw new Error(message);
}

/** 上海时区的本地时间（分钟精度），与旧栈 shanghaiTime 一致。 */
export function shanghaiTime(date = new Date()): string {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: TIME_ZONE_SHANGHAI,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date);
  const get = (type: Intl.DateTimeFormatPartTypes): string =>
    parts.find((part) => part.type === type)?.value ?? '';
  return `${get('year')}-${get('month')}-${get('day')}T${get('hour')}:${get('minute')}`;
}

function isValidTime(value: string): boolean {
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!match) return false;
  const day = match[1];
  const hour = match[2] ?? '';
  const minute = match[3] ?? '';
  const second = match[4] ?? '0';
  if (!day) return false;
  return (
    Number(day.slice(0, 4)) > 0 &&
    Number(hour) < 24 &&
    Number(minute) < 60 &&
    Number(second) < 60 &&
    Number.isFinite(Date.parse(value)) &&
    new Date(day).toISOString().slice(0, 10) === day
  );
}

const isText = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0;

/** 问题合法选项键：choice 取 criteria 键，score 取下标，noul 恒为 false/true。 */
export function questionKeys(question: Question): string[] {
  assert(isObject(question) && isText(question.instructions), '问题需要清晰的描述');
  // 与旧栈 keys(q) 对齐：拒绝带未知字段的问题对象。
  assert(
    Object.keys(question).every((k) => ['type', 'instructions', 'criteria'].includes(k)),
    '问题包含当前训练格式不支持的字段',
  );
  if (question.type === 'choice') {
    assert(
      isObject(question.criteria) && Object.keys(question.criteria).length >= 2,
      '选择题至少需要两个行动',
    );
    assert(
      Object.entries(question.criteria).every(([key, value]) => isText(key) && isText(value)),
      '选项名称与描述不能为空',
    );
    return Object.keys(question.criteria);
  }
  if (question.type === 'score') {
    assert(
      Array.isArray(question.criteria) &&
        question.criteria.length >= 2 &&
        question.criteria.every(isText),
      '评分题至少需要两个有描述的档位',
    );
    return question.criteria.map((_, index) => String(index));
  }
  assert(question.type === 'noul', '仅支持 choice、score、noul 三种题型');
  if (question.criteria !== undefined && question.criteria !== null) {
    assert(
      isObject(question.criteria) &&
        Object.keys(question.criteria).sort().join(',') === 'false,true' &&
        Object.values(question.criteria).every(isText),
      '是非题选项必须是 false / true',
    );
  }
  return ['false', 'true'];
}

function questionAnswer(
  question: Question,
  key: string,
  optionKeys: string[],
): string | number | boolean {
  // optionKeys 由调用方传入（questionKeys 已算过），避免逐答案重复校验整题。
  assert(optionKeys.includes(key), '答案不在选项中');
  if (question.type === 'score') return Number(key);
  if (question.type === 'noul') return key === 'true';
  return key;
}

/** 旧栈 D.gold(q, key)：单选概率分布（选中 1，其余 0）。 */
export function buildGold(question: Question, key: string): GoldEntry {
  const optionKeys = questionKeys(question);
  const probabilities: Record<string, number> = {};
  for (const option of optionKeys) {
    probabilities[option] = option === key ? 1 : 0;
  }
  return { answer: questionAnswer(question, key, optionKeys), probabilities };
}

/** 旧栈 D.validate(row, allowUnanswered) 的移植：答题前后的行完整性校验。 */
export function validateRow(row: LabelRow, allowUnanswered = false): LabelRow {
  assert(isObject(row) && row.schema_version === 2, '需要 schema_version 为 2 的场景');
  for (const key of ['id', 'group_id', 'observed_at', 'label_version', 'workflow'] as const) {
    assert(isText(row[key]), `缺少 ${key}`);
  }
  assert(
    (WORKFLOW_KEYS as readonly string[]).includes(row.workflow),
    '场景类型应为下一件事、任务冲突或工作与休息',
  );
  assert(
    [...SOURCE_KEYS, DEMO_SOURCE].includes(row.source),
    '来源必须是 real / reconstructed / synthetic / demo',
  );
  assert(typeof row.reviewed === 'boolean', 'reviewed 必须是布尔值');
  assert(isValidTime(row.observed_at), '原始决策时间需要是有效日期并包含时区');
  assert(isObject(row.state) && Object.keys(row.state).length > 0, '场景信息不能为空');
  assert(isObject(row.questions) && Object.keys(row.questions).length > 0, '至少需要一个问题');
  assert(isObject(row.gold), 'gold 必须是对象；未作答请填写空对象 {}');
  assert(
    Object.keys(row.gold).every((qid) => Object.hasOwn(row.questions, qid)),
    '答案中包含未知的问题',
  );
  for (const [qid, question] of Object.entries(row.questions)) {
    assert(isText(qid), '问题标识不能为空');
    const optionKeys = questionKeys(question);
    if (!Object.hasOwn(row.gold, qid)) {
      assert(allowUnanswered && !row.reviewed, '已确认场景必须回答全部问题');
      continue;
    }
    const gold = row.gold[qid];
    assert(isObject(gold) && isObject(gold.probabilities), `${qid} 的答案格式不正确`);
    assert(
      Object.keys(gold.probabilities).length === optionKeys.length &&
        optionKeys.every((key) => Object.hasOwn(gold.probabilities, key)),
      `${qid} 的概率键不匹配`,
    );
    const probabilities = optionKeys.map((key) => gold.probabilities[key] ?? Number.NaN);
    assert(
      probabilities.every(
        (value) => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1,
      ),
      '概率需要是 0 到 1 的有限数值',
    );
    assert(
      Math.abs(probabilities.reduce((sum: number, value) => sum + value, 0) - 1) <= 1e-6,
      '概率总和必须为 1',
    );
    const best = optionKeys[probabilities.indexOf(Math.max(...probabilities))];
    if (best === undefined) throw new Error('答案与首个最高概率选项不一致');
    assert(gold.answer === questionAnswer(question, best, optionKeys), '答案与首个最高概率选项不一致');
  }
  return row;
}

/** 旧栈 D.newEditor()：新建场景草稿（含uuid 标识、上海时间、两个空候选行动）。 */
export function newEditorDraft(): EditorDraft {
  return {
    id: `case-${uuid()}`,
    group_id: `event-${uuid()}`,
    datetime: shanghaiTime(),
    workflow: DEFAULT_WORKFLOW,
    source: DEFAULT_SOURCE,
    label_version: DEFAULT_LABEL_VERSION,
    available: '',
    energy: '',
    goal: '',
    constraints: '',
    context: '',
    tasks: [
      { uid: 'task-0', key: 'A', action: '', duration: '', deadline: '', delay: '' },
      { uid: 'task-1', key: 'B', action: '', duration: '', deadline: '', delay: '' },
    ],
  };
}

/** 旧栈 D.validateEditor(e, complete)：草稿结构 + 完整性校验。 */
export function validateEditor(draft: EditorDraft, complete = true): EditorDraft {
  assert(isObject(draft), '场景草稿格式无效');
  for (const key of [
    'id', 'group_id', 'datetime', 'workflow', 'source',
    'label_version', 'available', 'energy', 'goal', 'constraints', 'context',
  ] as const) {
    assert(typeof draft[key] === 'string', `场景草稿缺少 ${key}`);
  }
  assert(
    (WORKFLOW_KEYS as readonly string[]).includes(draft.workflow) &&
      (SOURCE_KEYS as readonly string[]).includes(draft.source),
    '草稿类型或来源无效',
  );
  assert(
    Array.isArray(draft.tasks) && draft.tasks.length >= 2 && draft.tasks.length <= 8,
    '需要 2–8 个候选行动',
  );
  // 先确保每个元素都是对象（导入的草稿可能是任意 JSON），再取 task.key。
  assert(draft.tasks.every((task) => isObject(task)), '候选行动字段无效');
  assert(new Set(draft.tasks.map((task) => task.key)).size === draft.tasks.length, '候选行动标识重复');
  for (const task of draft.tasks) {
    assert(
      typeof task.key === 'string' &&
        typeof task.action === 'string' &&
        typeof task.duration === 'string' &&
        typeof task.deadline === 'string' &&
        typeof task.delay === 'string',
      '候选行动字段无效',
    );
    assert(/^[A-H]$/.test(task.key), '行动标识需要是 A–H');
  }
  if (!complete) return draft;
  assert(isText(draft.group_id) && isText(draft.label_version), '事件分组和标注版本不能为空');
  assert(
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(draft.datetime) &&
      isValidTime(`${draft.datetime}:00${TIME_OFFSET_SHANGHAI}`),
    '请填写有效的决策时间',
  );
  assert(
    draft.available !== '' && Number.isInteger(Number(draft.available)) && Number(draft.available) >= 0,
    '请填写有效的可用分钟数',
  );
  assert(isText(draft.energy) && isText(draft.goal), '请填写当时精力和当前目标');
  for (const task of draft.tasks) {
    assert(isText(task.action), '请填写每个候选行动');
    assert(
      task.duration === '' ||
        (Number.isInteger(Number(task.duration)) && Number(task.duration) >= 0),
      '行动耗时应为非负整数或留空',
    );
  }
  return draft;
}

/** 旧栈 D.fromEditor(e, original)：草稿 → schema v2 行（固定上海时区偏移）。
 * 注意与旧栈行为一致：编辑已确认的行会重置为未作答（reviewed=false, gold={}）。 */
export function fromEditor(draft: EditorDraft, original: LabelRow | null): LabelRow {
  validateEditor(draft);
  const stamp = `${draft.datetime}:00${TIME_OFFSET_SHANGHAI}`;
  const row: LabelRow = {
    schema_version: 2,
    id: draft.id,
    group_id: draft.group_id.trim(),
    observed_at: stamp,
    source: draft.source,
    reviewed: false,
    label_version: draft.label_version.trim(),
    workflow: draft.workflow,
    state: {
      datetime: stamp,
      available_minutes: Number(draft.available),
      energy: draft.energy.trim(),
      current_goal: draft.goal.trim(),
      constraints: draft.constraints.split('\n').map((line) => line.trim()).filter(Boolean),
      tasks: draft.tasks.map((task) => ({
        id: task.key,
        action: task.action.trim(),
        duration_minutes: task.duration === '' ? null : Number(task.duration),
        deadline: task.deadline.trim() || null,
        delay_cost: task.delay.trim() || UNKNOWN_DELAY_COST,
      })),
    },
    questions: {
      next_action: {
        type: 'choice',
        instructions: '结合当前目标和约束，选择我认可的下一步行动。',
        criteria: Object.fromEntries(draft.tasks.map((task) => [task.key, task.action.trim()])),
      },
    },
    gold: {},
  };
  if (draft.context.trim()) row.state.context = draft.context.trim();
  if (original?.annotation) row.annotation = clone(original.annotation);
  if (original?.feedback) row.feedback = clone(original.feedback);
  return validateRow(row, true);
}
