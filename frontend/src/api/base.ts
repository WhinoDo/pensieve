// 反向代理可能把同一构建挂在 /pensieve/ 子路径下；部署段集中为常量，避免散落。
const PENSIEVE_MOUNT = '/pensieve';

export const isLocalDesktop = typeof window !== 'undefined' &&
  window.location.protocol === 'pensieve:' && window.location.hostname === 'app';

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
