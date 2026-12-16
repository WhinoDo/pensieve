/**
 * 「标注」页状态：对应旧栈 js/store.js 的模块级信号组——records/stats/filter/
 * activeId。旧栈信号存活于模块作用域（跨视图切换不丢），因此这里以 App 级
 * Provider 承载，LabelPage 通过 useLabelStore 消费；派生选择器与旧页一致。
 */
import { errorMessage } from '../ui/errors';
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { getRecords, getStats } from '../api/client';
import { DEMO_SOURCE } from '../types/data';
import { type RecordItem, type Stats } from '../types/label';

export type FilterKind = 'all' | 'pending' | 'done' | 'skipped';

/** 「全部」过滤值：与 FilterKind 及 api/client.ts 的签名共用一处命名常量。 */
export const FILTER_ALL: FilterKind = 'all';

export const FILTERS: readonly { kind: FilterKind; label: string }[] = [
  { kind: FILTER_ALL, label: '全部' },
  { kind: 'pending', label: '待回答' },
  { kind: 'done', label: '已确认' },
  { kind: 'skipped', label: '已跳过' },
];

export const isDone = (item: RecordItem): boolean => item.row.reviewed === true;
export const needsAnswer = (item: RecordItem): boolean => !item.row.reviewed && !item.skipped;

export const recordTitle = (row: RecordItem['row']): string => {
  if (row.state.current_goal) return row.state.current_goal;
  // 优先确定性的 next_action 键；缺失时按题目 id 排序取首题，不依赖对象枚举顺序。
  const questions = row.questions ?? {};
  const first = questions.next_action
    ?? Object.keys(questions).sort().map((key) => questions[key]).find((q) => q !== undefined);
  return first?.instructions || row.id;
};

function useLabelStoreState() {
  const [records, setRecords] = useState<RecordItem[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [filter, setFilter] = useState<FilterKind>(FILTER_ALL);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [syncedAt, setSyncedAt] = useState<Date | null>(null);
  const [loadError, setLoadError] = useState('');
  // 请求序号：并发 refresh 时只让最新一次的结果落盘，丢弃过期响应。
  const refreshSeq = useRef(0);

  /** 拉全量数据；保留当前选中项，无选中（或已不存在）时定位到下一条待答。返回最新列表。
   * 失败时先写入 loadError 再继续抛出，调用方可按需附加处理。 */
  const refresh = useCallback(async (): Promise<RecordItem[]> => {
    const seq = ++refreshSeq.current;
    setLoadError('');
    try {
      const [nextStats, list] = await Promise.all([getStats(), getRecords(FILTER_ALL)]);
      // 响应已过期：返回空数组让调用方跳过本轮推进，而不是把自己的陈旧 list
      // 当成最新结果交出去（调用方会据此定位选中记录）。
      if (seq !== refreshSeq.current) return [];
      setStats(nextStats);
      setRecords(list);
      setActiveId((current) => {
        if (current && list.some((item) => item.row.id === current)) return current;
        const next = list.find(needsAnswer) ?? list[0];
        return next ? next.row.id : null;
      });
      setSyncedAt(new Date());
      return list;
    } catch (cause) {
      if (seq === refreshSeq.current) {
        setLoadError(errorMessage(cause));
      }
      throw cause;
    }
  }, []);

  useEffect(() => {
    refresh().catch((cause: unknown) => {
      setLoadError(errorMessage(cause));
    });
  }, [refresh]);

  const filteredRecords = useMemo(() => {
    return records.filter((item) => {
      if (filter === FILTER_ALL) return true;
      if (filter === 'done') return isDone(item);
      if (filter === 'skipped') return Boolean(item.skipped);
      return needsAnswer(item);
    });
  }, [records, filter]);

  const currentRecord = useMemo(
    () => records.find((item) => item.row.id === activeId) ?? null,
    [records, activeId],
  );

  const formalCount = useMemo(
    () => records.filter((item) => isDone(item) && item.row.source !== DEMO_SOURCE).length,
    [records],
  );

  return {
    records,
    stats,
    filter,
    setFilter,
    activeId,
    setActiveId,
    syncedAt,
    loadError,
    refresh,
    filteredRecords,
    currentRecord,
    formalCount,
  };
}

export type LabelStore = ReturnType<typeof useLabelStoreState>;

const LabelStoreContext = createContext<LabelStore | null>(null);

export function LabelStoreProvider({ children }: { children: ReactNode }) {
  const store = useLabelStoreState();
  return <LabelStoreContext.Provider value={store}>{children}</LabelStoreContext.Provider>;
}

export function useLabelStore(): LabelStore {
  const store = useContext(LabelStoreContext);
  if (!store) throw new Error('useLabelStore 必须在 LabelStoreProvider 内使用');
  return store;
}
