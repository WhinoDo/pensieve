import './writing-scene.css';
import { errorMessage } from '../../ui/errors';
import { apiURL, isApiAvailable } from '../../api/base';
import { judgmentDraftKey } from './storageKeys';
import { isObject } from '../../types/guards';
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { capture, insights, JudgmentBatchReadError, type Capture, type Captured, type Insights, type Judgment } from './api';
import { collectJudgmentCases, isReconcileConflict, type BatchCollection, type BatchIdentity } from './judgmentBatch';
import { fetchRoutingCases } from '../thinking/api';
import type { RoutingCaseItem, RoutingCaseSummary } from '../thinking/types';

const JudgmentAnimation = lazy(() =>
  import('./JudgmentAnimation').then((m) => ({ default: m.JudgmentAnimation })),
);
const RoutingCalibrationSection = lazy(() =>
  import('../dataset/RoutingCalibrationSection').then((m) => ({
    default: m.RoutingCalibrationSection,
  })),
);

type Saved = { diary: string; request: Capture; receipt?: Captured };

/** 整理流程的终态：到达后停止轮询，也不再显示等待提示。 */
const TERMINAL_STATES = ['preview_ready', 'terminal_failed', 'stale', 'cancelled'] as const;

/** 非 preview_ready 阶段沿用既有的洞察轮询间隔。 */
const INSIGHTS_POLL_MS = 2500;

/** 各处理状态给用户的说明文案（替代嵌套三元）。 */
const STATUS_TEXT: Record<string, string> = {
  preview_ready: '上次提交已整理完成，可在下方核对选择与用途。',
  stale: '原文已更新，请重新整理。',
  cancelled: '本次整理已取消。',
  terminal_failed: '本次整理失败。请稍后重试。',
  extracting: '正在识别记录中的事件…',
  validating: '正在核对原文证据…',
  retryable_failed: '暂时无法连接，稍后自动重试。',
};

/** 读取本地保存记录：localStorage 可能不可用，失败时按没有记录处理。 */
function readSaved(key: string): Saved | null {
  try {
    return JSON.parse(localStorage.getItem(key) ?? 'null') as Saved | null;
  } catch {
    return null;
  }
}

/** 洞察是否属于本次保存回执对应的同一份提交。 */
function matchesReceipt(data: Insights, receipt: Captured): boolean {
  if (!isObject(data) || !isObject(data.processing) || typeof data.processing.state !== 'string'
    || !Array.isArray(data.case_refs) || !Array.isArray(data.unknowns)
    || !data.unknowns.every((value: unknown) => typeof value === 'string')
    || !data.case_refs.every((ref: unknown) => isObject(ref) && typeof ref.case_id === 'string'
      && typeof ref.case_version === 'number' && Number.isSafeInteger(ref.case_version) && ref.case_version > 0)) return false;
  return data.revision_id === receipt.revision_id
    && data.processing.run_id === receipt.processing.run_id
    && data.processing.revision_id === receipt.processing.revision_id
    && data.processing.recipe_version === receipt.processing.recipe_version
    && data.processing.input_hash === receipt.processing.input_hash;
}

/** 本次读取冻结的处理身份：跨页必须完全一致。 */
function identityOf(processing: Insights['processing']): BatchIdentity {
  return {
    run_id: processing.run_id,
    revision_id: processing.revision_id,
    recipe_version: processing.recipe_version,
    input_hash: processing.input_hash,
  };
}

/** 读取失败的用户可见文案：不出现 [object Object]，也不回显原始校验内容。 */
function readFailureMessage(cause: unknown): string {
  if (cause instanceof JudgmentBatchReadError) return cause.message;
  if (cause instanceof Error && cause.message) return cause.message;
  return '读取整理结果失败，请刷新结果重试。';
}

type ConflictBudget = { generation: number; used: number };

/**
 * 冲突重启额度属于该次回执/手动刷新代次：只在代次变化时重置，
 * 不随轮询或 effect 重新执行清零，避免变成无限重试。
 */
function conflictBudgetLeft(budget: { current: ConflictBudget }, generation: number): boolean {
  if (budget.current.generation !== generation) budget.current = { generation, used: 0 };
  return budget.current.used === 0;
}

function consumeConflictBudget(budget: { current: ConflictBudget }, generation: number): void {
  if (budget.current.generation !== generation) budget.current = { generation, used: 0 };
  budget.current.used += 1;
}

type PanelProps = {
  date: string;
  ready: boolean;
  prepare?: () => Promise<{ diary: string; request: Capture }>;
  routingDiaryId?: string;
  routingRefreshNonce?: number;
  routingOnly?: boolean;
  reducedMotion?: boolean;
};

