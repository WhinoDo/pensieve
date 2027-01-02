# 前端架构（Vite + TypeScript + React 19）

前端是独立工程 `frontend/`：**Vite 构建 + TypeScript 严格模式（零显式 `any`）+ React 19 + react-router + `@xyflow/react` + `d3-hierarchy` + `Motion v12`**。纯 Rust 服务端（`crates/pensieve-server`）直接服务构建产物 `frontend/dist`（根路径与反向代理单级子路径部署均成立），纯 Rust Tauri v2 桌面端（`crates/pensieve-desktop`）通过 `pensieve://app/` 协议内置加载同一产物。

## 模块地图

```text
frontend/
  vite.config.ts                # dev 代理 /api → 后端；base './'（子路径部署兼容）
  openapi.json                  # /openapi.json 快照（npm run api 拉取刷新，逐字节校验）
  src/
    App.tsx                     # 顶层会话门、主题循环、路由与桌面/网页双壳切换
    api/
      base.ts                   # 子路径感知 apiURL 与 isLocalDesktop 探测
      schema.d.ts               # openapi-typescript 自动生成（勿手改）
      client.ts                 # 认证会话、服务诊断与日记列表/生命周期操作
      extractJob.ts             # 幂等拆解任务键与有界 202 轮询契约
    desktop/
      DesktopWorkspace.tsx      # 桌面端原生标题栏、可收起侧栏、统一最近记录、⌘K 搜索与热更新入口
      SidebarRecordRow.tsx      # 思考画板与日期日记侧栏条目（归档 / 撤回 / 清除）
    features/
      thinking/                 # 实时思考图谱画布（横向/纵向/放射布局、解析阻尼弹簧、轮盘、检查点时间轴、文献深挖）
      writing/                  # 自由写作舞台、悬浮写作舱（FloatingEditorPod）、原文微光镜像与判断整理抽屉
      answering/                # 「核对」中心（待确认追问与候选、判断案例审核、已沉淀数据条目更正/撤回）
      imports/                  # 「资料库」收件箱（多格式离线解析、精确去重预览、知识库模式与 JSONL 导入）
      dataset/                  # 判断数据集导出、0.6B 认知网关微调舱（DitherMetricChart）与路由软标签校准
      data/                     # 「数据」中心（导出文件与历史记录、完整备份与空库恢复、日记与画板归档管理）
    types/
      guards.ts                 # 运行时窄化基础守卫（isObject）
      diary.ts                  # 日记列表与响应结构校验
      judgment-*.ts             # Judgment v1 冻结契约编译期对齐守卫
    ui/
      motion.tsx                # BrandMark、StageTransition、SegmentedPill、SideDrawer、ConfirmDialog
      errors.ts                 # 统一异常消息提取
  e2e/                          # Playwright 端到端测试（登录门、写作与思考图谱、桌面工作区、收件箱、路由数据集）
  public/                       # favicon.svg + sw.js（历史 PWA 自动注销清理开关）
```

## 契约、类型与动效纪律

- **OpenAPI 逐字节同步**：修改后端路由或 Pydantic Schema 后，执行 `npm run api --prefix frontend` 刷新 `openapi.json` 与 `src/api/schema.d.ts`（由 `tests/test_mobile_sync_write_coverage.py` 守护）。
- **严格零显式 `any`**：`npm run check` 依次运行 `tsc --noEmit`（`strict` + `noUncheckedIndexedAccess` + `noUnusedLocals`）与 `scripts/check-no-any.mjs`；所有外部响应一律按 `unknown` 在边界窄化。
- **60/120fps 画布职责分离**：
  - `@xyflow/react` 负责画布视口缩放平移与贝塞尔连线，严禁在自定义节点外框直接开启 `<motion.div layout>`（规避画布缩放矩阵冲突）；
  - `useSpringPositions.ts` 通过 `requestAnimationFrame` 解析解阻尼谐振器推进节点坐标，静止节点对象引用恒等复用以保证 `ThinkingCardNode` `React.memo` 100% 命中；
  - `Motion v12` 负责卡片内部进退场、`SegmentedPill` 共享 `layoutId` 滑块与抽屉过渡；卡片保持实底零嵌套 `backdrop-filter`，严格遵守 `prefers-reduced-motion: reduce`、IME `isComposing` 保护与窗口失焦暂停。

## 本地开发与验证

```bash
npm ci --prefix frontend
npm run dev --prefix frontend      # :5173，/api 代理到 127.0.0.1:8095
npm run check --prefix frontend    # TypeScript 严格检查 + 零显式 any 守门
npm run build --prefix frontend    # 生产构建 → frontend/dist
npm run e2e --prefix frontend      # Playwright E2E（独立临时后端 + 模拟双模型）
```

## 共享内核与退役说明

- 根目录 `js/core.js`（schema v2 数据契约）与 `js/pensieve/`（零 DOM 轻量信号内核）继续由 `tests/test-core.mjs` 与 `tests/test-framework.mjs` 守护。
- 旧版标注台前端页面层已全部退役，历史深链（`/diary`、`/label`、`/label-legacy`、`/generate`）自动平滑重定向至 `/write` 或 `/answer`；`frontend/public/sw.js` 保留用于为老浏览器客户端自动注销历史 Service Worker 并清理旧缓存。
