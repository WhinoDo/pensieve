// 反向代理可能把同一构建挂在 /pensieve/ 子路径下；部署段集中为常量，避免散落。
const PENSIEVE_MOUNT = '/pensieve';

export interface DesktopLocationLike {
  protocol: string;
  hostname: string;
  port?: string;
}

/** 跨平台识别本地桌面端协议来源（macOS/Linux `pensieve://app`、Windows WebView2 `pensieve://localhost` / `http(s)://pensieve.localhost`）。 */
export function isLocalDesktopLocation(loc: DesktopLocationLike | null | undefined): boolean {
  if (!loc) return false;
  const protocol = loc.protocol.toLowerCase();
  const hostname = loc.hostname.toLowerCase();
  const port = loc.port ?? '';
  if (port !== '') return false;
  if (protocol === 'pensieve:') {
    return hostname === 'app' || hostname === 'localhost';
  }
  return (protocol === 'http:' || protocol === 'https:') && hostname === 'pensieve.localhost';
}

export const isLocalDesktop =
  typeof window !== 'undefined' && isLocalDesktopLocation(window.location);

/** 桌面内置服务不依赖互联网；请求失败仍由 API 的错误处理负责。 */
export const isApiAvailable = () => isLocalDesktop || typeof navigator === 'undefined' || navigator.onLine;

/** 浏览器外环境（SSR / 测试 / Worker）导入时安全降级为根路径。 */
export const appBase: string =
  typeof window !== 'undefined' &&
  (window.location.pathname === PENSIEVE_MOUNT || window.location.pathname.startsWith(`${PENSIEVE_MOUNT}/`))
    ? PENSIEVE_MOUNT
    : '';

/** 拼接 API 路径：统一规范为单斜杠前缀，避免 'users' / '//users' 之类坏路径。 */
export const apiURL = (path: string) => `${appBase}/${path.replace(/^\/+/, '')}`;
