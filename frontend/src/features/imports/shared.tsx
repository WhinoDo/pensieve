import { useEffect } from 'react';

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