/** The panel owns its date/board boundary even when its parent reuses the same component. */
export function JudgmentPanel(props: PanelProps) {
  return <DateJudgmentPanel key={props.routingDiaryId ?? props.date} {...props} />;
}

function DateJudgmentPanel({
  date,
  ready,
  prepare,
  routingDiaryId,
  routingRefreshNonce = 0,
  routingOnly = false,
  reducedMotion = false,
}: PanelProps) {
  const key = judgmentDraftKey(date);
  const [saved, setSaved] = useState<Saved | null>(() => readSaved(key));
  const [result, setResult] = useState<Insights | null>(null);
  const [cases, setCases] = useState<Judgment[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [drawerCollapsed, setDrawerCollapsed] = useState<boolean>(() => !readSaved(key));
  const [animateNext, setAnimateNext] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const [routingCases, setRoutingCases] = useState<RoutingCaseItem[]>([]);
  const [routingSummary, setRoutingSummary] = useState<RoutingCaseSummary | null>(null);
  const [routingLoading, setRoutingLoading] = useState(false);
  const [routingError, setRoutingError] = useState('');
  const routingSeqRef = useRef(0);
  /** 批量读取进行中：加载期间不显示“没有事件”，也不显示部分案例。 */
  const [collecting, setCollecting] = useState(false);
  /** 读取失败需要用户手动刷新：不再回到 2.5 秒轮询回环。 */
  const [needsRefresh, setNeedsRefresh] = useState(false);
  /** 读取代次：新提交、手动刷新或日期切换都会 +1，令旧读取立即失效。 */
  const generationRef = useRef(0);
  /** 冲突重启额度，按代次计数。 */
  const conflictBudget = useRef<ConflictBudget>({ generation: -1, used: 0 });
  const mounted = useRef(false);
  const activeCommand = useRef<number | null>(null);
  const activeRead = useRef<AbortController | null>(null);
  /** Invalidate before awaiting draft persistence, not after prepare returns. */
  function invalidateRead(): number {
    generationRef.current += 1;
    activeRead.current?.abort();
    activeRead.current = null;
    return generationRef.current;
  }
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      generationRef.current += 1;
      activeCommand.current = null;
      activeRead.current?.abort();
      activeRead.current = null;
    };
  }, []);
  const commandIsCurrent = (ticket: number) => mounted.current
    && activeCommand.current === ticket && generationRef.current === ticket;
  const store = (value: Saved) => {
    // 本地存储可能因配额/隐私模式写入失败，不应打断提交流程
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* 忽略：仅保留内存状态 */ }
    setSaved(value);
  };
  async function submit(retry = false) {
    if (routingOnly || !prepare) return;
    if (activeCommand.current !== null || !mounted.current) return;
    // This component's key freezes the date; the ticket also isolates same-date submissions.
    const ticket = invalidateRead();
    activeCommand.current = ticket;
    setDrawerCollapsed(false);
    setBusy(true); setError(''); setNeedsRefresh(false); setCollecting(false);
    setResult(null); setCases([]); setAnimateNext(false);
    try {
      const input = retry && saved && !saved.receipt ? saved : await prepare();
      if (!commandIsCurrent(ticket)) return;
      store(input);
      const receipt = await capture(input.diary, input.request);
      if (!commandIsCurrent(ticket)) return;
      setAnimateNext(true); store({ ...input, receipt });
    } catch (e) {
      if (!commandIsCurrent(ticket)) return;
      setError(e instanceof Error && e.message ? e.message : '提交失败，请重试');
    } finally {
      if (commandIsCurrent(ticket)) { activeCommand.current = null; setBusy(false); }
    }
  }
  /** 手动刷新结果：只重新读取，不重新 capture、不调用处理 retry、不重发原文。 */
  function refreshResults() {
    if (activeCommand.current !== null) return;
    invalidateRead();
    setRefreshToken(t => t + 1);
    setResult(null); setCases([]); setError(''); setNeedsRefresh(false); setCollecting(false);
  }
  useEffect(() => {
    if (!saved || !saved.receipt) return;
    const { receipt, diary } = saved;
    const controller = new AbortController();
    activeRead.current = controller;
    const generation = generationRef.current;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    /** 本次读取是否已失效：取消、卸载、换日期或新提交都算。 */
    const invalid = () => !mounted.current || stopped || controller.signal.aborted || generationRef.current !== generation;

    const sleep = (ms: number) => new Promise<void>((resolve) => {
      const onAbort = () => { if (timer !== undefined) clearTimeout(timer); resolve(); };
      timer = setTimeout(() => { controller.signal.removeEventListener('abort', onAbort); resolve(); }, ms);
      controller.signal.addEventListener('abort', onAbort, { once: true });
    });

    const readInsights = async () => {
      const data = await insights(diary, receipt.revision_id, controller.signal);
      if (invalid()) throw new JudgmentBatchReadError('cancelled', '读取已取消。');
      if (!matchesReceipt(data, receipt)) {
        throw new JudgmentBatchReadError('protocol', '整理结果与本次提交的版本不一致，请刷新结果重新读取。');
      }
      return data;
    };

    /** 读取失败：丢弃暂存案例，交给用户手动刷新，不自动重跑。 */
    const failRead = (message: string) => {
      if (invalid()) return;
      setResult(null); setCases([]); setCollecting(false); setError(message); setNeedsRefresh(true);
    };

    /** 收齐后一次性发布：洞察与案例在同一个成功分支里更新。 */
    const publish = (next: Insights, nextCases: Judgment[], requireRefresh = false) => {
      if (invalid()) return;
      setResult(next); setCases(nextCases); setError(''); setNeedsRefresh(requireRefresh); setCollecting(false);
    };

    /** 末页状态变化：丢弃待发布案例，重新读取洞察显示真实状态。 */
    async function reloadAfterStateChange(): Promise<void> {
      let fresh: Insights;
      try {
        fresh = await readInsights();
      } catch (cause) {
        if (invalid()) return;
        failRead(readFailureMessage(cause));
        return;
      }
      if (invalid()) return;
      if (fresh.processing.state === 'preview_ready') {
        // 状态在读取期间反复变化：不发布空结果，交给手动刷新重新对账。
        failRead('整理结果状态在读取期间发生变化，请刷新结果重新读取。');
        return;
      }
      publish(fresh, [], true);
    }

    /** 非 preview_ready 阶段：沿用既有的 2.5 秒轮询语义；进入批量读取后不再回到这个回环。 */
    async function pollInsights(): Promise<Insights | null> {
      for (;;) {
        let data: Insights;
        try {
          data = await readInsights();
        } catch (cause) {
          if (invalid()) return null;
          if (cause instanceof JudgmentBatchReadError) {
            failRead(readFailureMessage(cause));
            return null;
          }
          setCases([]);
          setError(cause instanceof Error && cause.message ? cause.message : '暂时无法读取结果，正在重连');
          await sleep(INSIGHTS_POLL_MS);
          if (invalid()) return null;
          continue;
        }
        if (invalid()) return null;
        if (data.processing.state === 'preview_ready') {
          setCollecting(true); setResult(null); setError(''); setNeedsRefresh(false);
          return data;
        }
        setResult(data); setError('');
        if ((TERMINAL_STATES as readonly string[]).includes(data.processing.state)) return null;
        await sleep(INSIGHTS_POLL_MS);
        if (invalid()) return null;
      }
    }

    /** 批量读取：固定清单分页收齐后一次性发布。 */
    async function collectAndPublish(first: Insights): Promise<void> {
      setCollecting(true); setCases([]);
      let current = first;
      for (;;) {
        if (invalid()) return;
        if (!matchesReceipt(current, receipt)) {
          failRead('整理结果与本次提交的版本不一致，请刷新结果重新读取。');
          return;
        }
        const refs = current.case_refs;
        if (!refs.length) {
          // 零清单：合法空结果，直接发布，不发案例请求。
          publish(current, []);
          return;
        }
        let collected: BatchCollection;
        try {
          collected = await collectJudgmentCases({
            runId: current.processing.run_id,
            identity: identityOf(current.processing),
            caseRefs: refs,
            signal: controller.signal,
          });
        } catch (cause) {
          if (invalid()) return;
          if (isReconcileConflict(cause) && conflictBudgetLeft(conflictBudget, generation)) {
            consumeConflictBudget(conflictBudget, generation);
            // 完整重启：重新读取洞察并核对回执，随后由新的收集调用从 offset 0、
            // read_instance=null 重新开始（清单、摘要、读取实例、偏移与暂存案例全部重来）。
            let fresh: Insights;
            try {
              fresh = await readInsights();
            } catch (reloadCause) {
              if (invalid()) return;
              failRead(readFailureMessage(reloadCause));
              return;
            }
            if (invalid()) return;
            if (!matchesReceipt(fresh, receipt)) {
              failRead('整理结果与本次提交的版本不一致，请刷新结果重新读取。');
              return;
            }
            if (fresh.processing.state !== 'preview_ready') {
              publish(fresh, [], true);
              return;
            }
            current = fresh;
            continue;
          }
          failRead(readFailureMessage(cause));
          return;
        }
        if (invalid()) return;
        if (collected.processing.state !== 'preview_ready') {
          await reloadAfterStateChange();
          return;
        }
        publish(current, collected.cases);
        return;
      }
    }

    async function run(): Promise<void> {
      try {
        const data = await pollInsights();
        if (!data) return;
        await collectAndPublish(data);
      } catch (cause) {
        if (invalid()) return;
        failRead(readFailureMessage(cause));
      }
    }
    void run();
    return () => {
      stopped = true; controller.abort();
      if (activeRead.current === controller) activeRead.current = null;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [saved, refreshToken]);

  const loadRoutingCases = useCallback(
    async (signal?: AbortSignal) => {
      if (!routingDiaryId || !isApiAvailable()) return;
      const seq = ++routingSeqRef.current;
      setRoutingLoading(true);
      setRoutingError('');
      try {
        const data = await fetchRoutingCases({ diaryId: routingDiaryId, limit: 120 }, signal);
        if (signal?.aborted || seq !== routingSeqRef.current) return;
        setRoutingCases(data.cases);
        setRoutingSummary(data.summary);
      } catch (cause: unknown) {
        if (signal?.aborted || seq !== routingSeqRef.current) return;
        setRoutingError(errorMessage(cause));
      } finally {
        if (!signal?.aborted && seq === routingSeqRef.current) {
          setRoutingLoading(false);
        }
      }
    },
    [routingDiaryId],
  );

  useEffect(() => {
    if (!routingDiaryId || !isApiAvailable()) {
      setRoutingCases([]);
      setRoutingSummary(null);
      setRoutingError('');
      return;
    }
    const controller = new AbortController();
    void loadRoutingCases(controller.signal);
    return () => controller.abort();
  }, [routingDiaryId, routingRefreshNonce, loadRoutingCases]);

  const pendingRoutingCount = routingCases.filter(
    (c) => c.status === 'draft' || c.status === 'needs_review',
  ).length;
  const hasJudgmentContent = !routingOnly && Boolean(error || needsRefresh || (saved && !saved.receipt) || saved?.receipt);
  const hasRoutingContent = Boolean(routingDiaryId && (routingCases.length > 0 || routingError));
  const hasDrawerContent = hasJudgmentContent || hasRoutingContent;
  if (routingOnly && !hasRoutingContent) {
    return null;
  }
  const showDrawerBody = hasDrawerContent && !drawerCollapsed;
  const isRunning = Boolean(
    busy ||
    collecting ||
    (!routingOnly && saved?.receipt && !error && !(TERMINAL_STATES as readonly string[]).includes(result?.processing.state ?? '')),
  );
  const pillLabel =
    pendingRoutingCount > 0
      ? `认知校准 · ${pendingRoutingCount} 待核`
      : routingCases.length > 0
        ? `${routingOnly ? '认知校准' : '判断与校准'} · ${routingCases.length}`
        : '判断草稿';
  return <section className={`judgment-panel${showDrawerBody ? ' judgment-panel--expanded' : ' judgment-panel--pill'}`} aria-label={routingOnly ? '认知校准' : '判断草稿'} data-has-body={showDrawerBody ? 'true' : 'false'}>
    <div className="judgment-heading">
      {showDrawerBody ? (
        <details><summary>{routingOnly ? '思考画板认知校准' : '整理判断与认知校准'}</summary><p>{routingOnly ? '画板伴随采集的方案权衡、门控纠偏与旁路参考样本先保留为待核对草稿，仅经本人确认且单独开启训练授权后才进入微调。' : '可以自由写。原文方案判断与画布伴随采集的路由样本均先保留为待核对草稿，仅经本人确认且单独开启训练授权后才进入微调。'}</p></details>
      ) : (
        <span className="judgment-pill-status" title="包含原文判断整理与思考图谱认知网关校准草稿">
          <i className={`judgment-pill-dot${isRunning ? ' is-running' : (result?.processing.state === 'preview_ready' || pendingRoutingCount > 0) ? ' is-ready' : error ? ' is-error' : ''}`} aria-hidden="true" />
          <span>{pillLabel}</span>
        </span>
      )}
      <div className="judgment-heading-actions">
        {!routingOnly ? (
          <button type="button" className="ps-btn ps-btn--sm" disabled={!ready || busy} onClick={() => void submit()}>
            {busy ? '正在提交…' : '整理判断'}
          </button>
        ) : null}
        {hasDrawerContent && (
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm judgment-drawer-toggle"
            aria-expanded={!drawerCollapsed}
            aria-label={drawerCollapsed ? (routingOnly ? '展开认知校准' : '展开判断草稿') : (routingOnly ? '收起认知校准' : '收起判断草稿')}
            onClick={() => setDrawerCollapsed((prev) => !prev)}
          >
            {drawerCollapsed ? '展开' : '收起'}
          </button>
        )}
      </div>
    </div>
    {showDrawerBody && (
      <div className="judgment-drawer-body">
        {hasRoutingContent ? (
          <Suspense fallback={null}>
            <RoutingCalibrationSection
              cases={routingCases}
              summary={routingSummary}
              loading={routingLoading}
              error={routingError}
              compact
              reducedMotion={reducedMotion}
              onRefresh={() => void loadRoutingCases()}
              onCaseUpdated={(updated) => {
                setRoutingCases((prev) =>
                  prev.map((c) => (c.case_id === updated.case_id ? updated : c)),
                );
                void loadRoutingCases();
              }}
              onBatchUpdated={(updatedList) => {
                const byId = new Map(updatedList.map((u) => [u.case_id, u]));
                setRoutingCases((prev) => prev.map((c) => byId.get(c.case_id) ?? c));
                void loadRoutingCases();
              }}
            />
          </Suspense>
        ) : null}
        {hasRoutingContent && hasJudgmentContent ? <hr className="rc-drawer-divider" /> : null}
        {error && <p role="alert">{error}</p>}
        {needsRefresh && saved?.receipt && <button disabled={busy} onClick={refreshResults}>刷新结果</button>}
        {saved && !saved.receipt && <button disabled={busy} onClick={() => void submit(true)}>重试上次提交</button>}
        {saved?.receipt && <p role="status">{needsRefresh && !result ? '读取整理结果失败，请刷新结果。' : collecting ? '正在读取整理结果…' : (STATUS_TEXT[result?.processing.state ?? ''] ?? '记录已保存，等待整理…')}</p>}
        {saved?.receipt && !error && !collecting && !(TERMINAL_STATES as readonly string[]).includes(result?.processing.state ?? '') && <div className="judgment-waiting">
          <h3><span className="judgment-wait-indicator" aria-hidden="true" />整理模式 · 提交原文</h3>
          <p className="judgment-excerpt">{Array.from(saved.request.body).slice(0, 600).join('')}{Array.from(saved.request.body).length > 600 ? '…' : ''}</p>
          <p>结果返回后，将标记原文证据并展示整理过程。</p>
        </div>}
        {result?.processing.state === 'terminal_failed' && saved?.receipt && <button disabled={busy} onClick={async () => {
          if (!saved.receipt) return;
          if (activeCommand.current !== null) return;
          const { receipt } = saved;
          const ticket = invalidateRead();
          activeCommand.current = ticket;
          setBusy(true);
          try {
            const response = await fetch(apiURL(`/api/processing/${receipt.processing.run_id}/retry`), { method: 'POST' });
            if (!commandIsCurrent(ticket)) return;
            if (!response.ok) {
              // 错误体可能是 HTML/空体，防御性解析并带上状态码
              const body: unknown = await response.json().catch(() => null);
              if (!commandIsCurrent(ticket)) return;
              const detail = isObject(body) && typeof body.detail === 'string' ? body.detail : null;
              throw new Error(detail ?? `重试失败（${response.status}）`);
            }
            // 重试整理是新的处理尝试：切换代次，旧读取失效，冲突额度重新计数。
            setRefreshToken(t => t + 1); setError('');
          } catch (e) { if (commandIsCurrent(ticket)) setError(errorMessage(e)); }
          finally { if (commandIsCurrent(ticket)) { activeCommand.current = null; setBusy(false); } }
        }}>重试整理</button>}
        {!error && !collecting && !needsRefresh && result?.processing.state === 'preview_ready' && cases.length === 0 && <p>这次没有可生成选择题的事件，不需要补造选项。</p>}
        {cases.length > 0 && saved?.receipt && <Suspense fallback={null}><JudgmentAnimation key={saved.receipt.processing.run_id} raw={saved.request.body}
          revision={saved.receipt.revision_id} cases={cases} autoPlay={animateNext} onChange={item => { setAnimateNext(false); setCases(all => all.map(c => c.case_id === item.case_id ? item : c)); }} /></Suspense>}
        {cases.some(c => !['approved', 'rejected', 'revoked'].includes(c.status)) && result?.unknowns.length ? <ul>{result.unknowns.map(u => <li key={u}>{u}</li>)}</ul> : null}
      </div>
    )}
  </section>;
}
