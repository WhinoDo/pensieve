import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';

/** Toast 展示时长（毫秒）。 */
const TOAST_DURATION_MS = 2600;

interface ToastState {
  show: (message: string) => void;
}

const ToastContext = createContext<ToastState | null>(null);

export function useToast(): ToastState {
  const context = useContext(ToastContext);
  if (!context) throw new Error('useToast 必须在 ToastProvider 内使用');
  return context;
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [message, setMessage] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const show = useCallback((next: string) => {
    setMessage(next);
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => setMessage(null), TOAST_DURATION_MS);
  }, []);

  // 卸载时清理未触发的定时器，避免卸载后仍回调 setState。
  useEffect(() => {
    return () => {
      if (timer.current) clearTimeout(timer.current);
    };
  }, []);

  // 稳定的 context 值：message 变化不会让所有 useToast 消费者跟着重渲染。
  const toastValue = useMemo(() => ({ show }), [show]);

  return (
    <ToastContext.Provider value={toastValue}>
      {children}
      <div id="toast" className={`toast ${message ? '' : 'hidden'}`} role="status">
        {message}
      </div>
    </ToastContext.Provider>
  );
}
