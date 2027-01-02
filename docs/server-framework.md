# Pensieve 服务端微框架与插件体系（Python 契约参考层 · 已冻结）

> [!IMPORTANT]
> 自 `v0.3.x` 纯 Rust 主线上线后，生产与桌面端默认由 `crates/pensieve-server`（Axum）承载。`server/` 目录已进入**契约冻结期**，仅保留用于 `frontend/openapi.json` 生成、SQLite 迁移/备份兼容基线与 Rust 一致性对照测试，**不再**接收新业务特性或双写维护。

`server/pensieve/` 是零业务耦合的服务端微框架：**模块注册制 + 惰性服务容器 + 链式生命周期**。核心框架不包含任何应用领域知识，全部业务能力通过 `server/plugins/` 增量挂载。

## 模块地图

```text
server/pensieve/
  container.py               ServiceContainer：惰性单例服务容器（register / resolve / override）
  deps.py                    service_dep(name)：请求期从 app.state.container 解析依赖
  modules.py                 PensieveModule + build_app（纯模块组装）+ attach_modules（增量挂载）
  __init__.py                框架公共出口

server/plugins/
  __init__.py                DEFAULT_PLUGINS 默认业务插件注册清单
  meta.py                    /api/meta 服务版本、已加载插件与运行时长诊断
  diary.py                   /api/diaries* 日记生命周期（列表、归档、撤回来源、永久清除与历史兼容提取）
  writing.py                 /api/today、草稿自动保存、提交修订、判断整理 capture、任务状态与 /api/events SSE
  thinking.py                /api/thinking/* 实时双轨思考图谱 SSE、检查点回滚、节点局部发散、文献挂载、思考画板与个人画像
  routing_dataset.py         /api/thinking/routing-cases* & gateway-tuning* 伴随软标签采集、双通道防泄漏合流导出与 0.6B 微调热重载
  review.py                  /api/candidates/*、/api/questions/*、/api/items/* 候选核对、追问作答与个人数据条目更正/撤回
  judgments.py               /api/judgment-cases* 判断案例读取、作答、独立审核授权与导出预览
  inbox.py                   /api/inbox* 资料收件箱预览去重、成批入库、全文读取与整批撤销
  imports.py                 /api/imports/* 个人数据集 JSONL 结构化校验导入
  export.py                  /api/datasets/exports*、/api/backup* 数据集导出文件生成下载与完整冷备/空库恢复
  mobile_sync.py             /api/mobile-sync/* 冻结移动端增量同步协议（ADR 0001 守护）
  agent_api.py               /api/agent-tokens* & /api/agent/v1/* 面向 Claude Code 等外部 Agent 的受控 HTTP 插件（见 docs/agent-integration.md）
```

## 核心概念

- **服务容器（`ServiceContainer`）**：`register(name, factory)` 登记工厂函数，`resolve(name)` 首次请求时惰性实例化并缓存单例，`override` 支持单测无侵入替换；重复注册、未注册解析或跨模块服务重名均在启动期立即抛错。
- **插件模块（`PensieveModule`）**：封装 `name`、`routers`、`services`、`on_startup` / `on_shutdown` 与 `app_callbacks`。`attach_modules(app, container, modules)` 按注册顺序执行 `startup`、严格逆序执行 `shutdown`，并将已挂载名称记录至 `app.state.plugin_names`。

## 新增业务插件步骤

1. 在 `server/plugins/<feature>.py` 定义 `router = APIRouter()` 与 `module = PensieveModule(name="<feature>", routers=[router])`。
2. 将模块加入 `server/plugins/__init__.py` 的 `DEFAULT_PLUGINS`。
3. 运行 `npm run api --prefix frontend` 同步 OpenAPI 快照与前端 TypeScript 类型定义，并在 `tests/` 补充接口与权限契约测试。

## 架构纪律

- `server/pensieve/` 保持**零应用知识**，业务模型与 SQL 查询落在 `server/` 领域模块与 `server/plugins/`。
- 涉及线上冻结契约（见 [ADR 0001](adr/0001-frozen-contracts-are-not-refactor-targets.md)）的路由路径、状态枚举与响应字段形状不得擅自删改。
