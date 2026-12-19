import { useEffect, useRef } from 'react';

/**
 * 全局 Esc 层级栈：每个可被 Esc 关闭的浮层（抽屉、弹窗、浮层、时间轴预演……）打开时入栈，
 * 一次 Esc 只关闭最上层，避免多个 window 监听器同时触发、一键关掉好几层。
 *
 * 统一保护规则：
 * - 输入法组字中（isComposing / keyCode 229）不处理：中文输入法里按 Esc 是取消候选词，不是关闭浮层；
 * - 已被元素自身处理（defaultPrevented）不处理：输入框里的 Esc 先由输入框消费；
 * - 焦点位于原生模态 <dialog> 内不处理：交给 dialog 自己的 cancel 事件，避免连带关闭底层浮层。
 */
interface EscapeLayer {
  id: number;
  onEscape: () => void;
}

const layers: EscapeLayer[] = [];
let nextLayerId = 0;
let listening = false;

function handleKeyDown(event: KeyboardEvent): void {
  if (event.key !== 'Escape') return;
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  const target = event.target;
  if (target instanceof Element && target.closest('dialog[open]')) return;
  const top = layers[layers.length - 1];
  if (!top) return;
  event.preventDefault();
  top.onEscape();
}

function ensureListening(): void {
  if (listening) return;
  window.addEventListener('keydown', handleKeyDown);
  listening = true;
}

function stopListeningIfIdle(): void {
  if (!listening || layers.length > 0) return;
  window.removeEventListener('keydown', handleKeyDown);
  listening = false;
}

export function hasActiveEscapeLayer(): boolean {
  return layers.length > 0;
}

/** 浮层处于打开状态（active）时登记为一个 Esc 层；后打开的层优先响应。 */
export function useEscapeLayer(active: boolean, onEscape: () => void): void {
  const handlerRef = useRef(onEscape);
  handlerRef.current = onEscape;

  useEffect(() => {
    if (!active) return;
    nextLayerId += 1;
    const layer: EscapeLayer = { id: nextLayerId, onEscape: () => handlerRef.current() };
    layers.push(layer);
    ensureListening();
    return () => {
      const index = layers.findIndex((item) => item.id === layer.id);
      if (index >= 0) layers.splice(index, 1);
      stopListeningIfIdle();
    };
  }, [active]);
}
