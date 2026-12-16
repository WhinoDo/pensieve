import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

// 与既有 FastAPI（默认 127.0.0.1:8095）对接：开发期 /api 全量代理到后端，
// 会话 Cookie 经代理同源透传，无需 CORS。可用 PENSIEVE_API_TARGET 覆盖目标地址。
const apiTarget = process.env.PENSIEVE_API_TARGET ?? 'http://127.0.0.1:8095';
// base 走相对路径，FastAPI 根路径与 nginx /pensieve/ 子路径部署都能用
// （与旧版 PWA「资源全部相对路径」同一原则；SPA 路由均为单段路径）。
// 相对 base 在二级以上子路径下会解析到错误目录，因此显式校验 PENSIEVE_MOUNT 深度。
const appBase = process.env.PENSIEVE_MOUNT ?? '';
if (appBase && /^\/[^/]+\/[^/]+\/?$/.test(appBase)) {
  throw new Error(
    `PENSIEVE_MOUNT="${appBase}" 是多级子路径，base './' 下的资源引用会解析到错误目录。` +
      '请改用单级挂载（如 /pensieve/），或为多级部署显式配置绝对 base。',
  );
}
export default defineConfig({
  base: './',
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/pensieve/api': {
        target: apiTarget,
        rewrite: path => path.replace(/^\/pensieve/, ''),
        changeOrigin: false,
      },
      '/api': {
        target: apiTarget,
        changeOrigin: false,
      },
    },
  },
});
