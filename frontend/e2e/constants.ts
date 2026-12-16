/** e2e 共享常量：playwright.config 与 setup/测试文件统一引用，避免多处硬编码漂移。 */

/** e2e 后端的登录密码（仅供临时 e2e_server 使用）。 */
export const E2E_PASSWORD = 'e2e-pass';

/** setup 项目写出的会话文件；main 项目以 storageState 读入，两处必须同源。 */
export const AUTH_STATE = 'e2e/.auth/user.json';

/** 旧标注页路由（登录门所在页）。 */
export const LEGACY_LABEL_ROUTE = '/label-legacy';
