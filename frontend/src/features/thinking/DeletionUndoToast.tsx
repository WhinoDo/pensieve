import { useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { isImeKeyEvent, isPrimaryModifierKey } from '../../ui/ime';

export interface DeletionUndoState {
  token: number;
  label: string;
  count: number;
}

const AUTO_DISMISS_MS = 8000;

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

function shortLabel(label: string): string {
  const chars = Array.from(label.replace(/\s+/g, ' ').trim());
  return chars.length > 14 ? `${chars.slice(0, 14).join('')}…` : chars.join('');
}

/**
 * 删卡后的撤销提示：所有删除入口（× / 删除键 / 轮盘）共用。
 * 8 秒后自动消失，鼠标悬停或键盘聚焦时暂停计时；
 * 焦点不在输入框时 ⌘Z / Ctrl+Z 也可撤销（输入框内保留原生撤销栈）。
 */
export function DeletionUndoToast({
  undo,
  onUndo,
  onDismiss,
  reducedMotion,
}: {
  undo: DeletionUndoState | null;
  onUndo: (token: number) => void;
  onDismiss: (token: number) => void;
  reducedMotion: boolean;
}) {
  const [paused, setPaused] = useState(false);
  const onUndoRef = useRef(onUndo);
  const onDismissRef = useRef(onDismiss);
  onUndoRef.current = onUndo;
  onDismissRef.current = onDismiss;
  const token = undo?.token ?? null;

  useEffect(() => {
    if (token === null || paused) return;
    const timer = window.setTimeout(() => onDismissRef.current(token), AUTO_DISMISS_MS);
    return () => window.clearTimeout(timer);
  }, [token, paused]);

  useEffect(() => {
    setPaused(false);
  }, [token]);

  useEffect(() => {
    if (token === null) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isImeKeyEvent(event) || event.repeat || event.shiftKey) return;
      if (!isPrimaryModifierKey(event) || event.key.toLowerCase() !== 'z') return;
      if (isEditableTarget(event.target)) return;
      event.preventDefault();
      onUndoRef.current(token);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [token]);

  return (
    <div className="tg-undo-toast-slot" aria-live="polite">
      <AnimatePresence>
        {undo ? (
          <motion.div
            key={undo.token}
            className="tg-undo-toast"
            role="status"
            initial={reducedMotion ? false : { opacity: 0, y: -6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0, transition: { duration: 0 } } : { opacity: 0, y: -6 }}
            transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
            onMouseEnter={() => setPaused(true)}
            onMouseLeave={() => setPaused(false)}
            onFocus={() => setPaused(true)}
            onBlur={() => setPaused(false)}
          >
            <span className="tg-undo-toast-text">
              已删除「{shortLabel(undo.label)}」{undo.count > 1 ? `等 ${undo.count} 张卡片` : ''}
            </span>
            <button
              type="button"
              className="tg-undo-toast-action"
              aria-keyshortcuts="Meta+Z Control+Z"
              onClick={() => onUndo(undo.token)}
            >
              撤销
            </button>
            <button
              type="button"
              className="tg-undo-toast-close"
              aria-label="关闭撤销提示"
              onClick={() => onDismiss(undo.token)}
            >
              ×
            </button>
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
}
