import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { useEffect, useId, useRef, type ReactNode } from 'react';
import { useLocation } from 'react-router-dom';
import { useEscapeLayer } from './escapeLayer';
import { playUiSound } from './sound';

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
              if (!active && !isDisabled) {
                playUiSound('pill');
                onChange(opt.value);
              }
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

  useEscapeLayer(open, () => closeRef.current());

  useEffect(() => {
    if (!open) return;
    return () => {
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
