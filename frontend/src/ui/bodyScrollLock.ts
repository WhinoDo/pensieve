export interface ScrollLockTarget {
  style: {
    overflow: string;
    paddingRight?: string;
  };
}

export interface ScrollLockRoot {
  style: {
    overflow: string;
  };
  clientWidth: number;
}

export interface BodyScrollLockEnvironment {
  body: ScrollLockTarget;
  root?: ScrollLockRoot | null;
  extraContainers?: () => Iterable<ScrollLockTarget>;
  window?: {
    innerWidth: number;
    getComputedStyle?: () => { paddingRight?: string };
  } | null;
}

export interface BodyScrollLocker {
  acquire: () => () => void;
  getActiveCount: () => number;
}

function readComputedPaddingRightPx(env: BodyScrollLockEnvironment): number {
  const raw = env.window?.getComputedStyle?.()?.paddingRight ?? env.body.style.paddingRight ?? '0';
  const parsed = Number.parseFloat(raw);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

function readScrollbarWidthPx(env: BodyScrollLockEnvironment): number {
  const innerWidth = env.window?.innerWidth;
  const clientWidth = env.root?.clientWidth;
  if (typeof innerWidth !== 'number' || typeof clientWidth !== 'number') return 0;
  if (!Number.isFinite(innerWidth) || !Number.isFinite(clientWidth)) return 0;
  return Math.max(0, Math.round(innerWidth - clientWidth));
}

/**
 * 引用计数的背景页面滚动锁：
 * - 首个叠加抽屉打开时锁定 body（及 html）滚动，并在存在经典滚动条时补偿 paddingRight 避免水平抖动；
 * - 支持多层抽屉叠加与幂等释放，仅在最后一个锁释放时恢复打开前的原始 inline 样式。
 */
export function createBodyScrollLocker(env: BodyScrollLockEnvironment): BodyScrollLocker {
  let activeCount = 0;
  let savedBodyOverflow = '';
  let savedBodyPaddingRight = '';
  let savedRootOverflow = '';
  let savedExtras: Array<{ target: ScrollLockTarget; overflow: string }> = [];
  let appliedPaddingCompensation = false;

  const acquire = (): (() => void) => {
    if (activeCount === 0) {
      savedBodyOverflow = env.body.style.overflow;
      savedBodyPaddingRight = env.body.style.paddingRight ?? '';
      savedRootOverflow = env.root?.style.overflow ?? '';
      savedExtras = [];

      const scrollbarWidth = readScrollbarWidthPx(env);
      if (scrollbarWidth > 0) {
        const basePaddingRight = readComputedPaddingRightPx(env);
        env.body.style.paddingRight = `${basePaddingRight + scrollbarWidth}px`;
        appliedPaddingCompensation = true;
      } else {
        appliedPaddingCompensation = false;
      }

      env.body.style.overflow = 'hidden';
      if (env.root) {
        env.root.style.overflow = 'hidden';
      }
      if (env.extraContainers) {
        for (const target of env.extraContainers()) {
          savedExtras.push({ target, overflow: target.style.overflow });
          target.style.overflow = 'hidden';
        }
      }
    }

    activeCount += 1;
    let released = false;

    return () => {
      if (released) return;
      released = true;
      activeCount = Math.max(0, activeCount - 1);
      if (activeCount > 0) return;

      env.body.style.overflow = savedBodyOverflow;
      if (appliedPaddingCompensation) {
        env.body.style.paddingRight = savedBodyPaddingRight;
        appliedPaddingCompensation = false;
      }
      if (env.root) {
        env.root.style.overflow = savedRootOverflow;
      }
      for (const entry of savedExtras) {
        entry.target.style.overflow = entry.overflow;
      }
      savedExtras = [];
    };
  };

  return {
    acquire,
    getActiveCount: () => activeCount,
  };
}

let browserLocker: BodyScrollLocker | null = null;

function getBrowserLocker(): BodyScrollLocker | null {
  if (typeof document === 'undefined' || !document.body) return null;
  if (!browserLocker) {
    browserLocker = createBodyScrollLocker({
      body: document.body,
      root: document.documentElement,
      extraContainers: () =>
        Array.from(document.querySelectorAll<HTMLElement>('.desktop-workspace .desktop-main')),
      window:
        typeof window === 'undefined'
          ? null
          : {
              innerWidth: window.innerWidth,
              getComputedStyle: () => window.getComputedStyle(document.body),
            },
    });
  }
  return browserLocker;
}

export function acquireBodyScrollLock(): () => void {
  const locker = getBrowserLocker();
  if (!locker) return () => {};
  return locker.acquire();
}
