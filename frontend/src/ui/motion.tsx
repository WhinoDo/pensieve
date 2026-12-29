import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode, type RefObject } from 'react';
import { useLocation } from 'react-router-dom';
import { acquireBodyScrollLock } from './bodyScrollLock';
import { useEscapeLayer } from './escapeLayer';
import { captureActiveTriggerElement, restoreFocusTarget } from './focusTrap';
import { getResolvedIconTone, subscribeIconPreference, type ResolvedIconTone } from './iconPreference';
import { playUiSound } from './sound';

export const EASE_OUT_EXPO = [0.22, 1, 0.36, 1] as const;

/** 胶囊滑块专用缓入缓出曲线：柔和起步、中段顺滑滑行、温柔收尾，零弹簧过冲。 */
export const PILL_EASE_IN_OUT = [0.6, 0, 0.4, 1] as const;

export const PILL_SLIDE_TRANSITION = {
  duration: 0.26,
  ease: PILL_EASE_IN_OUT,
} as const;

export const PILL_SPRING = {
  type: 'spring' as const,
  stiffness: 440,
  damping: 34,
  mass: 0.9,
};

export interface CapsuleThumbGeometry {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface CapsuleThumbState {
  geometry: CapsuleThumbGeometry | null;
  animate: boolean;
}

function sameCapsuleGeometry(
  a: CapsuleThumbGeometry | null,
  b: CapsuleThumbGeometry | null,
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    Math.abs(a.x - b.x) < 0.25 &&
    Math.abs(a.y - b.y) < 0.25 &&
    Math.abs(a.width - b.width) < 0.25 &&
    Math.abs(a.height - b.height) < 0.25
  );
}

function measureCapsuleThumb(
  trackEl: HTMLElement,
  activeEl: HTMLElement,
): CapsuleThumbGeometry | null {
  const offsetW = trackEl.offsetWidth;
  const offsetH = trackEl.offsetHeight;
  if (
    offsetW <= 0 ||
    offsetH <= 0 ||
    activeEl.offsetWidth <= 0 ||
    activeEl.offsetHeight <= 0
  ) {
    return null;
  }
  const trackRect = trackEl.getBoundingClientRect();
  const btnRect = activeEl.getBoundingClientRect();
  const scaleX = trackRect.width / offsetW;
  const scaleY = trackRect.height / offsetH;
  if (Math.abs(scaleX) < 0.05 || Math.abs(scaleY) < 0.05) {
    return {
      x: activeEl.offsetLeft,
      y: activeEl.offsetTop,
      width: activeEl.offsetWidth,
      height: activeEl.offsetHeight,
    };
  }
  const style = getComputedStyle(trackEl);
  const borderLeft = parseFloat(style.borderLeftWidth) || 0;
  const borderTop = parseFloat(style.borderTopWidth) || 0;
  return {
    x: (btnRect.left - trackRect.left) / scaleX - borderLeft,
    y: (btnRect.top - trackRect.top) / scaleY - borderTop,
    width: btnRect.width / scaleX,
    height: btnRect.height / scaleY,
  };
}

/**
 * 容器局部坐标系下的胶囊滑块测量 Hook：
 * - 严格按轨道内部局部几何定位，面板拖拽、停靠位移或顶栏遥测宽度变化时滑块不跨屏飞移；
 * - 首次挂载、显隐恢复与窗口缩放走零时长贴合，仅在激活项切换时触发缓入缓出滑移。
 */
