import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { useLocation } from 'react-router-dom';
import { acquireBodyScrollLock } from './bodyScrollLock';
import { useEscapeLayer } from './escapeLayer';
import { captureActiveTriggerElement, restoreFocusTarget } from './focusTrap';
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

export function BrandMark({ size = 26 }: { size?: number }) {
  return (
    <span
      className="ps-brand-mark"
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
        <path d="M5 17.2C7.7 20.4 16.3 20.4 19 17.2" />
        <path d="M7.6 16.4C9.7 18.2 14.3 18.2 16.4 16.4" opacity="0.52" strokeWidth="1.35" />
        <path d="M12 14.6C11.6 12.1 8.4 11.1 6.7 9.2" />
        <path d="M12 14.6C12.4 12.1 15.6 11.1 17.3 9.2" />
        <path d="M12 14.6V6.2" />
        <circle cx="12" cy="14.6" r="1.45" fill="currentColor" stroke="none" />
        <circle cx="12" cy="6.2" r="1.65" fill="currentColor" stroke="none" />
        <circle cx="6.7" cy="9.2" r="1.35" fill="currentColor" stroke="none" />
        <circle cx="17.3" cy="9.2" r="1.35" fill="currentColor" stroke="none" />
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
