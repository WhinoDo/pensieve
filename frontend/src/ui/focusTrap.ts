/**
 * 对话框键盘焦点陷阱工具：严格把 Tab / Shift+Tab 锁定在模态容器内部循环。
 */
export const FOCUSABLE_DIALOG_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function resolveFocusTrapTarget<T>(
  focusables: readonly T[],
  active: unknown,
  shiftKey: boolean,
  container: T,
): T | null {
  if (focusables.length === 0) {
    return container;
  }
  const first = focusables[0]!;
  const last = focusables[focusables.length - 1]!;
  const index = focusables.indexOf(active as T);

  if (index === -1) {
    return shiftKey ? last : first;
  }
  if (shiftKey && index === 0) {
    return last;
  }
  if (!shiftKey && index === focusables.length - 1) {
    return first;
  }
  return null;
}

export function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const candidates = container.querySelectorAll<HTMLElement>(FOCUSABLE_DIALOG_SELECTOR);
  const visible: HTMLElement[] = [];
  for (const el of candidates) {
    if (el.getAttribute('aria-hidden') === 'true') continue;
    if (el.closest('[hidden]')) continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (el.getClientRects().length === 0) continue;
    visible.push(el);
  }
  return visible;
}

export interface FocusCandidateLike {
  tagName?: string;
  isConnected?: boolean;
  closest?: (selector: string) => unknown;
  getClientRects?: () => ArrayLike<unknown>;
}

export interface FocusPickEnvironment {
  body?: unknown;
  documentElement?: unknown;
  getComputedStyle?: (el: FocusCandidateLike) => { display?: string; visibility?: string };
}

function isCandidateRestorable(
  el: FocusCandidateLike | null | undefined,
  env: FocusPickEnvironment,
): el is FocusCandidateLike {
  if (!el || !el.isConnected) return false;
  if (el === env.body || el === env.documentElement) return false;
  const tag = el.tagName?.toUpperCase();
  if (tag === 'BODY' || tag === 'HTML') return false;
  if (typeof el.closest === 'function' && el.closest('[hidden]')) return false;
  if (typeof el.getClientRects === 'function' && el.getClientRects().length === 0) return false;
  if (typeof env.getComputedStyle === 'function') {
    const style = env.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
  }
  return true;
}

/**
 * 筛选可安全归还键盘焦点的触发元素：跳过 BODY/HTML、断链、[hidden]、display:none、visibility:hidden 或零尺寸节点。
 */
export function pickRestorableFocusTarget<T extends FocusCandidateLike>(
  primary: T | null | undefined,
  fallback: T | null | undefined,
  env: FocusPickEnvironment = {},
): T | null {
  if (isCandidateRestorable(primary, env)) return primary;
  if (isCandidateRestorable(fallback, env)) return fallback;
  return null;
}

export function captureActiveTriggerElement(): HTMLElement | null {
  if (typeof document === 'undefined') return null;
  const active = document.activeElement;
  if (!(active instanceof HTMLElement)) return null;
  if (active === document.body || active === document.documentElement) return null;
  return active;
}

export function restoreFocusTarget(
  primary: HTMLElement | null | undefined,
  fallback?: HTMLElement | null | undefined,
): boolean {
  if (typeof document === 'undefined') return false;
  const target = pickRestorableFocusTarget(primary, fallback ?? null, {
    body: document.body,
    documentElement: document.documentElement,
    getComputedStyle: (el) => window.getComputedStyle(el as Element),
  });
  if (!target) return false;
  target.focus({ preventScroll: true });
  return true;
}

export const RIGHT_RAIL_EDGE_PX = 16;
export const RIGHT_RAIL_GAP_PX = 16;
export const RIGHT_RAIL_QA_WIDTH_PX = 368;
export const RIGHT_RAIL_READER_MIN_PX = 340;
export const RIGHT_RAIL_READER_MAX_PX = 440;
export const RIGHT_RAIL_READER_RATIO = 0.38;

/**
 * 计算右侧助手轨道（文献阅读器 / 卡片提问 / AI 导读）为底置写作舱与安全视口预留的右缘像素。
 */
export function resolveRightRailReservePx(params: {
  hasReader: boolean;
  stageWidth: number;
  measuredRailWidth?: number | null;
}): number {
  const { hasReader, stageWidth, measuredRailWidth } = params;
  const edgeAndGap = RIGHT_RAIL_EDGE_PX + RIGHT_RAIL_GAP_PX;
  if (
    typeof measuredRailWidth === 'number' &&
    Number.isFinite(measuredRailWidth) &&
    measuredRailWidth > 0
  ) {
    return Math.round(measuredRailWidth + edgeAndGap);
  }
  const baseWidth = hasReader
    ? Math.min(
        RIGHT_RAIL_READER_MAX_PX,
        Math.max(RIGHT_RAIL_READER_MIN_PX, Math.round(stageWidth * RIGHT_RAIL_READER_RATIO)),
      )
    : RIGHT_RAIL_QA_WIDTH_PX;
  const cappedWidth = Math.min(
    baseWidth,
    Math.max(0, Math.round(stageWidth - RIGHT_RAIL_EDGE_PX * 2)),
  );
  return cappedWidth + edgeAndGap;
}