export function useSlidingCapsule<T extends string | null>(activeKey: T) {
  const [trackEl, setTrackEl] = useState<HTMLDivElement | null>(null);
  const itemRefs = useRef<Map<string, HTMLElement>>(new Map());
  const prevKeyRef = useRef<T | undefined>(undefined);
  const hasMeasuredRef = useRef(false);
  const [thumb, setThumb] = useState<CapsuleThumbState>({
    geometry: null,
    animate: false,
  });

  const setItemRef = useCallback((key: string, el: HTMLElement | null) => {
    if (el) {
      itemRefs.current.set(key, el);
    } else {
      itemRefs.current.delete(key);
    }
  }, []);

  const syncMeasure = useCallback(
    (allowAnimate: boolean) => {
      if (!trackEl || activeKey === null) {
        hasMeasuredRef.current = false;
        setThumb((prev) =>
          prev.geometry === null && !prev.animate
            ? prev
            : { geometry: null, animate: false },
        );
        return;
      }
      const activeEl = itemRefs.current.get(activeKey);
      if (!activeEl) {
        hasMeasuredRef.current = false;
        setThumb((prev) =>
          prev.geometry === null && !prev.animate
            ? prev
            : { geometry: null, animate: false },
        );
        return;
      }
      const next = measureCapsuleThumb(trackEl, activeEl);
      if (!next) {
        hasMeasuredRef.current = false;
        setThumb((prev) =>
          prev.geometry === null && !prev.animate
            ? prev
            : { geometry: null, animate: false },
        );
        return;
      }
      const shouldAnimate = allowAnimate && hasMeasuredRef.current;
      hasMeasuredRef.current = true;
      setThumb((prev) => {
        if (sameCapsuleGeometry(prev.geometry, next)) {
          return prev;
        }
        return { geometry: next, animate: shouldAnimate };
      });
    },
    [trackEl, activeKey],
  );

  useLayoutEffect(() => {
    const keyChanged =
      prevKeyRef.current !== undefined && prevKeyRef.current !== activeKey;
    prevKeyRef.current = activeKey;
    syncMeasure(keyChanged);
  }, [activeKey, syncMeasure]);

  useEffect(() => {
    if (!trackEl) return;
    let rafId: number | null = null;
    const scheduleResync = () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = null;
        syncMeasure(false);
      });
    };

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(scheduleResync);
      ro.observe(trackEl);
      for (const el of itemRefs.current.values()) {
        ro.observe(el);
      }
    }

    let cancelled = false;
    if (typeof document !== 'undefined' && document.fonts?.ready) {
      void document.fonts.ready.then(() => {
        if (!cancelled) syncMeasure(false);
      });
    }

    return () => {
      cancelled = true;
      if (rafId !== null) cancelAnimationFrame(rafId);
      ro?.disconnect();
    };
  }, [trackEl, activeKey, syncMeasure]);

  return {
    trackRef: setTrackEl,
    setItemRef,
    geometry: thumb.geometry,
    animate: thumb.animate,
    ready: thumb.geometry !== null,
  };
}

/** 共享胶囊滑块指示器（Motion v12 驱动，严格遵循 prefers-reduced-motion）。 */
export function SlidingCapsuleThumb({
  geometry,
  animate,
  reducedMotion,
  className,
}: {
  geometry: CapsuleThumbGeometry | null;
  animate: boolean;
  reducedMotion?: boolean;
  className: string;
}) {
  const systemReduced = useReducedMotion();
  const isReduced = Boolean(reducedMotion || systemReduced);
  if (!geometry) return null;
  return (
    <motion.span
      aria-hidden="true"
      className={className}
      initial={false}
      animate={{
        x: geometry.x,
        y: geometry.y,
        width: geometry.width,
        height: geometry.height,
      }}
      transition={isReduced || !animate ? { duration: 0 } : PILL_SLIDE_TRANSITION}
    />
  );
}

const BRAND_MARK_PALETTES: Record<
  ResolvedIconTone,
  {
    bg0: string;
    bg1: string;
    bg2: string;
    crown: string;
    crownOpacity: number;
    basin: string;
    liquid: string;
    trunk: string;
    tealBranch: string;
    nodeIvory: string;
    nodeTeal: string;
    nodeApex: string;
  }
> = {
  dark: {
    bg0: '#282E2C',
    bg1: '#191E1D',
    bg2: '#101413',
    crown: '#F59E0B',
    crownOpacity: 0.16,
    basin: '#ECEAE2',
    liquid: '#2DD4BF',
    trunk: '#F6F5EF',
    tealBranch: '#38E8D5',
    nodeIvory: '#FAF9F5',
    nodeTeal: '#4EEADB',
    nodeApex: '#FBBF24',
  },
  light: {
    bg0: '#FDFBF6',
    bg1: '#F4EFE3',
    bg2: '#E7E0CE',
    crown: '#D97706',
    crownOpacity: 0.1,
    basin: '#232A28',
    liquid: '#0D9488',
    trunk: '#1D2321',
    tealBranch: '#0D9488',
    nodeIvory: '#1D2321',
    nodeTeal: '#0D9488',
    nodeApex: '#D97706',
  },
};

