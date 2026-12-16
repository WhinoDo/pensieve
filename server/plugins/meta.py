"""元信息插件：GET /api/meta —— 服务端拓展性的生产示例（零核心改动接入）。

提供应用名/版本/已挂插件/运行时长，用于诊断与巡检。"""

from __future__ import annotations

import time

from fastapi import APIRouter, Request

from ..pensieve import PensieveModule

router = APIRouter()
# 运行时长用单调时钟：time.time() 会受 NTP/管理员校时影响而跳变甚至倒流
_STARTED = time.monotonic()


@router.get("/api/meta")
def meta(request: Request) -> dict:
    return {
        "name": request.app.title,
        "version": request.app.version,
        "plugins": list(getattr(request.app.state, "plugin_names", [])),
        "uptime_seconds": round(time.monotonic() - _STARTED, 1),
    }


module = PensieveModule(name="meta", routers=[router])
