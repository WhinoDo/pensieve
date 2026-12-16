# Pensieve 服务框架

`server/pensieve/` 是服务端微框架，与前端 `js/pensieve/` 对称：**模块注册制 + 服务容器
+ 生命周期**。目标同样是拓展性——新增功能 = 一个模块文件 + 模块清单加一行，
路由/服务/生命周期随之接入，零核心改动。

## 模块地图

```
server/pensieve/
  container.py   ServiceContainer：惰性单例服务容器（register/resolve/override）
  deps.py        service_dep(name)：请求期从 app.state.container 解析服务的依赖
  modules.py     PensieveModule + build_app（纯模块组装）+ attach_modules（增量挂载）
  __init__.py    公共出口
server/plugins/  生产插件（meta：/api/meta 诊断信息）
server/modules/  （预留）按功能拆分的内建模块目录
```

## 核心概念

**服务容器**（`ServiceContainer`）：`register(name, factory)` 登记工厂（工厂收到
容器，可依赖其他服务），`resolve(name)` 惰性创建并缓存单例；`override` 供测试
替换；重复注册、未注册解析、跨模块服务重名都会抛错（配置错误尽早暴露）。

**模块**（`PensieveModule`）：`name` + `routers`（APIRouter）+ `services`（name→
工厂）+ `on_startup`/`on_shutdown`（f(container)）+ `app_callbacks`（f(app,
container)：中间件、异常处理器、静态挂载等应用级装配）。

**两种组装方式**：

| 方式 | 适用 | API |
|---|---|---|
| 纯模块组装 | greenfield：整个应用由模块构成 | `build_app(modules, title=, version=, container_config=, service_overrides=)` → `(app, container)` |
| 增量挂载 | 既有应用上接插件（**本项目主用法**） | `attach_modules(app, container, modules)` → 插件名列表 |

`attach_modules` 链式包装 `app.router.lifespan_context`：startup 按注册序、
shutdown 逆序，与既有 lifespan 串联；服务重名、插件重名抛错；插件名写入
`app.state.plugin_names`。

**请求期依赖**（`service_dep`）：

```python
from ..pensieve import service_dep
db = service_dep("db")          # 由 records 模块提供，跨模块共享单例

@router.get("/api/records")
def list_records(filter: str = "all", database: Database = Depends(db)): ...
```

## 新增一个功能模块（三步）

1. `server/plugins/feature.py`：

   ```python
   from fastapi import APIRouter
   from ..pensieve import PensieveModule

   router = APIRouter()

   @router.get("/api/feature")
   def feature() -> dict:
       return {"ok": True}

   module = PensieveModule(name="feature", routers=[router])
   ```

2. `server/plugins/__init__.py`：`DEFAULT_PLUGINS` 加一项。
3. 完成。路由、生命周期、诊断（/api/meta 的 plugins 列表）自动接入；
   基础路由零改动（`tests/test_pensieve.py` 有行为级证明）。

需要数据库等既有服务时：`service_dep("db")` 直接依赖（容器跨模块共享）。

## 测试可拓展性（tests/test_pensieve.py）

- 容器语义：惰性（resolve 前工厂不执行）、单例缓存、override 换实现、
  重复注册/未注册解析抛错
- `build_app`：路由装配、服务注入（service_dep）、`service_overrides` 覆盖
  模块默认、模块重名抛错、生命周期顺序（start → 用例 → stop 逆序）
- **拓展性验收**：测试内联定义插件模块（notes CRUD + 生命周期计数）→
  `create_app(plugins=(plugin,))` → 基础路由 `/api/health` 不受影响、
  `plugins=(plugin,)` 替换默认插件集（/api/meta 404）、插件路由写读可用、
  生命周期 `plugin-start → 用例 → plugin-stop` 按序
- 生产默认：`create_app()` 默认挂 meta 插件 → `/api/meta` 返回
  name/version/plugins/uptime（实启动冒烟已验证）

## 纪律

- `server/pensieve/` 框架代码**零应用知识**（不知道 pensieve 的任何业务）；
  应用知识全部在 `server/modules/`、`server/plugins/`、`server/main.py`。
- 服务名跨模块冲突在组装期抛错，不允许静默覆盖（测试替换走 override）。
- 生命周期顺序：startup 按注册序、shutdown 严格逆序（依赖倒挂安全）。