export function BrandMark({
  size = 26,
  tone,
}: {
  size?: number;
  tone?: ResolvedIconTone;
}) {
  const storeTone = useSyncExternalStore<ResolvedIconTone>(
    subscribeIconPreference,
    getResolvedIconTone,
    () => 'dark',
  );
  const resolvedTone: ResolvedIconTone = tone ?? storeTone;
  const p = BRAND_MARK_PALETTES[resolvedTone];
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const bgId = `ps-bm-bg-${uid}`;
  const crownId = `ps-bm-cr-${uid}`;
  const rbrId = `ps-bm-rb-${uid}`;
  return (
    <span
      className="ps-brand-mark"
      data-tone={resolvedTone}
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <svg viewBox="0 0 32 32" fill="none">
        <defs>
          <linearGradient id={bgId} x1="14%" y1="8%" x2="86%" y2="94%">
            <stop offset="0%" stopColor={p.bg0} />
            <stop offset="54%" stopColor={p.bg1} />
            <stop offset="100%" stopColor={p.bg2} />
          </linearGradient>
          <radialGradient id={crownId} cx="45%" cy="22%" r="38%">
            <stop offset="0%" stopColor={p.crown} stopOpacity={p.crownOpacity} />
            <stop offset="100%" stopColor={p.bg0} stopOpacity="0" />
          </radialGradient>
          <linearGradient id={rbrId} x1="16" y1="16.7" x2="21.89" y2="7.86" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor={p.trunk} />
            <stop offset="11%" stopColor={p.trunk} />
            <stop offset="36%" stopColor={p.tealBranch} />
            <stop offset="100%" stopColor={p.tealBranch} />
          </linearGradient>
        </defs>
        <rect width="32" height="32" rx="7.5" fill={`url(#${bgId})`} />
        <rect width="32" height="32" rx="7.5" fill={`url(#${crownId})`} />
        <path
          d="M5.89 23.44C8.56 24.84 12.21 25.54 16 25.54C19.79 25.54 23.44 24.84 26.11 23.44C26.78 23.09 27.3 23.75 26.84 24.39C24.42 27.44 20.49 28.35 16 28.35C11.51 28.35 7.58 27.44 5.16 24.39C4.7 23.75 5.22 23.09 5.89 23.44Z"
          fill={p.basin}
        />
        <path
          d="M9.54 22.04C11.51 22.62 13.75 22.85 16 22.85C18.25 22.85 20.49 22.62 22.46 22.04C22.91 21.89 23.16 22.37 22.74 22.65C20.63 23.55 18.39 23.86 16 23.86C13.61 23.86 11.37 23.55 9.26 22.65C8.84 22.37 9.09 21.89 9.54 22.04Z"
          fill={p.liquid}
        />
        <path
          d="M18.95 13.92C21.33 14.11 23.58 13.54 25.26 11.93"
          stroke={p.tealBranch}
          strokeWidth="1.1"
          strokeLinecap="round"
        />
        <path
          d="M16.21 16.63C17.4 15.3 18.95 13.96 20.49 12.56Q21.75 11.37 21.75 9.54L21.75 7.44"
          stroke={`url(#${rbrId})`}
          strokeWidth="1.42"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <path
          d="M15.79 18.46C14.6 17.33 12.77 16.35 9.82 14.6Q7.72 13.33 7.72 11.37L7.72 10.11"
          stroke={p.trunk}
          strokeWidth="1.39"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <path
          d="M15.16 16L14.87 20.56C14.84 20.91 15.12 21.08 16 21.08C16.88 21.08 17.16 20.91 17.13 20.56L16.84 16Z"
          fill={p.trunk}
        />
        <path
          d="M16 16.84L16 14.6C16 12.63 14.04 11.51 14.04 9.26L14.04 5.75"
          stroke={p.trunk}
          strokeWidth="1.68"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <circle cx="7.72" cy="10.11" r="1.61" fill={p.nodeIvory} />
        <circle cx="21.75" cy="7.44" r="1.71" fill={p.nodeTeal} />
        <circle cx="25.26" cy="11.93" r="1.29" fill={p.nodeTeal} />
        <circle cx="14.04" cy="5.75" r="2.1" fill={p.nodeApex} />
      </svg>
    </span>
  );
}

