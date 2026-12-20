/**
 * 本地草稿的 localStorage 键构造。
 * 写入方（WritePage / JudgmentPanel）与清理方（MorePage）共用，
 * 避免键格式散落多处、改一处漏一处。
 */

/** 写作草稿键前缀（冲突副本会以 `${writingDraftKey(date)}:conflict:*` 追加）。 */
export const writingDraftKey = (date: string): string => `pensieve-writing-v2:${date}`;

/** 独立思考画板本地草稿缓存键。 */
export const writingBoardDraftKey = (boardId: string): string => `pensieve-board-v1:${boardId}`;

/** 判断整理草稿键。 */
export const judgmentDraftKey = (date: string): string => `pensieve-judgment:${date}`;

/** 最近一次编辑的思考图谱 / 思考画板路由键（仅接受 /write?board=... 或 /write?date=...）。 */
export const LAST_EDITED_THINKING_ROUTE_KEY = 'pensieve-last-thinking-route-v1';
export const LAST_EDITED_THINKING_EVENT = 'pensieve:last-thinking-route';

/** 日记在客户端被永久清除时广播，通知同日期挂载中的编辑器立即复位并阻断自动保存复活。 */
export const DIARY_PURGED_EVENT = 'pensieve:diary-purged';

export function purgeDiaryClientCache(diaryDate: string): void {
  clearLastEditedThinkingRouteIfMatches(`/write?date=${diaryDate}`);
  try {
    const draftPrefix = writingDraftKey(diaryDate);
    const judgmentKey = judgmentDraftKey(diaryDate);
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(draftPrefix) || key === judgmentKey) {
        localStorage.removeItem(key);
      }
    }
  } catch {
    // 存储受限时忽略。
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(
      new CustomEvent<{ diaryDate: string }>(DIARY_PURGED_EVENT, {
        detail: { diaryDate },
      }),
    );
  }
}

export function purgeBoardClientCache(boardId: string): void {
  clearLastEditedThinkingRouteIfMatches(`/write?board=${boardId}`);
  try {
    const prefix = writingBoardDraftKey(boardId);
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(prefix)) {
        localStorage.removeItem(key);
      }
    }
  } catch {
    // 存储受限时忽略。
  }
}

export function isValidIsoCalendarDate(value: string | null | undefined): value is string {
  if (typeof value !== 'string') return false;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return false;
  const y = Number(match[1]);
  const m = Number(match[2]);
  const d = Number(match[3]);
  const dt = new Date(Date.UTC(y, m - 1, d));
  return (
    dt.getUTCFullYear() === y &&
    dt.getUTCMonth() === m - 1 &&
    dt.getUTCDate() === d
  );
}

export function normalizeThinkingRoute(raw: string | null | undefined): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  const boardMatch = /^\/?write\?board=(board-[a-zA-Z0-9_-]{4,64})$/.exec(trimmed);
  if (boardMatch) return `/write?board=${boardMatch[1]}`;
  const dateMatch = /^\/?write\?date=(\d{4}-\d{2}-\d{2})$/.exec(trimmed);
  if (dateMatch && isValidIsoCalendarDate(dateMatch[1])) {
    return `/write?date=${dateMatch[1]}`;
  }
  return null;
}

export function readLastEditedThinkingRoute(): string | null {
  try {
    return normalizeThinkingRoute(localStorage.getItem(LAST_EDITED_THINKING_ROUTE_KEY));
  } catch {
    return null;
  }
}

export function recordLastEditedThinkingRoute(route: string): void {
  const normalized = normalizeThinkingRoute(route);
  if (!normalized) return;
  try {
    localStorage.setItem(LAST_EDITED_THINKING_ROUTE_KEY, normalized);
  } catch {
    // 隐私模式或存储受限时忽略。
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<string>(LAST_EDITED_THINKING_EVENT, { detail: normalized }));
  }
}

export function clearLastEditedThinkingRouteIfMatches(route: string): void {
  const normalized = normalizeThinkingRoute(route);
  if (!normalized) return;
  try {
    if (normalizeThinkingRoute(localStorage.getItem(LAST_EDITED_THINKING_ROUTE_KEY)) === normalized) {
      localStorage.removeItem(LAST_EDITED_THINKING_ROUTE_KEY);
    }
  } catch {
    // 忽略。
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<string | null>(LAST_EDITED_THINKING_EVENT, { detail: null }));
  }
}

/**
 * 构造从收件箱资料跳转并挂载到当前活跃思考画板或日记的完整路由（保留用户最近活跃的 board / date 上下文）。
 */
export function buildAttachDocThinkingRoute(docId: string): {
  route: string;
  isBoardTarget: boolean;
} {
  const encoded = encodeURIComponent(docId);
  const last = readLastEditedThinkingRoute();
  if (last) {
    return {
      route: `${last}&attach_doc=${encoded}`,
      isBoardTarget: last.includes('?board='),
    };
  }
  return {
    route: `/write?attach_doc=${encoded}`,
    isBoardTarget: false,
  };
}
