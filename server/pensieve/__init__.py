"""Pensieve 服务框架 · 公共出口。

服务端框架与前端 js/pensieve/ 对称：模块注册制 + 服务容器 + 生命周期。
应用代码只从这里 import；新增功能模块见 docs/server-framework.md。"""

from .container import ServiceContainer
from .deps import service_dep
from .modules import PensieveModule, attach_modules, build_app

__all__ = ["ServiceContainer", "service_dep", "PensieveModule", "build_app", "attach_modules"]