/** 主舞台切换过渡：保持侧栏与顶栏稳定，仅对主内容区做短促微位移淡入。 */
export function StageTransition({
  stageKey,
  className,
  children,
}: {
  stageKey: string;
  className?: string;
  children: ReactNode;
}) {
  const reduced = useReducedMotion();
  return (
    <motion.div
      key={stageKey}
      className={className ? `ps-stage ${className}` : 'ps-stage'}
      initial={reduced ? false : { opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      transition={reduced ? { duration: 0 } : { duration: 0.16, ease: EASE_OUT_EXPO }}
    >
      {children}
    </motion.div>
  );
}

export interface SegmentedOption<T extends string> {
  value: T;
  label: string;
  count?: number;
  disabled?: boolean;
  title?: string;
}

/** 共享胶囊滑块（容器局部缓入缓出滑移，与思考图谱顶栏滑块同源）。 */
export function SegmentedPill<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  size = 'md',
  disabled = false,
  className = '',
  asTabs = false,
  reducedMotion,
}: {
  options: readonly SegmentedOption<T>[];
  value: T;
  onChange: (next: T) => void;
  ariaLabel: string;
  layoutId?: string;
  size?: 'sm' | 'md';
  disabled?: boolean;
  className?: string;
  asTabs?: boolean;
  reducedMotion?: boolean;
}) {
  const capsule = useSlidingCapsule(value);

  return (
    <div
      ref={capsule.trackRef}
      className={`ps-segmented ps-segmented--${size}${className ? ` ${className}` : ''}`}
      role={asTabs ? 'tablist' : 'group'}
      aria-label={ariaLabel}
      data-slider-ready={capsule.ready ? 'true' : 'false'}
    >
      <SlidingCapsuleThumb
        geometry={capsule.geometry}
        animate={capsule.animate}
        reducedMotion={reducedMotion}
        className="ps-segmented-indicator"
      />
      {options.map((opt) => {
        const active = opt.value === value;
        const isDisabled = disabled || Boolean(opt.disabled);
        return (
          <button
            key={opt.value}
            ref={(el) => capsule.setItemRef(opt.value, el)}
            type="button"
            role={asTabs ? 'tab' : undefined}
            aria-selected={asTabs ? active : undefined}
            aria-pressed={asTabs ? undefined : active}
            disabled={isDisabled}
            title={opt.title}
            className={`ps-segmented-btn${active ? ' is-active' : ''}`}
            onClick={() => {
              if (!active && !isDisabled) {
                playUiSound('pill');
                onChange(opt.value);
              }
            }}
          >
            <span className="ps-segmented-label">
              {opt.label}
              {typeof opt.count === 'number' && opt.count > 0 ? (
                <span className="ps-segmented-count">{opt.count}</span>
              ) : null}
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** 与思考图谱 ReferenceReaderDrawer 同构的右侧滑入抽屉（支持 Escape 关闭、路由离开自动收起与焦点归还）。 */
export function SideDrawer({
  open,
  title,
  subtitle,
  onClose,
  width = 480,
  returnFocusRef,
  headerActions,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  width?: number;
  returnFocusRef?: RefObject<HTMLElement | null>;
  headerActions?: ReactNode;
  children: ReactNode;
}) {
  const reduced = useReducedMotion();
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const { pathname } = useLocation();
  const openedPathRef = useRef<string | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) {
      openedPathRef.current = null;
      return;
    }
    if (openedPathRef.current === null) {
      openedPathRef.current = pathname;
      previousFocusRef.current = returnFocusRef?.current ?? captureActiveTriggerElement();
      const raf = requestAnimationFrame(() => closeButtonRef.current?.focus());
      return () => cancelAnimationFrame(raf);
    } else if (openedPathRef.current !== pathname) {
      openedPathRef.current = null;
      closeRef.current();
    }
  }, [open, pathname, returnFocusRef]);

  useEscapeLayer(open, () => closeRef.current());

  useEffect(() => {
    if (!open) return;
    return acquireBodyScrollLock();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    return () => {
      restoreFocusTarget(returnFocusRef?.current, previousFocusRef.current);
    };
  }, [open, returnFocusRef]);

  return (
    <AnimatePresence>
      {open ? (
        <motion.div
          className="ps-drawer-backdrop"
          initial={reduced ? { opacity: 1 } : { opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={reduced ? { opacity: 0 } : { opacity: 0 }}
          transition={reduced ? { duration: 0 } : { duration: 0.16 }}
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) onClose();
          }}
        >
          <motion.aside
            role="dialog"
            aria-modal="true"
            aria-label={title}
            className="ps-drawer-panel"
            style={{ width: `min(${width}px, calc(100vw - 24px))` }}
            initial={reduced ? false : { x: 24, opacity: 0 }}
            animate={{ x: 0, opacity: 1 }}
            exit={reduced ? { opacity: 0 } : { x: 20, opacity: 0 }}
            transition={reduced ? { duration: 0 } : { duration: 0.18, ease: EASE_OUT_EXPO }}
          >
            <header className="ps-drawer-header">
              <div className="ps-drawer-heading">
                <h2>{title}</h2>
                {subtitle ? <p className="ps-drawer-subtitle">{subtitle}</p> : null}
              </div>
              <div className="ps-drawer-header-actions">
                {headerActions}
                <button
                  ref={closeButtonRef}
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  aria-label="关闭对话框"
                  onClick={onClose}
                >
                  关闭
                </button>
              </div>
            </header>
            <div className="ps-drawer-body">{children}</div>
          </motion.aside>
        </motion.div>
      ) : null}
    </AnimatePresence>
  );
}

/** 轻量模态确认框：基于原生 dialog，自带焦点捕获与 Esc 关闭，并附带平滑出现过渡。 */
export function ConfirmDialog({
  open,
  title,
  onClose,
  children,
}: {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const { pathname } = useLocation();
  const openedPathRef = useRef<string | null>(null);

  useEffect(() => {
    const element = ref.current;
    if (!open) {
      openedPathRef.current = null;
      if (element?.open) element.close();
      return;
    }
    if (openedPathRef.current !== null && openedPathRef.current !== pathname) {
      openedPathRef.current = null;
      if (element?.open) element.close();
      closeRef.current();
      return;
    }
    openedPathRef.current = pathname;
    const previous = document.activeElement;
    if (element && !element.open) {
      element.showModal();
      // React 的 autoFocus 在 <dialog> 尚未 open 时提交会被浏览器忽略，showModal() 默认会落到顶栏「关闭」按钮；
      // 打开后显式聚焦主体操作区的首个安全按钮（或带 data-autofocus 的元素），让所有确认框的默认安全焦点真正生效。
      const preferred =
        element.querySelector<HTMLElement>('[data-autofocus], [autofocus]') ??
        element.querySelector<HTMLElement>(
          '.ps-modal-actions button:not(:disabled), .ps-modal-body button:not(:disabled)',
        );
      preferred?.focus();
    }
    return () => {
      if (element?.open) element.close();
      if (
        previous instanceof HTMLElement &&
        previous.isConnected &&
        previous.getClientRects().length > 0 &&
        !previous.closest('[hidden]') &&
        getComputedStyle(previous).visibility !== 'hidden'
      ) {
        previous.focus();
      }
    };
  }, [open, pathname]);

  if (!open) return null;

  return (
    <dialog
      ref={ref}
      className="ps-modal"
      aria-label={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="ps-modal-head">
        <h2>{title}</h2>
        <button type="button" className="ps-btn ps-btn--ghost ps-btn--sm" aria-label="关闭对话框" onClick={onClose}>
          关闭
        </button>
      </div>
      <div className="ps-modal-body">{children}</div>
    </dialog>
  );
}
