"""Pensieve 服务框架 · 模块与应用组装。

一个功能模块 = PensieveModule：路由 + 提供的服务 + 生命周期钩子 + 应用级回调。
build_app 按注册顺序组装：容器 ← 模块服务（overrides 最后覆盖）→ FastAPI
（lifespan：startup 按注册序、shutdown 逆序）→ include 路由 → app_callbacks。
新增功能 = 新建一个模块文件 + 在模块清单里加一行，零核心改动。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from fastapi import FastAPI

from .container import ServiceContainer

# 框架保留服务名：build_app 先行注册，模块不得抢占。
RESERVED_SERVICES = frozenset({"config"})


@dataclass
class PensieveModule:
    name: str
    routers: list = field(default_factory=list)
    services: dict[str, Callable[[ServiceContainer], Any]] = field(default_factory=dict)
    on_startup: list[Callable[[ServiceContainer], Any]] = field(default_factory=list)
    on_shutdown: list[Callable[[ServiceContainer], Any]] = field(default_factory=list)
    # 应用级装配回调：f(app, container) —— 中间件、异常处理器、静态挂载等
    app_callbacks: list[Callable[[FastAPI, ServiceContainer], Any]] = field(default_factory=list)


def build_app(
    modules: Iterable[PensieveModule],
    *,
    title: str,
    version: str,
    container_config: dict[str, Any] | None = None,
    service_overrides: dict[str, Callable[[ServiceContainer], Any]] | None = None,
) -> tuple[FastAPI, ServiceContainer]:
    module_list = list(modules)
    names = [module.name for module in module_list]
    if len(names) != len(set(names)):
        raise ValueError(f"模块名重复：{names}")

    container = ServiceContainer()
    container.register("config", lambda _c: dict(container_config or {}))
    for module in module_list:
        for name, factory in module.services.items():
            if name in RESERVED_SERVICES:
                raise ValueError(f"服务 {name} 为框架保留名称，不能由模块提供（{module.name}）")
            if container.has(name):
                raise ValueError(f"服务 {name} 由多个模块提供（{module.name}）")
            container.register(name, factory)
    for name, factory in (service_overrides or {}).items():
        if not container.has(name):
            raise ValueError(f"override 的服务未注册：{name}")
        container.override(name, factory)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        for module in module_list:
            for hook in module.on_startup:
                hook(container)
        yield
        for module in reversed(module_list):
            for hook in reversed(module.on_shutdown):
                hook(container)

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.container = container

    for module in module_list:
        for router in module.routers:
            app.include_router(router)
        for callback in module.app_callbacks:
            callback(app, container)

    return app, container


def attach_modules(
    app: FastAPI,
    container: ServiceContainer,
    modules: Iterable[PensieveModule],
) -> list[str]:
    """把插件模块增量挂到既有 app/container 上（零核心改动拓展）。

    - 服务注册进容器（与既有服务重名报错）
    - 路由 include、app_callbacks 立即执行
    - 生命周期：链式包装 app.router.lifespan_context —— startup 按注册序、
      shutdown 逆序；与既有 lifespan（若有）串联
    返回挂载的插件名列表（同时写入 app.state.plugin_names）。"""
    module_list = list(modules)
    names = [module.name for module in module_list]
    if len(names) != len(set(names)):
        raise ValueError(f"插件名重复：{names}")
    # 先整体校验服务名再注册：中途冲突不能把 app/container 留在半挂载状态。
    claimed: dict[str, str] = {}
    for module in module_list:
        for name in module.services:
            if container.has(name):
                raise ValueError(f"服务 {name} 与既有服务冲突（{module.name}）")
            if name in claimed:
                raise ValueError(f"服务 {name} 由多个模块提供（{claimed[name]}、{module.name}）")
            claimed[name] = module.name
    for module in module_list:
        for name, factory in module.services.items():
            container.register(name, factory)

    for module in module_list:
        for router in module.routers:
            app.include_router(router)
        for callback in module.app_callbacks:
            callback(app, container)

    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: FastAPI):
        async with inner(a):
            for module in module_list:
                for hook in module.on_startup:
                    hook(container)
            yield
            for module in reversed(module_list):
                for hook in reversed(module.on_shutdown):
                    hook(container)

    app.router.lifespan_context = lifespan
    # 增量挂载合并既有插件名，而不是覆盖。
    app.state.plugin_names = list(getattr(app.state, "plugin_names", []) or []) + names
    return names
