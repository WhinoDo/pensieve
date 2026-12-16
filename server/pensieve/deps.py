"""Pensieve 服务框架 · 请求期依赖。

service_dep(name) 生成 FastAPI 依赖：请求时从 app.state.container 解析服务。
模块路由用 ``Depends(service_dep('db'))`` 声明所需服务，跨模块共享同一单例。"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from fastapi import Request


def service_dep(name: str) -> Callable[[Request], Awaitable[Any]]:
    # async 依赖：容器约定单进程事件循环内使用（无锁），不能放进线程池执行。
    async def resolve(request: Request) -> Any:
        return request.app.state.container.resolve(name)

    resolve.__name__ = f"service_{name}"
    return resolve
