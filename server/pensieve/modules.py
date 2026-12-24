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


def _unwind_cleanups(
    cleanups: list[Callable[[], Any]],
    *,
    suppress_when_unwinding: bool = False,
) -> None:
    """按逆序释放已取得资源对应的清理动作；单个清理失败不阻断其余资源释放。"""
    first_error: BaseException | None = None
    for cleanup in reversed(cleanups):
        try:
            cleanup()
        except BaseException as exc:  # noqa: BLE001
            if first_error is None:
                first_error = exc
    if first_error is not None and not suppress_when_unwinding:
        raise first_error


@asynccontextmanager
async def _run_modules_lifespan(
    module_list: list[PensieveModule],
    container: ServiceContainer,
):
    """统一的模块生命周期管理器，供 build_app 与 attach_modules 共用。

    不变量：
    - 每当一条 startup 钩子成功取得资源，立即登记对应释放动作：
      1) 若 startup 钩子返回可调用释放函数，直接登记该函数；
      2) 否则若该模块存在同位次的 on_shutdown 钩子，立即登记该释放钩子；
      3) 该模块全部 startup 钩子完成后，补登剩余未配对的 on_shutdown 钩子。
    - 同一模块中第 k+1 个 startup 钩子抛错时，仅释放前 k 个已成功取得的资源，
      绝不调用尚未初始化资源的关闭钩子，并原样保留原始异常。
    """
    cleanups: list[Callable[[], Any]] = []
    unwinding = False
    try:
        for module in module_list:
            # 契约：返回释放闭包优先并消费同位次 on_shutdown[idx]；仅在全部 startup
            # 成功后补登没有对应 startup 项的全局 on_shutdown，保证每个资源恰好回收一次。
            consumed_shutdown_indices: set[int] = set()
            for idx, hook in enumerate(module.on_startup):
                res = hook(container)
                if callable(res):
                    cleanups.append(res)
                    if idx < len(module.on_shutdown):
                        consumed_shutdown_indices.add(idx)
                elif idx < len(module.on_shutdown):
                    shutdown_hook = module.on_shutdown[idx]
                    cleanups.append(lambda h=shutdown_hook: h(container))
                    consumed_shutdown_indices.add(idx)
            for idx, extra_shutdown in enumerate(module.on_shutdown):
                if idx not in consumed_shutdown_indices:
                    cleanups.append(lambda h=extra_shutdown: h(container))
        yield
    except BaseException:
        unwinding = True
        raise
    finally:
        _unwind_cleanups(cleanups, suppress_when_unwinding=unwinding)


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
        async with _run_modules_lifespan(module_list, container):
            yield

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.container = container
    app.state._built_module_names = list(names)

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

    - 插件名与既有插件冲突时整批拒绝，不留下半挂载状态
    - 服务注册进容器（与既有服务重名报错）
    - 路由 include、app_callbacks 立即执行
    - 生命周期：链式包装 app.router.lifespan_context —— startup 按注册序、
      shutdown 逆序且覆盖异常退出与单模块部分启动失败
    返回挂载的插件名列表（同时写入 app.state.plugin_names）。"""
    module_list = list(modules)
    names = [module.name for module in module_list]
    if len(names) != len(set(names)):
        raise ValueError(f"插件名重复：{names}")
    existing_names = list(getattr(app.state, "plugin_names", []) or [])
    built_names = list(getattr(app.state, "_built_module_names", []) or [])
    duplicate_existing = [name for name in names if name in set(existing_names) | set(built_names)]
    if duplicate_existing:
        raise ValueError(f"插件名与已挂载插件重复：{duplicate_existing}")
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
            async with _run_modules_lifespan(module_list, container):
                yield

    app.router.lifespan_context = lifespan
    # 增量挂载合并既有插件名，而不是覆盖。
    app.state.plugin_names = existing_names + names
    return names
