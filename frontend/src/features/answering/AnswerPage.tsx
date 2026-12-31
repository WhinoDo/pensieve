import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { Link } from 'react-router-dom';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { apiURL } from '../../api/base';
import { extractApiErrorDetail } from '../../api/client';
import { errorMessage } from '../../ui/errors';
import { ConfirmDialog, EASE_OUT_EXPO, SegmentedPill, type SegmentedOption } from '../../ui/motion';
import { PayloadEditor } from '../data/PayloadEditor';
import { JudgmentReview } from '../dataset/JudgmentReview';
import {
  JUDGMENT_PAGE_SIZE,
  listJudgments,
  type Judgment,
  type JudgmentStatusCounts,
} from '../writing/api';

type Candidate = {
  id: string;
  kind: string;
  display_text: string | null;
  statement_type: string;
  status: string;
  diary_date: string | null;
  payload: Record<string, unknown>;
  evidence: Array<{ block: string | null; quote: string | null }>;
  /** 服务端同步版本：审核/批量审核必须回传，过期即 409（T13 版本围栏）。 */
  entity_version: number;
  /** 与已沉淀 approved 条目内容相同时的提示计数（跨日防重提醒）。 */
  similar_settled_count?: number;
  similar_settled_text?: string | null;
};

type Question = {
  id: string;
  type: string;
  prompt: string;
  candidate_refs: string[];
  options: string[] | null;
  metadata?: Record<string, unknown>;
  status: string;
  /** 服务端同步版本：作答必须回传，过期即 409（T13 版本围栏）。 */
  entity_version: number;
};

type SettledItem = {
  id: string;
  kind?: string;
  display_text: string;
  payload: Record<string, unknown>;
  status: string;
  item_version: number;
  source: { diary_date?: string };
  evidence?: Array<{ quote: string }>;
};

type JudgmentRow = { case: Judgment; source_state: string };

type ReviewTab = 'pending' | 'judgments' | 'settled';
type JudgmentFilter = 'all' | 'todo' | 'approved';
type SettledFilter = 'all' | 'approved' | 'stale' | 'closed';
type LoadState = 'loading' | 'ready' | 'error';
type ExitDirection = 'confirm' | 'skip';

const KIND_LABELS: Record<string, string> = {
  fact: '事实',
  preference: '偏好',
  event: '事件',
  state: '状态',
  decision: '决策',
};

const KIND_TONES: Record<string, { badge: string; rail: string }> = {
  fact: { badge: 'ps-badge--fact', rail: 'var(--ps-fact)' },
  preference: { badge: 'ps-badge--issue', rail: 'var(--ps-issue)' },
  event: { badge: 'ps-badge--action', rail: 'var(--ps-action)' },
  state: { badge: 'ps-badge--option', rail: 'var(--ps-option)' },
  decision: { badge: 'ps-badge--con', rail: 'var(--ps-con)' },
};

const STATEMENT_LABELS: Record<string, string> = {
  explicit_statement: '明确自述',
  observed_action: '实际行为',
  endorsed_preference: '认可偏好',
  reported_reason: '自述原因',
  inferred_reason: '模型推测',
  outcome: '事后结果',
};

const QUESTION_TYPE_LABELS: Record<string, string> = {
  extraction_verify: '提取核对',
  missing_info: '补充信息',
  preference_confirm: '偏好确认',
  conflict_clarify: '冲突澄清',
  decision_review: '决策回顾',
};

const SETTLED_STATUS_LABELS: Record<string, { label: string; tone: string; rail: string }> = {
  approved: { label: '已确认', tone: 'ps-badge--pro', rail: 'var(--ps-pro)' },
  rejected: { label: '已拒绝', tone: 'ps-badge--danger', rail: 'var(--ps-danger)' },
  superseded: { label: '已更正', tone: 'ps-badge--option', rail: 'var(--ps-option)' },
  revoked: { label: '已撤回', tone: 'ps-badge--danger', rail: 'var(--ps-danger)' },
  source_stale: { label: '来源已变化', tone: 'ps-badge--con', rail: 'var(--ps-con)' },
};

const ENDPOINTS = {
  generate: '/api/questions/generate',
  nextQuestion: '/api/questions/next',
  pendingCandidates: '/api/candidates/pending',
  batchReview: '/api/candidates/batch-review',
  questionAnswers: (id: string) => `/api/questions/${encodeURIComponent(id)}/answers`,
  candidateReview: (id: string) => `/api/candidates/${encodeURIComponent(id)}/review`,
  settledItems: '/api/items?status=',
  supersedeItem: (id: string) => `/api/items/${encodeURIComponent(id)}/supersede`,
  revokeItem: (id: string) => `/api/items/${encodeURIComponent(id)}/revoke`,
} as const;

