"""已注册读路由的生产 OpenAPI 声明来源。

冻结契约在 ``docs/contracts/android-sync-v1.openapi.json``。生产包不保证带
``docs/``（发布包只含运行代码/前端产物/锁文件/种子/迁移工具），所以同一份文档
作为**明确随 server 发布的运行资源**放在 ``server/contracts/``；测试逐字节约束
它等于冻结文档，避免变成手工维护的第二套语义。

本模块只提供 FastAPI 声明所需的 ``requestBody``/``responses``/``components``：

- 从冻结文档读取，不新增 DTO 框架，也不复制业务领域模型；
- 两条 ``judgment-v1.openapi.json#/components/schemas/...`` 跨文档引用在加载时
  本地化为生产已发布的同名组件指针（根报告已核对生产组件逐值相同）；这不整份
  覆盖不相同的无关 judgment 类型；
- 声明是文档层，运行时仍由业务代码构造返回值并执行跨字段纯不变量，不因此宣称
  JSON Schema 会拒绝全部非法请求。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

_CONTRACT_PATH = (
    Path(__file__).resolve().parents[1] / "contracts" / "android-sync-v1.openapi.json"
)
_EXTERNAL_SCHEMA_PREFIX = "judgment-v1.openapi.json#/components/schemas/"


def _load() -> dict[str, Any]:
    with _CONTRACT_PATH.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise RuntimeError("同步契约资源必须是 JSON 对象")
    return value


DOCUMENT = _load()


def _localize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _localize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_localize(item) for item in value]
    if isinstance(value, str) and value.startswith(_EXTERNAL_SCHEMA_PREFIX):
        return "#/components/schemas/" + value[len(_EXTERNAL_SCHEMA_PREFIX):]
    return value


def operation(method: str, path: str) -> dict[str, Any]:
    """冻结文档里的一条已注册操作（含本地化后的 refs）。"""
    item = DOCUMENT["paths"][path][method.lower()]
    return _localize(copy.deepcopy(item))


_DEFAULT_STATUS_DESCRIPTIONS: dict[str, str] = {
    "400": "Bad Request",
    "401": "Unauthorized",
    "404": "Not Found",
    "409": "Conflict",
    "410": "Gone",
    "422": "Unprocessable Entity",
    "429": "Too Many Requests",
    "500": "Internal Server Error",
}


def responses(method: str, path: str) -> dict[str, Any]:
    """直接交给 FastAPI 路由的 ``responses=``（含 MobileSyncError 错误外壳）。

    显式固定非 2xx 状态码的默认 description（如 422 固定为 ``Unprocessable Entity``），
    避免 Python 3.12 与 Python 3.13+ 标准库 ``http.client.responses[422]`` 措辞变化导致
    运行期 OpenAPI 与已提交 ``frontend/openapi.json`` 出现跨解释器字节漂移。
    """
    resolved = operation(method, path).get("responses", {})
    for code, spec in resolved.items():
        default_desc = _DEFAULT_STATUS_DESCRIPTIONS.get(str(code))
        if isinstance(spec, dict) and default_desc and "description" not in spec:
            spec["description"] = default_desc
    return resolved


def request_body(method: str, path: str) -> dict[str, Any]:
    """直接交给 FastAPI 路由的 ``openapi_extra=``（严格 requestBody）。"""
    body = operation(method, path).get("requestBody")
    return {"requestBody": body} if body else {}


def components() -> tuple[dict[str, Any], dict[str, Any]]:
    """冻结同步组件与错误响应组件（已本地化外部 refs）。"""
    document = DOCUMENT["components"]
    schemas = _localize(copy.deepcopy(document.get("schemas", {})))
    error_responses = _localize(copy.deepcopy(document.get("responses", {})))
    return schemas, error_responses
