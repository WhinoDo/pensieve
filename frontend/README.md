# frontend · Vite + TypeScript + React 前端

Pensieve 的正式前端（旧 js/pensieve 页面层已退役）：FastAPI 直接服务本工程的构建产物
`dist/`，经 `/api` 契约对接后端（默认 `127.0.0.1:8095`），根路径与 nginx
`/pensieve/` 子路径部署均成立。架构详解见 [docs/frontend.md](../docs/frontend.md)。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `npm run dev` | 启动 Vite dev server（:5173），`/api` 代理到 `:8095` |
| `npm run build` | `tsc --noEmit` + vite build → `dist/`（FastAPI 直服的产物） |
| `npm run api` | 拉 `/openapi.json` 快照并用 openapi-typescript 重新生成 `src/api/schema.d.ts` |
| `npm run check` | `tsc --noEmit`（strict）+ `check:no-any`（零显式 any 守门） |
| `npm run e2e` | Playwright E2E（自起一次性后端 :8096 临时库 + vite :5175，不碰真实数据） |

## 约定

- **类型化客户端**：`src/api/client.ts` 用 `openapi-fetch` 以生成的 `paths`
  类型驱动请求；FastAPI 响应是 `dict[str, Any]`，由 `src/types/label.ts`
  的窄化函数收成领域类型（`LabelRow` / `CoverageReport` 等）。
  后端契约变化后跑一次 `npm run api` 即可同步。
- **零 any**：`src/` 禁止显式 `any`（`scripts/check-no-any.mjs` 守门），
  未知形状一律走 `unknown` + 结构校验。
- **数据层**：`src/types/data.ts` 是根目录 `js/core.js`（PensieveData）标注子集的
  TS 移植——gold 概率分布、fromEditor +08:00 时间戳、2–8 候选行动校验等，
  错误文案逐条对齐。
- **状态**：`src/hooks/useLabelStore.tsx` 为 App 级 Provider（对应旧栈模块级
  信号，跨路由保持选中与筛选）。
- **相对路径产物**：`vite.config.ts` 设 `base: './'`——SPA 路由均为单段路径，
  根路径与 nginx `/pensieve/`（剥前缀转发）部署都成立。
- **退役开关**：`public/sw.js` 只做一件事——清空旧 PWA 缓存并注销自身，
  让装过旧 PWA 的浏览器自动回到无 Service Worker 的新前端。
