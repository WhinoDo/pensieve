/**
 * 跨浏览器 / WKWebView 安全剪贴板复制：
 * - 优先使用 Clipboard API（同步手势在 pensieve://app 下可直通）；
 * - 异步回调或权限受限时回退至离屏只读 textarea + execCommand('copy')；
 * - 始终返回真实布尔结果，杜绝假成功提示。
 */
export async function copyTextSafe(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 权限策略或非同步手势被拦截时继续走回退路径
    }
  }
  if (typeof document === 'undefined' || !document.body) return false;
  const previousActive = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.top = '-9999px';
  textarea.style.left = '-9999px';
  textarea.style.opacity = '0';
  textarea.style.pointerEvents = 'none';
  document.body.appendChild(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    textarea.remove();
    if (previousActive && previousActive.isConnected) {
      previousActive.focus({ preventScroll: true });
    }
  }
}
