# frontend · Pensieve 前端工程（Vite + TypeScript + React 19）

Pensieve 的 Web 与桌面端共用前端工程：FastAPI 直接服务构建产物 `dist/`（支持根路径与反向代理单级子路径部署），Electron 桌面端通过 `pensieve://app/` 加载同一套资源。完整架构说明见 [docs/frontend.md](../docs/frontend.md)。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `npm run dev` | 启动 Vite 开发服务器（`:5173`），`/api` 自动代理到 `127.0.0.1:8095` |
| `npm run check` | `tsc --noEmit`（严格模式）+ `scripts/check-no-any.mjs`（零显式 `any` 守门） |
| `npm run build` | 类型检查并构建生产静态包 `dist/` |
| `npm run api` | 拉取 `/openapi.json` 快照并重新生成 `src/api/schema.d.ts` |
| `npm run e2e` | 运行 Playwright E2E（自动拉起隔离临时库与模拟模型服务，不触碰真实数据） |

## 工程约定

- **按领域组织**：核心界面位于 `src/features/{thinking,writing,answering,imports,dataset,data}` 与 `src/desktop/DesktopWorkspace.tsx`，共用交互原语集中于 `src/ui/motion.tsx`。
- **类型安全边界**：`src/api/schema.d.ts` 由 OpenAPI 自动生成；未知 JSON 载荷统一使用 `src/types/guards.ts` 在边界做运行时窄化，全仓禁止显式 `any`。
- **画布动效红线**：`@xyflow/react` 节点位移由 `useSpringPositions.ts` 的 `rAF` 阻尼谐振器驱动，不在节点外框直接开启 `<motion.div layout>`，不在单张图谱卡片上嵌套 `backdrop-filter`。
- **历史缓存自清理**：`public/sw.js` 仅负责注销旧版 PWA Service Worker 并清理遗留离线缓存。
