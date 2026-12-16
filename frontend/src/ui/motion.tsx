import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { useEffect, useId, useRef, type ReactNode } from 'react';
import { useLocation } from 'react-router-dom';

export const EASE_OUT_EXPO = [0.22, 1, 0.36, 1] as const;

export const PILL_SPRING = {
  type: 'spring' as const,
  stiffness: 440,
  damping: 34,
  mass: 0.9,
};

export function BrandMark({ size = 26 }: { size?: number }) {
  return (
    <span
      className="ps-brand-mark"
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
        <circle cx="12" cy="12" r="8.5" opacity="0.34" />
        <path d="M7.5 13.2c1.4-2.1 3.2-3.2 4.5-3.2s3.1 1.1 4.5 3.2" />
        <path d="M9.4 15.6c.8-.9 1.7-1.4 2.6-1.4s1.8.5 2.6 1.4" />
        <circle cx="12" cy="8.2" r="1.25" fill="currentColor" stroke="none" />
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
}

/** 共享胶囊滑块（与思考图谱顶栏滑块同源）。 */
export function SegmentedPill<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  layoutId,
  size = 'md',
  disabled = false,
  className = '',
  asTabs = false,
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
}) {
  const fallbackId = useId();
  const pillId = layoutId ?? `ps-pill-${fallbackId}`;
  const reduced = useReducedMotion();

  return (
    <div
      className={`ps-segmented ps-segmented--${size}${className ? ` ${className}` : ''}`}
      role={asTabs ? 'tablist' : 'group'}
      aria-label={ariaLabel}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        const isDisabled = disabled || Boolean(opt.disabled);
        return (
          <button
            key={opt.value}
            type="button"
            role={asTabs ? 'tab' : undefined}
            aria-selected={asTabs ? active : undefined}
            aria-pressed={asTabs ? undefined : active}
            disabled={isDisabled}
            className={`ps-segmented-btn${active ? ' is-active' : ''}`}
            onClick={() => {
              if (!active && !isDisabled) onChange(opt.value);
            }}
          >
            {active ? (
              <motion.span
                layoutId={pillId}
                className="ps-segmented-indicator"
                transition={reduced ? { duration: 0 } : PILL_SPRING}
                aria-hidden="true"
              />
            ) : null}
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
  headerActions,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  width?: number;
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
      previousFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      requestAnimationFrame(() => closeButtonRef.current?.focus());
    } else if (openedPathRef.current !== pathname) {
      openedPathRef.current = null;
      closeRef.current();
    }
  }, [open, pathname]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeRef.current();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      const prev = previousFocusRef.current;
      if (
        prev &&
        prev.isConnected &&
        prev.getClientRects().length > 0 &&
        !prev.closest('[hidden]') &&
        getComputedStyle(prev).visibility !== 'hidden'
      ) {
        prev.focus();
      }
    };
  }, [open]);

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
    if (element && !element.open) element.showModal();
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
