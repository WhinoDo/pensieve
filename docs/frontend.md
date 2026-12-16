# 前端架构（Vite + TypeScript + React）

前端是独立工程 `frontend/`：**Vite 构建 + TypeScript 严格模式 + React 19 +
react-router**。API 类型由 OpenAPI 契约生成，零手写请求类型、零显式 `any`。
FastAPI 直接服务构建产物 `frontend/dist`（根路径与 nginx `/pensieve/` 子路径均成立）。

## 模块地图

```
frontend/
  vite.config.ts      # dev 代理 /api → 后端；base './'（子路径部署兼容）
  openapi.json        # /openapi.json 快照（npm run api 拉取刷新）
  src/
    api/
      schema.d.ts     # openapi-typescript 生成（勿手改）
      client.ts       # openapi-fetch 类型化客户端 + FastAPI detail 错误透传
    types/
      label.ts        # 领域类型 + 响应窄化函数（unknown → LabelRow 等）
      data.ts         # js/core.js PensieveData 标注子集的 TS 移植（gold/fromEditor/校验）
      diary.ts        # 日记类型 + 响应窄化（DiarySummary / DiaryDetail / ExtractResult）
    hooks/
      useLabelStore.tsx  # App 级 Provider：records/stats/filter/activeId（跨路由保活）
    pages/
      LabelPage.tsx      # 「标注」：侧栏列表+筛选 / 答题面板 / 编辑器 / 空状态
      AnswerPanel.tsx    # 答题面板（场景上下文 + 选项 + 理由 + 确认/跳过；已有 gold 时预选）
      SceneEditor.tsx    # 场景编辑器（2–8 候选行动，A–H 重排）
      GeneratePage.tsx   # 「智能出题」：表单 / 预览卡片 / 覆盖缺口条件面板
      DiaryPage.tsx      # 「日记」：每天一篇 / AI 拆解结果卡片 / 去标注页入口
      CoveragePanel.tsx、PreviewCard.tsx
    ui/                 # toast / 确认弹窗（对应旧 ui.js）
  e2e/                # Playwright E2E（登录 / 标注全流程 / 出题 / 日记）
  public/             # favicon.svg + sw.js（旧 PWA 退役开关）
```

## 契约与类型纪律

- **生成客户端**：`npm run api` = 拉 `/openapi.json` 快照 → openapi-typescript
  生成 `schema.d.ts`；`client.ts` 用 `openapi-fetch` 以 paths 类型驱动请求。
  后端契约变更后跑一次即可同步。
- **窄化边界**：FastAPI 响应是 `dict[str, Any]`，OpenAPI 里只有
  `{ [key: string]: unknown }`；`types/label.ts` 的守卫函数在边界收成领域类型。
- **零 any**：`npm run check` = `tsc --noEmit`（strict + noUncheckedIndexedAccess）
  + `scripts/check-no-any.mjs`（禁 `: any` / `as any` / `any[]`）。

## 如何新增一个页面

1. `src/pages/Feature.tsx` 写组件（复用 `useToast` / `useLabelStore` / 客户端）。
2. `src/App.tsx` 的 `<Routes>` 加一行路由 + 导航 `<NavLink>`。
3. 若有新端点：后端实现后 `npm run api` 重新生成类型，在 `client.ts` 加具名函数。

完成。类型、代理、构建、E2E 全部自动覆盖；无需碰任何注册表。

## 本地开发与构建

```bash
cd frontend
npm install
npm run dev        # :5173，/api 代理到 127.0.0.1:8095
npm run build      # tsc --noEmit + vite build → dist/
```

FastAPI 服务 `frontend/dist`：`server/main.py` 静态注册表默认指向
`PENSIEVE_FRONTEND_DIST`（默认 `frontend/dist`）。产物走相对路径（vite base './'），
根路径部署与 nginx `/pensieve/` 子路径（剥前缀转发）都成立；`/label`、`/generate`
等 SPA 深链由 catch-all 回退到 `index.html`，未知 `/api/*` 不会被回退吞掉。
兜底路由在插件挂载之后注册，不遮蔽任何插件路由。

## 测试

```bash
npm run check      # 类型 + 零 any
npm run e2e        # Playwright：一次性后端(:8096, 临时库) + vite(:5175)
```

E2E 覆盖：登录门（错误/正确密码、刷新免登录、根路径重定向）、标注全流程
（空状态两种 → 种子 → 答题确认（校验 gold/理由落库）→ 跳过/找回 → 编辑器
预填修改保存 → 新建场景 → 待答清空空状态）、智能出题（提示词 → 模板出题 →
预览卡片 → 覆盖缺口 chip 应用）。会话经 setup 项目建立一次（storageState），
避免触发登录限流。

## 内核保留说明

`js/core.js`（schema v2 契约）与 `js/pensieve/`（信号内核）保留在仓库根目录：
`js/core.js` 仍是导入/导出与训练链路的契约实现（Node 测试直接复用），
`js/pensieve` 信号内核留作未来轻量场景的备选（`tests/test-framework.mjs` 守护）。
旧页面层（views/shell/store/router/index.html/sw.js 等）已退役，
归档于发版记录；退役 `sw.js` 作为接管开关保留在 `frontend/public/`——
老客户端浏览器会在更新检查后自动注销旧 Service Worker 并清空历史缓存。
