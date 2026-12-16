"""Pensieve 服务框架 · 服务容器。

惰性单例容器：register 登记工厂（工厂收到容器本身，可依赖其他服务），
resolve 首次调用时创建并缓存。override 供测试替换实现（清缓存重建）。
约定：单进程事件循环内使用，不加锁。"""

from __future__ import annotations

from typing import Any, Callable


class ServiceContainer:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[[ServiceContainer], Any]] = {}
        self._instances: dict[str, Any] = {}
        self._resolving: set[str] = set()

    def register(self, name: str, factory: Callable[[ServiceContainer], Any]) -> None:
        if name in self._factories:
            raise ValueError(f"服务重复注册：{name}")
        self._factories[name] = factory

    def resolve(self, name: str) -> Any:
        if name in self._instances:
            return self._instances[name]
        if name not in self._factories:
            raise KeyError(f"服务未注册：{name}")
        if name in self._resolving:
            raise ValueError(f"服务循环依赖：{name}")
        self._resolving.add(name)
        try:
            instance = self._factories[name](self)
        finally:
            self._resolving.discard(name)
        self._instances[name] = instance
        return instance

    def override(self, name: str, factory: Callable[[ServiceContainer], Any]) -> None:
        """覆盖工厂并丢弃已缓存实例。

        生产路径也用（build_app(service_overrides=...)），不是测试专用；它刻意
        绕过 register 的重复注册校验，因为覆盖语义本身就要求同名。
        """
        self._factories[name] = factory
        self._instances.pop(name, None)

    def has(self, name: str) -> bool:
        return name in self._factories

    def names(self) -> list[str]:
        return sorted(self._factories)
