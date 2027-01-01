/**
 * macOS WKWebView 中文/日文输入法（IME）保护与平台主修饰键判定：
 * - WKWebView 在中文选词回车时可能先触发 compositionend，再紧随触发 Enter keydown；
 *   除检查 isComposing 与 keyCode === 229 外，增加 40ms 组合结束宽限窗避免误提交。
 * - macOS 下平台主修饰键严格限定 ⌘（metaKey && !ctrlKey），保留原生 Ctrl+F/B/K/N 光标移动。
 */
export const IME_POST_COMPOSITION_GRACE_MS = 40;

export interface ImeKeyEventLike {
  isComposing?: boolean;
  keyCode?: number;
  nativeEvent?: {
    isComposing?: boolean;
    keyCode?: number;
  };
}

export interface ImeCompositionState {
  composing?: boolean;
  lastCompositionEndAt?: number;
  now?: number;
}

export function isImeKeyEvent(
  event: ImeKeyEventLike,
  state?: ImeCompositionState,
): boolean {
  if (event.isComposing || event.nativeEvent?.isComposing) return true;
  if (event.keyCode === 229 || event.nativeEvent?.keyCode === 229) return true;
  if (state?.composing) return true;
  if (typeof state?.lastCompositionEndAt === 'number' && state.lastCompositionEndAt > 0) {
    const now = state.now ?? (typeof performance !== 'undefined' ? performance.now() : Date.now());
    if (now - state.lastCompositionEndAt < IME_POST_COMPOSITION_GRACE_MS) {
      return true;
    }
  }
  return false;
}

export function readImeTimestamp(): number {
  return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

export function detectPlatformKind(): 'mac' | 'windows' | 'other' {
  if (typeof navigator === 'undefined') return 'other';
  const raw = navigator.platform || navigator.userAgent || '';
  if (/mac/i.test(raw)) return 'mac';
  if (/win/i.test(raw)) return 'windows';
  return 'other';
}

export function isPrimaryModifierKey(
  event: { metaKey: boolean; ctrlKey: boolean; altKey: boolean },
  platform: 'mac' | 'windows' | 'other' = detectPlatformKind(),
): boolean {
  if (event.altKey) return false;
  return platform === 'mac'
    ? event.metaKey && !event.ctrlKey
    : event.ctrlKey && !event.metaKey;
}