async function fetchJSON<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(apiURL(url), {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
  if (!res.ok) {
    const data: unknown = await res.json().catch(() => null);
    const detail = extractApiErrorDetail(data) ?? `请求失败（${res.status}）`;
    throw new Error(detail);
  }
  if (res.status === 204) return { ok: true } as T;
  return (await res.json()) as T;
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

/** 焦点停在可交互控件上时，Enter / 空格应触发该控件本身，不能被全局快捷键抢走。 */
function isInteractiveElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(
    target.closest(
      'button, a[href], summary, label, [role="button"], [role="tab"], [role="link"], [role="radio"], [role="checkbox"], [role="menuitem"], [role="option"]',
    ),
  );
}

export function AnswerPage() {
  const reduced = useReducedMotion();
  const [activeTab, setActiveTab] = useState<ReviewTab>('pending');

  // 待确认队列（追问 + 提取候选）
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [activeCandidateId, setActiveCandidateId] = useState<string | null>(null);
  const [question, setQuestion] = useState<Question | null>(null);
  const [remainingQuestions, setRemainingQuestions] = useState(0);
  const [state, setState] = useState<LoadState>('loading');
  const [editingCandidateId, setEditingCandidateId] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{ text: string; tone: 'info' | 'success' | 'error' } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [sessionDone, setSessionDone] = useState(0);
  const [queueOpen, setQueueOpen] = useState(false);
  const [selectedCandidateIds, setSelectedCandidateIds] = useState<Set<string>>(() => new Set());
  const [lastApprovedUndo, setLastApprovedUndo] = useState<{ itemId: string; text: string } | null>(null);
  const [exitDir, setExitDir] = useState<ExitDirection>('confirm');
  const [batchConfirmOpen, setBatchConfirmOpen] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<SettledItem | null>(null);

  // 判断选择（由服务端单次只读快照窗口函数直接下发全量状态计数与筛选分页，零并发请求瀑布）
  const [judgmentRows, setJudgmentRows] = useState<JudgmentRow[]>([]);
  const [judgmentTotal, setJudgmentTotal] = useState(0);
  const [judgmentFilteredTotal, setJudgmentFilteredTotal] = useState(0);
  const [judgmentCounts, setJudgmentCounts] = useState<JudgmentStatusCounts | null>(null);
  const [judgmentOffset, setJudgmentOffset] = useState(0);
  const [judgmentFilter, setJudgmentFilter] = useState<JudgmentFilter>('all');
  const [judgmentLoading, setJudgmentLoading] = useState(false);
  const [judgmentError, setJudgmentError] = useState('');
  const latestJudgmentSeq = useRef(0);

  // 已沉淀条目（原藏于更多页）
  const [settledItems, setSettledItems] = useState<SettledItem[]>([]);
  const [settledLoading, setSettledLoading] = useState(false);
  const [settledError, setSettledError] = useState('');
  const [settledQuery, setSettledQuery] = useState('');
  const [settledFilter, setSettledFilter] = useState<SettledFilter>('all');
  const [editingSettledId, setEditingSettledId] = useState<string | null>(null);
  const [expandedSettledId, setExpandedSettledId] = useState<string | null>(null);

  /**
   * 读取待确认队列。
   * - 默认（首次进入 / 手动刷新）：显示加载态，并先触发一次出题。
   * - silent（答题或批量处理后）：保留当前卡片与退场动画，不重复出题，避免每答一题整页闪烁。
   */
  const loadPending = useCallback(async (options?: { silent?: boolean }) => {
    const silent = Boolean(options?.silent);
    if (!silent) setState('loading');
    try {
      if (!silent) {
        try {
          await fetchJSON(ENDPOINTS.generate, { method: 'POST' });
        } catch (cause) {
          console.warn('题目生成失败（不阻塞加载）', cause);
        }
      }
      const [qData, cData] = await Promise.all([
        fetchJSON<{ question: Question | null; remaining: number }>(ENDPOINTS.nextQuestion),
        fetchJSON<{ candidates: Candidate[] }>(ENDPOINTS.pendingCandidates),
      ]);
      setQuestion(qData.question);
      setRemainingQuestions(qData.remaining);
      setCandidates(cData.candidates);
      setSelectedCandidateIds((prev) => {
        if (prev.size === 0) return prev;
        const validIds = new Set(cData.candidates.map((c) => c.id));
        const next = new Set<string>();
        for (const id of prev) {
          if (validIds.has(id)) next.add(id);
        }
        return next;
      });
      setActiveCandidateId((prev) =>
        prev && cData.candidates.some((c) => c.id === prev) ? prev : (cData.candidates[0]?.id ?? null),
      );
      setState('ready');
    } catch (cause) {
      console.error('加载核对数据失败', cause);
      setLoadError(cause instanceof Error && cause.message ? cause.message : '加载失败，请重试。');
      setState('error');
    }
  }, []);

  const loadJudgments = useCallback(async (nextOffset: number, filter: JudgmentFilter) => {
    const seq = ++latestJudgmentSeq.current;
    setJudgmentLoading(true);
    setJudgmentError('');
    try {
      const data = await listJudgments(nextOffset, filter);
      if (seq !== latestJudgmentSeq.current) return;
      setJudgmentRows(data.cases);
      setJudgmentTotal(data.total);
      setJudgmentFilteredTotal(data.filtered_total ?? data.total);
      if (data.status_counts) {
        setJudgmentCounts(data.status_counts);
      }
    } catch (cause) {
      if (seq === latestJudgmentSeq.current) setJudgmentError(errorMessage(cause));
    } finally {
      if (seq === latestJudgmentSeq.current) setJudgmentLoading(false);
    }
  }, []);

  const loadSettled = useCallback(async () => {
    setSettledLoading(true);
    setSettledError('');
    try {
      const data = await fetchJSON<{ items: SettledItem[] }>(ENDPOINTS.settledItems);
      setSettledItems(data.items);
    } catch (cause) {
      setSettledError(errorMessage(cause));
    } finally {
      setSettledLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadPending();
    void loadSettled();
  }, [loadPending, loadSettled]);

  useEffect(() => {
    void loadJudgments(judgmentOffset, judgmentFilter);
  }, [loadJudgments, judgmentOffset, judgmentFilter]);

  const activeCandidate = useMemo(() => {
    if (!candidates.length) return null;
    return candidates.find((c) => c.id === activeCandidateId) ?? candidates[0];
  }, [candidates, activeCandidateId]);

  const activeCandidateIndex = useMemo(() => {
    if (!activeCandidate) return 0;
    const idx = candidates.findIndex((c) => c.id === activeCandidate.id);
    return idx >= 0 ? idx : 0;
  }, [candidates, activeCandidate]);

  const answerQuestion = useCallback(
    async (action: 'answer' | 'skip' | 'dismiss', response?: string) => {
      if (!question || busy !== null) return;
      setExitDir(action === 'answer' ? 'confirm' : 'skip');
      setBusy(question.id);
      setFeedback(null);
      try {
        await fetchJSON(ENDPOINTS.questionAnswers(question.id), {
          method: 'POST',
          body: JSON.stringify({
            response: response ?? '',
            action,
            expected_entity_version: question.entity_version,
          }),
        });
        const labels = { answer: '已回答并记录', skip: '已暂时跳过', dismiss: '已忽略该问题' };
        setSessionDone((n) => n + 1);
        setFeedback({ text: labels[action], tone: 'success' });
        await loadPending({ silent: true });
      } catch (cause) {
        setFeedback({ text: cause instanceof Error ? cause.message : '操作失败', tone: 'error' });
      } finally {
        setBusy(null);
      }
    },
    [question, busy, loadPending],
  );

  const reviewCandidate = useCallback(
    async (id: string, action: 'approve' | 'reject' | 'skip', payload?: Record<string, unknown>) => {
      if (busy !== null) return;
      setExitDir(action === 'approve' ? 'confirm' : 'skip');
      setBusy(id);
      setFeedback(null);
      try {
        const target = candidates.find((c) => c.id === id);
        const res = await fetchJSON<{ ok: boolean; status: string; item_id?: string }>(
          ENDPOINTS.candidateReview(id),
          {
            method: 'POST',
            body: JSON.stringify({
              action,
              payload,
              ...(target ? { expected_entity_version: target.entity_version } : {}),
            }),
          },
        );
        const labels = { approve: '已确认进入个人数据集', reject: '已标记为不准确', skip: '已跳过' };
        setSessionDone((n) => n + 1);
        if (action === 'approve' && res.item_id) {
          setLastApprovedUndo({
            itemId: res.item_id,
            text: (target?.display_text ?? '').slice(0, 28) || '刚确认的记录',
          });
        } else {
          setLastApprovedUndo(null);
        }
        setFeedback({ text: labels[action], tone: 'success' });
        setEditingCandidateId(null);
        setSelectedCandidateIds((prev) => {
          if (!prev.has(id)) return prev;
          const next = new Set(prev);
          next.delete(id);
          return next;
        });
        setCandidates((prev) => {
          const idx = prev.findIndex((c) => c.id === id);
          const next = prev.filter((c) => c.id !== id);
          const nextFocus = next[Math.min(idx, Math.max(0, next.length - 1))]?.id ?? null;
          setActiveCandidateId(nextFocus);
          return next;
        });
        if (action === 'approve') void loadSettled();
      } catch (cause) {
        setFeedback({ text: cause instanceof Error ? cause.message : '操作失败', tone: 'error' });
        if (payload) throw cause;
      } finally {
        setBusy(null);
      }
    },
    [busy, candidates, loadSettled],
  );

  const undoLastApproved = useCallback(async () => {
    if (!lastApprovedUndo || busy !== null) return;
    setBusy(lastApprovedUndo.itemId);
    try {
      await fetchJSON(ENDPOINTS.revokeItem(lastApprovedUndo.itemId), {
        method: 'POST',
        body: JSON.stringify({
          expected_item_version: 1,
          reason: '核对页误点一步撤回',
        }),
      });
      setLastApprovedUndo(null);
      setSessionDone((n) => Math.max(0, n - 1));
      setFeedback({ text: '已撤回刚确认的条目，它已退出个人数据集', tone: 'info' });
      await loadSettled();
    } catch (cause) {
      setLastApprovedUndo(null);
      setFeedback({ text: errorMessage(cause), tone: 'error' });
    } finally {
      setBusy(null);
    }
  }, [busy, lastApprovedUndo, loadSettled]);

  const batchReviewSelected = useCallback(
    async (action: 'approve' | 'reject', explicitTargets?: Candidate[]) => {
      const targets =
        explicitTargets ?? candidates.filter((c) => selectedCandidateIds.has(c.id));
      if (busy !== null || !targets.length) return;
      setExitDir(action === 'approve' ? 'confirm' : 'skip');
      setBusy('batch');
      setLastApprovedUndo(null);
      setFeedback(null);
      try {
        const result = await fetchJSON<{ approved: number; rejected: number; errors: number }>(
          ENDPOINTS.batchReview,
          {
            method: 'POST',
            body: JSON.stringify({
              action,
              candidate_ids: targets.map((c) => c.id),
              items: targets.map((c) => ({ id: c.id, expected_entity_version: c.entity_version })),
            }),
          },
        );
        const doneCount = action === 'approve' ? result.approved : result.rejected;
        setSessionDone((n) => n + doneCount);
        setSelectedCandidateIds(new Set());
        setFeedback({
          text:
            action === 'approve'
              ? `已批量确认 ${result.approved} 条${result.errors ? `，另有 ${result.errors} 条需逐条更正` : ''}`
              : `已批量标记 ${result.rejected} 条为不准确${result.errors ? `（${result.errors} 条冲突）` : ''}`,
          tone: result.errors ? 'info' : 'success',
        });
        await Promise.all([
          loadPending({ silent: true }),
          ...(action === 'approve' ? [loadSettled()] : []),
        ]);
      } catch (cause) {
        setFeedback({ text: cause instanceof Error ? cause.message : '批量处理失败', tone: 'error' });
        await loadPending({ silent: true });
      } finally {
        setBusy(null);
      }
    },
    [busy, candidates, loadPending, loadSettled, selectedCandidateIds],
  );

  const batchApprove = useCallback(
    () => batchReviewSelected('approve', candidates),
    [batchReviewSelected, candidates],
  );

  const confirmRevokeSettled = useCallback(async () => {
    const item = revokeTarget;
    if (!item || busy !== null) return;
    setBusy(item.id);
    try {
      await fetchJSON(ENDPOINTS.revokeItem(item.id), {
        method: 'POST',
        body: JSON.stringify({ expected_item_version: item.item_version }),
      });
      setRevokeTarget(null);
      setFeedback({ text: '已撤回该条目，它将退出后续导出', tone: 'info' });
      await loadSettled();
    } catch (cause) {
      setRevokeTarget(null);
      setFeedback({ text: errorMessage(cause), tone: 'error' });
    } finally {
      setBusy(null);
    }
  }, [revokeTarget, busy, loadSettled]);

  // 待确认聚焦流快捷键（不拦截输入框内打字）
  useEffect(() => {
    if (
      activeTab !== 'pending' ||
      state !== 'ready' ||
      busy !== null ||
      editingCandidateId !== null ||
      batchConfirmOpen
    ) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
      if (isEditableElement(event.target)) return;
      // 焦点在按钮等控件上时，Enter / 空格交给控件自身（例如聚焦「不准确」按 Enter 必须是驳回而不是接受）
      if ((event.key === 'Enter' || event.key === ' ') && isInteractiveElement(event.target)) return;

      if (event.key.toLowerCase() === 'z' && lastApprovedUndo) {
        event.preventDefault();
        void undoLastApproved();
        return;
      }

      if (question) {
        if (question.options && question.options.length > 0) {
          const digit = Number(event.key);
          if (Number.isInteger(digit) && digit >= 1 && digit <= question.options.length) {
            event.preventDefault();
            void answerQuestion('answer', question.options[digit - 1]);
            return;
          }
        } else if (event.key === 'Enter') {
          event.preventDefault();
          void answerQuestion('answer', '是');
          return;
        } else if (event.key.toLowerCase() === 'n') {
          event.preventDefault();
          void answerQuestion('answer', '否');
          return;
        }
        if (event.key.toLowerCase() === 's') {
          event.preventDefault();
          void answerQuestion('skip');
        }
        return;
      }

      if (activeCandidate) {
        const lowerKey = event.key.toLowerCase();
        if (event.key === 'Enter') {
          event.preventDefault();
          void reviewCandidate(activeCandidate.id, 'approve');
        } else if (lowerKey === 'e') {
          event.preventDefault();
          setEditingCandidateId(activeCandidate.id);
        } else if (lowerKey === 's') {
          event.preventDefault();
          void reviewCandidate(activeCandidate.id, 'skip');
        } else if (lowerKey === 'x') {
          event.preventDefault();
          void reviewCandidate(activeCandidate.id, 'reject');
        } else if (lowerKey === 'q' && candidates.length > 1) {
          event.preventDefault();
          setQueueOpen((open) => !open);
        } else if ((lowerKey === 'j' || event.key === ']') && candidates.length > 1) {
          event.preventDefault();
          const nextIdx = (activeCandidateIndex + 1) % candidates.length;
          setEditingCandidateId(null);
          setActiveCandidateId(candidates[nextIdx]?.id ?? null);
        } else if ((lowerKey === 'k' || event.key === '[') && candidates.length > 1) {
          event.preventDefault();
          const prevIdx = (activeCandidateIndex - 1 + candidates.length) % candidates.length;
          setEditingCandidateId(null);
          setActiveCandidateId(candidates[prevIdx]?.id ?? null);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    activeTab,
    state,
    busy,
    editingCandidateId,
    batchConfirmOpen,
    question,
    activeCandidate,
    activeCandidateIndex,
    candidates,
    lastApprovedUndo,
    answerQuestion,
    reviewCandidate,
    undoLastApproved,
  ]);

  const pendingTotal = remainingQuestions + candidates.length;
  const todoJudgmentsCount = useMemo(
    () =>
      judgmentCounts
        ? judgmentCounts.todo
        : judgmentRows.filter((r) => r.case.status !== 'approved' && r.case.status !== 'rejected').length,
    [judgmentCounts, judgmentRows],
  );
  const approvedJudgmentsCount = useMemo(
    () =>
      judgmentCounts
        ? judgmentCounts.approved
        : judgmentRows.filter((r) => r.case.status === 'approved').length,
    [judgmentCounts, judgmentRows],
  );

  const visibleJudgments = judgmentRows;

  const visibleSettled = useMemo(() => {
    const q = settledQuery.trim().toLocaleLowerCase();
    return settledItems.filter((item) => {
      if (settledFilter === 'approved' && item.status !== 'approved') return false;
      if (settledFilter === 'stale' && item.status !== 'source_stale') return false;
      if (settledFilter === 'closed' && item.status !== 'superseded' && item.status !== 'revoked') return false;
      if (!q) return true;
      const haystack = `${item.display_text}\n${item.source.diary_date ?? ''}\n${item.evidence?.map((e) => e.quote).join(' ') ?? ''}`.toLocaleLowerCase();
      return haystack.includes(q);
    });
  }, [settledItems, settledQuery, settledFilter]);

  const tabOptions: readonly SegmentedOption<ReviewTab>[] = [
    { value: 'pending', label: '待确认', count: pendingTotal },
    { value: 'judgments', label: '判断选择', count: todoJudgmentsCount > 0 ? todoJudgmentsCount : judgmentTotal },
    { value: 'settled', label: '已沉淀', count: settledItems.length },
  ];

  const subtitle = (() => {
    if (activeTab === 'pending') {
      if (question) return `${remainingQuestions} 个追问待回答，完成后核对 ${candidates.length} 条提取信息`;
      if (candidates.length > 0) return `${candidates.length} 条整理结果等待核对，确认后沉淀为个人数据`;
      return '所有待核对题目与提取条目均已处理完毕';
    }
    if (activeTab === 'judgments') {
      return `共 ${judgmentTotal} 条从日记整理的判断案例，分别确认实际行为与认可选择`;
    }
    return `已沉淀 ${settledItems.length} 条结构化记录，可随时检索、更正或撤回`;
  })();

  const progressRatio = useMemo(() => {
    const total = sessionDone + pendingTotal;
    if (total === 0) return 100;
    return Math.min(100, Math.round((sessionDone / total) * 100));
  }, [sessionDone, pendingTotal]);

  const cardExitVariant = reduced
    ? { opacity: 0 }
    : exitDir === 'confirm'
      ? { opacity: 0, y: -10, scale: 0.985 }
      : { opacity: 0, x: 18 };

  const activeKindTone = activeCandidate
    ? (KIND_TONES[activeCandidate.kind] ?? { badge: 'ps-badge--issue', rail: 'var(--ps-issue)' })
    : { badge: 'ps-badge--issue', rail: 'var(--ps-issue)' };

  return (
    <div className="ps-page ps-page--narrow">
      <header className="ps-page-header">
        <div className="ps-page-title-group">
          <h1>核对</h1>
          <p>{subtitle}</p>
        </div>
        <div className="ps-page-header-right">
          <SegmentedPill
            options={tabOptions}
            value={activeTab}
            onChange={(next) => {
              setActiveTab(next);
              setFeedback(null);
            }}
            ariaLabel="核对视图切换"
            layoutId="review-page-tabs"
            asTabs
          />
        </div>
      </header>

      <AnimatePresence mode="popLayout">
        {feedback ? (
          <motion.div
            key={feedback.text}
            className={`ps-banner ${
              feedback.tone === 'error'
                ? 'ps-banner--error'
                : feedback.tone === 'success'
                  ? 'ps-banner--success'
                  : ''
            }`}
            style={{ marginBottom: 14 }}
            role={feedback.tone === 'error' ? 'alert' : 'status'}
            initial={reduced ? false : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.14 }}
          >
            <span>{feedback.text}</span>
            <div className="ps-focus-secondary-actions">
              {lastApprovedUndo ? (
                <button
                  type="button"
                  className="ps-btn ps-btn--sm"
                  data-testid="review-undo-approve-btn"
                  disabled={busy !== null}
                  onClick={() => void undoLastApproved()}
                >
                  撤回刚确认条目 (Z)
                </button>
              ) : null}
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                onClick={() => {
                  setFeedback(null);
                  setLastApprovedUndo(null);
                }}
              >
                知道了
              </button>
            </div>
          </motion.div>
        ) : null}
      </AnimatePresence>

      <AnimatePresence mode="wait">
        {activeTab === 'pending' ? (
          <motion.section
            key="tab-pending"
            aria-label="待确认队列"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            {state === 'loading' ? (
              <div className="ps-empty">
                <p role="status">正在读取待确认队列…</p>
              </div>
            ) : state === 'error' ? (
              <div className="ps-empty">
                <h3>暂时无法加载核对队列</h3>
                <p>{loadError ?? '加载失败，请稍后重试。'}</p>
                <button type="button" className="ps-btn ps-btn--primary" onClick={() => void loadPending()}>
                  重新加载
                </button>
              </div>
            ) : !question && !activeCandidate ? (
              <div className="ps-empty">
                <h3>待确认队列已清空</h3>
                <p>在思考写作中点击「完成记录」后，整理出的问题与提取信息会汇聚到这里供你快速确认。</p>
                <div className="ps-focus-primary-actions">
                  <Link to="/write" className="ps-btn ps-btn--primary">
                    回到思考图谱
                  </Link>
                  <button type="button" className="ps-btn" onClick={() => void loadPending()}>
                    刷新队列
                  </button>
                </div>
              </div>
            ) : (
              <>
                <div className="ps-review-progress-bar">
                  <div className="ps-progress-track-wrap">
                    <div className="ps-progress-track" aria-hidden="true">
                      <motion.div
                        className="ps-progress-fill"
                        animate={{ width: `${progressRatio}%` }}
                        transition={reduced ? { duration: 0 } : { duration: 0.24, ease: EASE_OUT_EXPO }}
                      />
                    </div>
                    <span className="ps-progress-label">
                      {question
                        ? `追问剩余 ${remainingQuestions} 题`
                        : `第 ${activeCandidateIndex + 1} / ${candidates.length} 条`}
                      {sessionDone > 0 ? ` · 本轮已处理 ${sessionDone}` : ''}
                    </span>
                  </div>
                  <div className="ps-focus-secondary-actions">
                    {!question && candidates.length > 0 ? (
                      <button
                        type="button"
                        className="ps-btn ps-btn--soft ps-btn--sm"
                        disabled={busy !== null}
                        onClick={() => setBatchConfirmOpen(true)}
                      >
                        全部准确
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="ps-btn ps-btn--ghost ps-btn--sm"
                      disabled={busy !== null}
                      onClick={() => void loadPending()}
                    >
                      刷新
                    </button>
                  </div>
                </div>

                <div className="ps-focus-deck">
                  <AnimatePresence mode="popLayout" initial={false}>
                    {question ? (
                      <motion.article
                        key={`question-${question.id}`}
                        className="ps-card ps-card--rail ps-focus-card"
                        style={{ '--ps-rail-color': 'var(--ps-issue)' } as CSSProperties}
                        initial={reduced ? false : { opacity: 0, y: 10, scale: 0.99 }}
                        animate={{ opacity: 1, y: 0, scale: 1 }}
                        exit={cardExitVariant}
                        transition={{ duration: 0.17, ease: EASE_OUT_EXPO }}
                      >
                        <div className="ps-focus-meta">
                          <div className="ps-focus-tags">
                            <span className="ps-card-rail" aria-hidden="true" />
                            <span className="ps-badge ps-badge--issue">
                              {QUESTION_TYPE_LABELS[question.type] ?? question.type}
                            </span>
                            {typeof question.metadata?.phase === 'string' ? (
                              <span className="ps-badge ps-badge--option">
                                {question.metadata.phase === 'endorsed_preference' ? '认可偏好' : '实际行为'}
                              </span>
                            ) : null}
                          </div>
                          <span className="ps-progress-label">剩余 {remainingQuestions} 题</span>
                        </div>

                        <p className="ps-focus-prompt">{question.prompt}</p>

                        {question.options && question.options.length > 0 ? (
                          <div className="ps-option-grid">
                            {question.options.map((opt, idx) => (
                              <button
                                key={opt}
                                type="button"
                                className="ps-btn"
                                disabled={busy !== null}
                                aria-keyshortcuts={idx < 9 ? String(idx + 1) : undefined}
                                onClick={() => void answerQuestion('answer', opt)}
                              >
                                {idx < 9 ? (
                                  <span className="ps-kbd" aria-hidden="true">
                                    {idx + 1}
                                  </span>
                                ) : null}
                                <span>{opt}</span>
                              </button>
                            ))}
                          </div>
                        ) : (
                          <div className="ps-focus-primary-actions">
                            <button
                              type="button"
                              className="ps-btn ps-btn--primary"
                              disabled={busy !== null}
                              aria-keyshortcuts="Enter"
                              onClick={() => void answerQuestion('answer', '是')}
                            >
                              <span>确认</span>
                              <span className="ps-kbd" aria-hidden="true">
                                ↵
                              </span>
                            </button>
                            <button
                              type="button"
                              className="ps-btn"
                              disabled={busy !== null}
                              onClick={() => void answerQuestion('answer', '否')}
                            >
                              不是
                            </button>
                          </div>
                        )}

                        <div className="ps-focus-footer">
                          <span className="muted" style={{ fontSize: '11.5px' }}>
                            回答将补充到对应记录，不确定时可先跳过。
                          </span>
                          <div className="ps-focus-secondary-actions">
                            <button
                              type="button"
                              className="ps-btn ps-btn--ghost ps-btn--sm"
                              disabled={busy !== null}
                              aria-keyshortcuts="S"
                              onClick={() => void answerQuestion('skip')}
                            >
                              <span>暂时跳过</span>
                              <span className="ps-kbd" aria-hidden="true">
                                S
                              </span>
                            </button>
                            <button
                              type="button"
                              className="ps-btn ps-btn--ghost ps-btn--sm"
                              disabled={busy !== null}
                              onClick={() => void answerQuestion('dismiss')}
                            >
                              不想回答
                            </button>
                          </div>
                        </div>
                      </motion.article>
                    ) : activeCandidate ? (
                      <motion.article
                        key={`candidate-${activeCandidate.id}`}
                        className="ps-card ps-card--rail ps-focus-card"
                        style={{ '--ps-rail-color': activeKindTone.rail } as CSSProperties}
                        initial={reduced ? false : { opacity: 0, y: 10, scale: 0.99 }}
                        animate={{ opacity: 1, y: 0, scale: 1 }}
                        exit={cardExitVariant}
                        transition={{ duration: 0.17, ease: EASE_OUT_EXPO }}
                      >
                        <div className="ps-focus-meta">
                          <div className="ps-focus-tags">
                            <span className="ps-card-rail" aria-hidden="true" />
                            <span className={`ps-badge ${activeKindTone.badge}`}>
                              {KIND_LABELS[activeCandidate.kind] ?? activeCandidate.kind}
                            </span>
                            <span className="ps-badge">
                              {STATEMENT_LABELS[activeCandidate.statement_type] ?? activeCandidate.statement_type}
                            </span>
                            {(activeCandidate.similar_settled_count ?? 0) > 0 ? (
                              <span
                                className="ps-badge ps-badge--con"
                                data-testid="review-similar-settled-badge"
                                title={`已沉淀相似记录：${activeCandidate.similar_settled_text ?? '相同陈述'}`}
                              >
                                已沉淀相似记录（{activeCandidate.similar_settled_count}）
                              </span>
                            ) : null}
                          </div>
                          {activeCandidate.diary_date ? (
                            <Link
                              to={`/write?date=${encodeURIComponent(activeCandidate.diary_date)}`}
                              className="ps-badge"
                              style={{ textDecoration: 'none' }}
                              title="打开对应日记"
                            >
                              {activeCandidate.diary_date}
                            </Link>
                          ) : null}
                        </div>

                        <p className="ps-focus-prompt">
                          {activeCandidate.display_text ?? JSON.stringify(activeCandidate.payload)}
                        </p>

                        {activeCandidate.evidence[0]?.quote ? (
                          <blockquote className="ps-quote">
                            {activeCandidate.evidence[0].quote}
                            {activeCandidate.evidence[0].block ? (
                              <cite>摘自【{activeCandidate.evidence[0].block}】</cite>
                            ) : null}
                          </blockquote>
                        ) : null}

                        <AnimatePresence initial={false}>
                          {editingCandidateId === activeCandidate.id ? (
                            <motion.div
                              key="payload-edit"
                              initial={reduced ? false : { opacity: 0, height: 0 }}
                              animate={{ opacity: 1, height: 'auto' }}
                              exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                              transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
                              style={{ overflow: 'hidden' }}
                            >
                              <PayloadEditor
                                payload={activeCandidate.payload}
                                onCancel={() => setEditingCandidateId(null)}
                                onSave={(payload) => reviewCandidate(activeCandidate.id, 'approve', payload)}
                              />
                            </motion.div>
                          ) : null}
                        </AnimatePresence>

                        <div className="ps-focus-footer">
                          <div className="ps-focus-primary-actions">
                            <button
                              type="button"
                              className="ps-btn ps-btn--primary"
                              disabled={busy !== null}
                              aria-keyshortcuts="Enter"
                              onClick={() => void reviewCandidate(activeCandidate.id, 'approve')}
                            >
                              <span>确认</span>
                              <span className="ps-kbd" aria-hidden="true">
                                ↵
                              </span>
                            </button>
                            <button
                              type="button"
                              className="ps-btn"
                              disabled={busy !== null}
                              aria-keyshortcuts="E"
                              onClick={() =>
                                setEditingCandidateId((prev) =>
                                  prev === activeCandidate.id ? null : activeCandidate.id,
                                )
                              }
                            >
                              <span>{editingCandidateId === activeCandidate.id ? '收起更正' : '更正后确认'}</span>
                              <span className="ps-kbd" aria-hidden="true">
                                E
                              </span>
                            </button>
                          </div>
                          <div className="ps-focus-secondary-actions">
                            <button
                              type="button"
                              className="ps-btn ps-btn--ghost ps-btn--sm"
                              disabled={busy !== null}
                              aria-keyshortcuts="X"
                              onClick={() => void reviewCandidate(activeCandidate.id, 'reject')}
                            >
                              <span>不准确</span>
                              <span className="ps-kbd" aria-hidden="true">
                                X
                              </span>
                            </button>
                            <button
                              type="button"
                              className="ps-btn ps-btn--ghost ps-btn--sm"
                              disabled={busy !== null}
                              aria-keyshortcuts="S"
                              onClick={() => void reviewCandidate(activeCandidate.id, 'skip')}
                            >
                              <span>跳过</span>
                              <span className="ps-kbd" aria-hidden="true">
                                S
                              </span>
                            </button>
                          </div>
                        </div>
                      </motion.article>
                    ) : null}
                  </AnimatePresence>
                </div>

                {!question && candidates.length > 1 ? (
                  <div className="ps-queue-drawer">
                    <div className="ps-toolbar" style={{ padding: '6px 10px', flexWrap: 'wrap', gap: 8 }}>
                      <button
                        type="button"
                        className="ps-queue-toggle"
                        style={{ flex: 1, padding: 0 }}
                        aria-expanded={queueOpen}
                        data-testid="review-queue-toggle"
                        onClick={() => setQueueOpen((open) => !open)}
                      >
                        <span>
                          待确认队列多选分流（{candidates.length} 条
                          {selectedCandidateIds.size > 0 ? ` · 已选 ${selectedCandidateIds.size}` : ''}）
                        </span>
                        <span>{queueOpen ? '收起 (Q) ▴' : '展开多选 (Q) ▾'}</span>
                      </button>
                    </div>
                    <AnimatePresence initial={false}>
                      {queueOpen ? (
                        <motion.div
                          initial={reduced ? false : { opacity: 0, height: 0 }}
                          animate={{ opacity: 1, height: 'auto' }}
                          exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                          transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
                          style={{ overflow: 'hidden' }}
                        >
                          <div
                            className="ps-toolbar"
                            style={{
                              padding: '6px 12px 8px',
                              borderBottom: '1px solid var(--line)',
                              flexWrap: 'wrap',
                              gap: 6,
                            }}
                          >
                            <div className="ps-focus-secondary-actions">
                              <button
                                type="button"
                                className="ps-btn ps-btn--ghost ps-btn--sm"
                                data-testid="queue-select-all-btn"
                                disabled={busy !== null}
                                onClick={() =>
                                  setSelectedCandidateIds((prev) =>
                                    prev.size === candidates.length
                                      ? new Set()
                                      : new Set(candidates.map((c) => c.id)),
                                  )
                                }
                              >
                                {selectedCandidateIds.size === candidates.length ? '取消全选' : '全选队列'}
                              </button>
                            </div>
                            <div className="ps-focus-secondary-actions">
                              <button
                                type="button"
                                className="ps-btn ps-btn--primary ps-btn--sm"
                                data-testid="queue-batch-approve-btn"
                                disabled={busy !== null || selectedCandidateIds.size === 0}
                                onClick={() => void batchReviewSelected('approve')}
                              >
                                确认已选（{selectedCandidateIds.size}）
                              </button>
                              <button
                                type="button"
                                className="ps-btn ps-btn--danger ps-btn--sm"
                                data-testid="queue-batch-reject-btn"
                                disabled={busy !== null || selectedCandidateIds.size === 0}
                                onClick={() => void batchReviewSelected('reject')}
                              >
                                批量不准确（{selectedCandidateIds.size}）
                              </button>
                            </div>
                          </div>
                          <ul className="ps-queue-list">
                            {candidates.map((item) => {
                              const isCurrent = item.id === activeCandidate?.id;
                              const isChecked = selectedCandidateIds.has(item.id);
                              const tone = KIND_TONES[item.kind]?.badge ?? 'ps-badge--issue';
                              return (
                                <li
                                  key={item.id}
                                  style={{ display: 'flex', alignItems: 'center', gap: 8, paddingLeft: 10 }}
                                >
                                  <input
                                    type="checkbox"
                                    aria-label={`勾选候选 ${item.display_text ?? item.id}`}
                                    data-testid={`queue-select-${item.id}`}
                                    checked={isChecked}
                                    disabled={busy !== null}
                                    onChange={(e) => {
                                      const checked = e.target.checked;
                                      setSelectedCandidateIds((prev) => {
                                        const next = new Set(prev);
                                        if (checked) next.add(item.id);
                                        else next.delete(item.id);
                                        return next;
                                      });
                                    }}
                                  />
                                  <button
                                    type="button"
                                    style={{ flex: 1, minWidth: 0 }}
                                    className={`ps-queue-item${isCurrent ? ' is-current' : ''}`}
                                    onClick={() => {
                                      setEditingCandidateId(null);
                                      setActiveCandidateId(item.id);
                                    }}
                                  >
                                    <span className={`ps-badge ${tone}`}>
                                      {KIND_LABELS[item.kind] ?? item.kind}
                                    </span>
                                    <span className="ps-queue-item-text">
                                      {item.display_text ?? JSON.stringify(item.payload)}
                                    </span>
                                    {(item.similar_settled_count ?? 0) > 0 ? (
                                      <span className="ps-badge ps-badge--con">重复提醒</span>
                                    ) : null}
                                    {item.diary_date ? (
                                      <span className="ps-progress-label">{item.diary_date}</span>
                                    ) : null}
                                  </button>
                                </li>
                              );
                            })}
                          </ul>
                        </motion.div>
                      ) : null}
                    </AnimatePresence>
                  </div>
                ) : null}
              </>
            )}
          </motion.section>
        ) : activeTab === 'judgments' ? (
          <motion.section
            key="tab-judgments"
            className="ps-stack"
            aria-label="判断选择核对"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            <div className="ps-toolbar">
              <SegmentedPill
                size="sm"
                layoutId="judgment-filter-pill"
                ariaLabel="判断案例筛选"
                value={judgmentFilter}
                onChange={(next) => {
                  setJudgmentFilter(next);
                  setJudgmentOffset(0);
                }}
                options={[
                  { value: 'all', label: '全部', count: judgmentTotal || judgmentRows.length },
                  { value: 'todo', label: '待核对', count: todoJudgmentsCount },
                  {
                    value: 'approved',
                    label: '已确认',
                    count: approvedJudgmentsCount,
                  },
                ]}
              />
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={judgmentLoading}
                onClick={() => void loadJudgments(judgmentOffset, judgmentFilter)}
              >
                {judgmentLoading ? '正在刷新…' : '刷新列表'}
              </button>
            </div>

            {judgmentError ? (
              <div className="ps-banner ps-banner--error" role="alert">
                {judgmentError}
              </div>
            ) : null}

            {judgmentLoading && judgmentRows.length === 0 ? (
              <div className="ps-empty">
                <p role="status">正在读取判断案例…</p>
              </div>
            ) : visibleJudgments.length === 0 ? (
              <div className="ps-empty">
                <h3>暂无匹配的判断案例</h3>
                <p>在写作页点击右下角「整理判断」生成候选案例后，可在此集中完成认可选择与训练用途授权。</p>
                <Link to="/write" className="ps-btn ps-btn--primary">
                  前往思考图谱
                </Link>
              </div>
            ) : (
              <div className="ps-stack">
                {visibleJudgments.map((row) => (
                  <article
                    key={row.case.case_id}
                    className="ps-card ps-card--rail ps-stack"
                    style={
                      {
                        '--ps-rail-color':
                          row.case.status === 'approved' ? 'var(--ps-pro)' : 'var(--ps-con)',
                      } as CSSProperties
                    }
                  >
                    <div className="ps-focus-meta">
                      <div className="ps-focus-tags">
                        <span className="ps-card-rail" aria-hidden="true" />
                        <h2 style={{ margin: 0, fontSize: '14.5px', fontWeight: 600 }}>
                          {row.case.options.map((o) => o.text).join(' / ')}
                        </h2>
                      </div>
                      <span className="ps-badge">版本 {row.case.case_version}</span>
                    </div>

                    {row.case.field_evidence.episode?.length ? (
                      <details>
                        <summary style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--ink-secondary)' }}>
                          查看原文证据（{row.case.field_evidence.episode.length} 段）
                        </summary>
                        <div className="ps-stack" style={{ marginTop: 8 }}>
                          {row.case.field_evidence.episode.map((e) => (
                            <blockquote
                              key={'start' in e ? `${e.start}-${e.end}` : e.answer_id}
                              className="ps-quote"
                            >
                              {e.quote}
                            </blockquote>
                          ))}
                        </div>
                      </details>
                    ) : null}

                    {row.source_state === 'current' ? (
                      <JudgmentReview
                        key={row.case.case_id}
                        item={row.case}
                        onChange={(updated) => {
                          setJudgmentRows((all) =>
                            all.map((r) => (r.case.case_id === updated.case_id ? { ...r, case: updated } : r)),
                          );
                          void loadJudgments(judgmentOffset, judgmentFilter);
                        }}
                      />
                    ) : (
                      <div className="ps-banner ps-banner--warn">
                        来源已变化，请回到对应日记重新整理后再确认。
                      </div>
                    )}
                  </article>
                ))}
              </div>
            )}

            {judgmentFilteredTotal > JUDGMENT_PAGE_SIZE ? (
              <div className="ps-pagination">
                <button
                  type="button"
                  className="ps-btn ps-btn--sm"
                  disabled={judgmentOffset === 0 || judgmentLoading}
                  onClick={() => setJudgmentOffset((v) => Math.max(0, v - JUDGMENT_PAGE_SIZE))}
                >
                  上一页
                </button>
                <span>
                  {judgmentFilteredTotal ? judgmentOffset + 1 : 0}–
                  {Math.min(judgmentOffset + JUDGMENT_PAGE_SIZE, judgmentFilteredTotal)} / {judgmentFilteredTotal}
                </span>
                <button
                  type="button"
                  className="ps-btn ps-btn--sm"
                  disabled={judgmentOffset + JUDGMENT_PAGE_SIZE >= judgmentFilteredTotal || judgmentLoading}
                  onClick={() => setJudgmentOffset((v) => v + JUDGMENT_PAGE_SIZE)}
                >
                  下一页
                </button>
              </div>
            ) : null}
          </motion.section>
        ) : (
          <motion.section
            key="tab-settled"
            className="ps-stack"
            aria-label="已沉淀个人数据"
            initial={reduced ? false : { opacity: 0, y: 5 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
          >
            <div className="ps-toolbar">
              <div className="ps-toolbar-left">
                <input
                  type="search"
                  className="ps-input ps-search-input"
                  aria-label="搜索已沉淀数据"
                  placeholder="搜索陈述、日期或原文证据…"
                  value={settledQuery}
                  onChange={(e) => setSettledQuery(e.target.value)}
                />
                <SegmentedPill
                  size="sm"
                  layoutId="settled-filter-pill"
                  ariaLabel="已沉淀状态筛选"
                  value={settledFilter}
                  onChange={setSettledFilter}
                  options={[
                    { value: 'all', label: '全部', count: settledItems.length },
                    {
                      value: 'approved',
                      label: '已确认',
                      count: settledItems.filter((i) => i.status === 'approved').length,
                    },
                    {
                      value: 'stale',
                      label: '来源变化',
                      count: settledItems.filter((i) => i.status === 'source_stale').length,
                    },
                    {
                      value: 'closed',
                      label: '已更正/撤回',
                      count: settledItems.filter((i) => i.status === 'superseded' || i.status === 'revoked').length,
                    },
                  ]}
                />
              </div>
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={settledLoading}
                onClick={() => void loadSettled()}
              >
                {settledLoading ? '正在刷新…' : '刷新'}
              </button>
            </div>

            {settledError ? (
              <div className="ps-banner ps-banner--error" role="alert">
                {settledError}
              </div>
            ) : null}

            {settledLoading && settledItems.length === 0 ? (
              <div className="ps-empty">
                <p role="status">正在读取已沉淀条目…</p>
              </div>
            ) : visibleSettled.length === 0 ? (
              <div className="ps-empty">
                <h3>{settledItems.length === 0 ? '还没有已沉淀条目' : '没有匹配的条目'}</h3>
                <p>
                  {settledItems.length === 0
                    ? '在「待确认」中核对通过的内容会进入这里，并作为后续导出的个人数据集来源。'
                    : '尝试清空搜索词或切换状态筛选。'}
                </p>
              </div>
            ) : (
              <div className="ps-stack">
                {visibleSettled.map((item) => {
                  const statusMeta = SETTLED_STATUS_LABELS[item.status] ?? {
                    label: '待确认',
                    tone: '',
                    rail: 'var(--ps-border-strong)',
                  };
                  const expanded = expandedSettledId === item.id;
                  const editing = editingSettledId === item.id;

                  return (
                    <article
                      key={item.id}
                      className="ps-card ps-card--rail ps-archive-item"
                      style={{ '--ps-rail-color': statusMeta.rail } as CSSProperties}
                    >
                      <div className="ps-archive-item-head">
                        <div className="ps-archive-item-title-wrap">
                          <span className="ps-card-rail" aria-hidden="true" />
                          <p className="ps-archive-item-title">{item.display_text}</p>
                        </div>
                        <div className="ps-focus-tags" style={{ flexShrink: 0 }}>
                          <span className={`ps-badge ${statusMeta.tone}`}>{statusMeta.label}</span>
                          {item.source.diary_date ? (
                            <Link
                              to={`/write?date=${encodeURIComponent(item.source.diary_date)}`}
                              className="ps-badge"
                              style={{ textDecoration: 'none' }}
                              title="打开对应日记"
                            >
                              {item.source.diary_date}
                            </Link>
                          ) : null}
                          <span className="ps-badge">v{item.item_version}</span>
                        </div>
                      </div>

                      <div className="ps-toolbar">
                        <div className="ps-focus-secondary-actions">
                          {item.evidence && item.evidence.length > 0 ? (
                            <button
                              type="button"
                              className="ps-btn ps-btn--ghost ps-btn--sm"
                              onClick={() => setExpandedSettledId(expanded ? null : item.id)}
                            >
                              {expanded ? '收起原文证据' : `原文证据（${item.evidence.length}）`}
                            </button>
                          ) : null}
                        </div>
                        {item.status === 'approved' ? (
                          <div className="ps-focus-secondary-actions">
                            <button
                              type="button"
                              className="ps-btn ps-btn--sm"
                              disabled={busy !== null}
                              onClick={() => setEditingSettledId(editing ? null : item.id)}
                            >
                              {editing ? '取消更正' : '更正'}
                            </button>
                            <button
                              type="button"
                              className="ps-btn ps-btn--danger ps-btn--sm"
                              disabled={busy !== null}
                              onClick={() => setRevokeTarget(item)}
                            >
                              撤回
                            </button>
                          </div>
                        ) : null}
                      </div>

                      <AnimatePresence initial={false}>
                        {expanded && item.evidence?.length ? (
                          <motion.div
                            key="settled-evidence"
                            className="ps-stack"
                            initial={reduced ? false : { opacity: 0, height: 0 }}
                            animate={{ opacity: 1, height: 'auto' }}
                            exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
                            style={{ overflow: 'hidden' }}
                          >
                            {item.evidence.map((e, idx) => (
                              <blockquote key={idx} className="ps-quote">
                                {e.quote}
                              </blockquote>
                            ))}
                          </motion.div>
                        ) : null}
                      </AnimatePresence>

                      <AnimatePresence initial={false}>
                        {editing ? (
                          <motion.div
                            key="settled-edit"
                            initial={reduced ? false : { opacity: 0, height: 0 }}
                            animate={{ opacity: 1, height: 'auto' }}
                            exit={reduced ? { opacity: 0 } : { opacity: 0, height: 0 }}
                            transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
                            style={{ overflow: 'hidden' }}
                          >
                            <PayloadEditor
                              payload={item.payload}
                              onCancel={() => setEditingSettledId(null)}
                              onSave={async (payload) => {
                                await fetchJSON(ENDPOINTS.supersedeItem(item.id), {
                                  method: 'POST',
                                  body: JSON.stringify({
                                    payload,
                                    expected_item_version: item.item_version,
                                  }),
                                });
                                setEditingSettledId(null);
                                setFeedback({ text: '已更正并生成新版本', tone: 'success' });
                                await loadSettled();
                              }}
                            />
                          </motion.div>
                        ) : null}
                      </AnimatePresence>
                    </article>
                  );
                })}
              </div>
            )}
          </motion.section>
        )}
      </AnimatePresence>

      <ConfirmDialog
        open={batchConfirmOpen}
        title={`全部确认 ${candidates.length} 条候选？`}
        onClose={() => setBatchConfirmOpen(false)}
      >
        <p>
          这 {candidates.length} 条候选会一次性进入个人数据集，包括还没逐条看过的。之后只能在「已沉淀」里逐条更正或撤回。
        </p>
        {candidates.length > 0 ? (
          <ul className="ps-stack" style={{ margin: 0, paddingLeft: 18, fontSize: 12.5 }}>
            {candidates.slice(0, 5).map((c) => (
              <li key={c.id}>{c.display_text ?? JSON.stringify(c.payload)}</li>
            ))}
            {candidates.length > 5 ? <li className="muted">……另有 {candidates.length - 5} 条</li> : null}
          </ul>
        ) : null}
        <div className="ps-modal-actions">
          <button type="button" className="ps-btn ps-btn--sm" autoFocus onClick={() => setBatchConfirmOpen(false)}>
            逐条核对
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--primary ps-btn--sm"
            disabled={busy !== null}
            onClick={() => {
              setBatchConfirmOpen(false);
              void batchApprove();
            }}
          >
            全部确认
          </button>
        </div>
      </ConfirmDialog>

      <ConfirmDialog
        open={revokeTarget !== null}
        title="撤回这条数据条目？"
        onClose={() => {
          if (busy === null) setRevokeTarget(null);
        }}
      >
        <p>
          撤回后，这条条目会失效并退出后续导出。它只作用于这一条，不会影响来源日记和其他条目。
        </p>
        {revokeTarget ? <blockquote className="ps-quote">{revokeTarget.display_text}</blockquote> : null}
        <div className="ps-modal-actions">
          <button
            type="button"
            className="ps-btn ps-btn--sm"
            autoFocus
            disabled={busy !== null}
            onClick={() => setRevokeTarget(null)}
          >
            保留
          </button>
          <button
            type="button"
            className="ps-btn ps-btn--danger ps-btn--sm"
            disabled={busy !== null}
            onClick={() => void confirmRevokeSettled()}
          >
            {busy !== null ? '正在撤回…' : '确认撤回'}
          </button>
        </div>
      </ConfirmDialog>
    </div>
  );
}
