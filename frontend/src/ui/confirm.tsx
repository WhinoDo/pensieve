import { useCallback, useEffect, useRef } from 'react';

export interface ConfirmRequest {
  title: string;
  text: string;
  onOk: () => void;
}

/** 与旧栈 ui.confirmAction 等价的应用内确认弹窗（替代 window.confirm，便于自动化与样式统一）。 */
export function ConfirmDialog({
  request,
  onClose,
}: {
  request: ConfirmRequest;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const okRef = useRef<HTMLButtonElement>(null);

  // 打开时把焦点移入弹窗（仅挂载时一次，避免父组件重渲染抢回焦点）。
  useEffect(() => {
    okRef.current?.focus();
  }, []);

  // 无障碍：Escape 关闭；Tab 在弹窗内循环，避免焦点落到弹窗背后。
  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        onClose();
        return;
      }
      if (event.key !== 'Tab' || !dialogRef.current) return;
      const buttons = dialogRef.current.querySelectorAll('button');
      const first = buttons[0];
      const last = buttons[buttons.length - 1];
      if (!first || !last) return;
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  return (
    <div className="dialog-overlay" role="presentation">
      <div
        className="dialog stack"
        role="dialog"
        aria-modal="true"
        aria-label={request.title}
        ref={dialogRef}
      >
        <h2>{request.title}</h2>
        <p className="label">{request.text}</p>
        <div className="row between">
          <button type="button" onClick={onClose}>取消</button>
          <button
            type="button"
            ref={okRef}
            className="primary"
            onClick={() => {
              // 先执行动作再关闭：onOk 抛错时弹窗保留，错误不会被静默吞掉。
              request.onOk();
              onClose();
            }}
          >
            确定
          </button>
        </div>
      </div>
    </div>
  );
}

export type ConfirmLauncher = (title: string, text: string, onOk: () => void) => void;

export function useConfirm(
  setRequest: (request: ConfirmRequest | null) => void,
): ConfirmLauncher {
  // 稳定的启动器标识：调用方把它放进 useCallback 依赖时不会每次渲染都重建回调。
  return useCallback((title, text, onOk) => setRequest({ title, text, onOk }), [setRequest]);
}

export function DialogHost({
  request,
  onClose,
}: {
  request: ConfirmRequest | null;
  onClose: () => void;
}) {
  if (!request) return null;
  return <ConfirmDialog request={request} onClose={onClose} />;
}
