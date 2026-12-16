import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import { useLocation } from 'react-router-dom';

export const messageOf = (error: unknown) => error instanceof Error ? error.message : '操作失败，请重试。';
export function formatTime(value: string | null): string {
  if (!value) return '未提供';
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN', { hour12: false }) : '未提供';
}
export function usePendingGuard(pending: boolean) {
  useEffect(() => {
    if (!pending) return;
    const beforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', beforeUnload);
    return () => window.removeEventListener('beforeunload', beforeUnload);
  }, [pending]);
}

/** Native modal provides focus containment, Escape, and return focus without a custom focus manager. */
export function ImportDialog({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  const { pathname } = useLocation();
  useEffect(() => {
    const element = ref.current;
    // A keep-alive ancestor's `hidden` does not remove a native dialog from the top layer.
    // Close it on navigation so another workspace never remains inert behind this page.
    if (pathname !== '/inbox') {
      element?.close();
      close.current();
      return;
    }
    const previous = document.activeElement;
    element?.showModal();
    return () => {
      element?.close();
      if (previous instanceof HTMLElement && previous.isConnected && previous.getClientRects().length &&
          !previous.closest('[hidden]') && getComputedStyle(previous).visibility !== 'hidden') previous.focus();
    };
  }, [pathname]);
  return <dialog ref={ref} className="inbox-dialog" aria-label={title} onCancel={event => { event.preventDefault(); onClose(); }}>
    <div className="inbox-dialog-heading"><h2>{title}</h2><button type="button" aria-label="关闭对话框" onClick={onClose}>关闭</button></div>
    {children}
  </dialog>;
}
