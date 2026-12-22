"""服务框架测试：容器语义 / 模块组装 / 生命周期顺序 / 增量插件拓展。

可拓展性验收核心：测试内联定义插件模块 → 挂到真实 create_app 上，
零核心改动——基础路由不受影响、插件路由可用、生命周期按序触发。"""

from __future__ import annotations

import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from server.pensieve import PensieveModule, ServiceContainer, attach_modules, build_app, service_dep
from server.main import create_app


# ———————— 容器语义 ————————


def test_container_lazy_singleton_and_override():
    calls = {"db": 0}

    def factory(_container):
        calls["db"] += 1
        return {"instance": calls["db"]}

    container = ServiceContainer()
    container.register("db", factory)
    assert calls["db"] == 0  # 惰性：resolve 之前不创建

    first = container.resolve("db")
    assert container.resolve("db") is first  # 单例缓存
    assert calls["db"] == 1

    container.override("db", lambda _c: {"instance": "test"})
    assert container.resolve("db") == {"instance": "test"}  # 测试替换

    assert container.has("db") and not container.has("nope")
    assert container.names() == ["db"]
    with pytest.raises(KeyError):
        container.resolve("nope")


def test_container_duplicate_register_raises():
    container = ServiceContainer()
    container.register("x", lambda _c: 1)
    with pytest.raises(ValueError, match="重复注册"):
        container.register("x", lambda _c: 2)


# ———————— 模块组装（greenfield 用法：纯模块构建整个应用） ————————


def test_build_app_assembles_module_with_lifecycle_order():
    events: list[str] = []
    router = APIRouter()

    @router.get("/api/ping")
    def ping() -> dict:
        return {"pong": True}

    module = PensieveModule(
        name="ping",
        routers=[router],
        on_startup=[lambda _c: events.append("start")],
        on_shutdown=[lambda _c: events.append("stop")],
    )
    app, _container = build_app([module], title="t", version="0")
    with TestClient(app) as client:
        assert client.get("/api/ping").json() == {"pong": True}
        assert events == ["start"]  # 进入时 startup
    assert events == ["start", "stop"]  # 退出时 shutdown 逆序收尾


def test_build_app_duplicate_module_name_raises():
    module = PensieveModule(name="dup")
    with pytest.raises(ValueError, match="模块名重复"):
        build_app([module, module], title="t", version="0")


def test_build_app_service_dep_injection():
    router = APIRouter()
    greeting = service_dep("greeting")

    @router.get("/api/who")
    def who(message: str = Depends(greeting)) -> dict:
        return {"message": message}

    module = PensieveModule(
        name="who",
        routers=[router],
        services={"greeting": lambda _c: "来自容器"},
    )
    app, _container = build_app([module], title="t", version="0")
    with TestClient(app) as client:
        assert client.get("/api/who").json() == {"message": "来自容器"}


def test_build_app_service_override_wins():
    router = APIRouter()
    greeting = service_dep("greeting")

    @router.get("/api/who")
    def who(message: str = Depends(greeting)) -> dict:
        return {"message": message}

    module = PensieveModule(
        name="who",
        routers=[router],
        services={"greeting": lambda _c: "模块默认"},
    )
    app, _container = build_app(
        [module],
        title="t",
        version="0",
        service_overrides={"greeting": lambda _c: "测试覆盖"},
    )
    with TestClient(app) as client:
        assert client.get("/api/who").json() == {"message": "测试覆盖"}


# ———————— 可拓展性验收：零核心改动接入真实应用 ————————


def test_plugin_attaches_to_existing_app_without_core_changes():
    """测试内联定义插件模块 → 挂到真实 create_app：
    基础路由不受影响、插件路由可用、生命周期按序触发。"""
    events: list[str] = []
    notes: list[dict] = []
    plugin_router = APIRouter()

    @plugin_router.get("/api/notes")
    def list_notes() -> dict:
        return {"notes": notes}

    @plugin_router.post("/api/notes")
    def add_note(body: dict) -> dict:
        notes.append(body)
        return body

    plugin = PensieveModule(
        name="notes",
        routers=[plugin_router],
        on_startup=[lambda _c: events.append("plugin-start")],
        on_shutdown=[lambda _c: events.append("plugin-stop")],
    )

    app = create_app(plugins=(plugin,))
    with TestClient(app) as client:
        # 基础路由不受影响
        assert client.get("/api/health").json()["ok"] is True
        # plugins 参数替换默认插件集 → meta 不在场（404）
        assert client.get("/api/meta").status_code == 404
        # 插件路由可用（写 → 读）
        assert client.post("/api/notes", json={"text": "第一条"}).status_code == 200
        assert client.get("/api/notes").json() == {"notes": [{"text": "第一条"}]}
        assert events == ["plugin-start"]
    assert events == ["plugin-start", "plugin-stop"]  # TestClient 退出触发 shutdown


def test_meta_plugin_registered_by_default():
    with TestClient(create_app()) as client:
        data = client.get("/api/meta").json()
        assert data["name"] == "Pensieve"
        assert data["plugins"] == ["judgments", "meta", "mobile_sync", "writing", "diary", "review", "export", "imports", "inbox", "thinking", "routing_dataset", "agent_api"]
        assert isinstance(data["uptime_seconds"], float)


def test_attach_duplicate_plugin_name_raises():
    app = create_app(plugins=())
    container = ServiceContainer()
    with pytest.raises(ValueError, match="插件名重复"):
        attach_modules(app, container, [PensieveModule(name="x"), PensieveModule(name="x")])
