#!/usr/bin/env python3
"""Pensieve 外部 AI Agent 零依赖桥接器（同时支持 MCP stdio 与 CLI 子命令）。

仅使用 Python 3.10+ 标准库；通过环境变量 PENSIEVE_AGENT_TOKEN 读取令牌，
自动发现正在运行的 Pensieve 桌面端（agent-endpoint.json）或本地 Web 服务。
"""

from __future__ import annotations

import argparse
import base64
import ctypes
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any
import urllib.error
from urllib.parse import quote, urlparse
import urllib.request

MCP_SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_WEB_URL = "http://127.0.0.1:8095"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HTTP_TIMEOUT_SECONDS = 120.0
APP_RESOURCE_URI = "ui://pensieve/board.html"
APP_RESOURCE_MIME = "text/html;profile=mcp-app"

_UI_BOARD_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_RESOURCE_URI},
}
_UI_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_RESOURCE_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Pensieve 思考画板", "hideFloatingComposer": True},
            {"type": "global", "title": "Pensieve"},
        ]
    },
}
_UI_APP_ONLY_META: dict[str, Any] = {
    "ui": {"visibility": ["app"]},
}

SERVER_INFO = {
    "name": "pensieve-agent",
    "version": "0.3.0",
}

DEFAULT_MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": APP_RESOURCE_URI,
        "name": "Pensieve 思考画板",
        "description": "IBIS 实时思考图谱交互画布（支持导入导出与对话上下文联动）",
        "mimeType": APP_RESOURCE_MIME,
        "_meta": {"ui": {"prefersBorder": False}},
    }
]

_STDOUT_LOCK = threading.Lock()
_MANIFEST_LOCK = threading.Lock()
_MANIFEST_STATE: dict[str, Any] = {
    "baseline_ready": False,
    "state_key": None,
    "tools": None,
    "resources": None,
    "manifest_version": None,
}

_LITE_STORE_INSTANCE: Any = None
_LITE_DATA_DIR: str | None = None


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_loopback_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in LOOPBACK_HOSTS


def _candidate_endpoint_files() -> list[Path]:
    candidates: list[Path] = []
    explicit = os.environ.get("PENSIEVE_ENDPOINT_FILE", "").strip()
    if explicit:
        candidates.append(Path(explicit))

    # 若脚本已被同步至 <data_dir>/bin/pensieve_agent.py，优先探测相邻的 agent-endpoint.json
    script_parent = Path(__file__).resolve().parent
    if script_parent.name == "bin":
        candidates.append(script_parent.parent / "agent-endpoint.json")

    if sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "Pensieve" / "local" / "agent-endpoint.json")
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(Path(appdata) / "Pensieve" / "local" / "agent-endpoint.json")
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        candidates.append(base / "Pensieve" / "local" / "agent-endpoint.json")

    deduped: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def discover_base_url() -> tuple[str, str]:
    """返回 (base_url, source_description)。"""
    env_url = os.environ.get("PENSIEVE_API_URL", "").strip().rstrip("/")
    if env_url:
        return env_url, "env:PENSIEVE_API_URL"

    for path in _candidate_endpoint_files():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            host = str(data.get("host") or "127.0.0.1").strip()
            port = int(data.get("port") or 0)
            pid = int(data.get("pid") or 0)
        except (OSError, ValueError, TypeError):
            continue
        if port <= 0 or port > 65535 or host.lower() not in LOOPBACK_HOSTS:
            continue
        if pid and not _pid_is_alive(pid):
            continue
        formatted_host = f"[{host}]" if ":" in host else host
        url = f"http://{formatted_host}:{port}"
        return url, f"endpoint_file:{path}"

    return DEFAULT_WEB_URL, "default_web"


def _read_token() -> str:
    return os.environ.get("PENSIEVE_AGENT_TOKEN", "").strip()


class BridgeError(RuntimeError):
    """桥接请求失败（网络不可达、令牌无效、权限不足或业务错误）。"""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _build_local_opener(url: str) -> urllib.request.OpenerDirector:
    # 本机回环请求强制绕过系统/SOCKS 代理，避免被外部代理截获导致超时或 502。
    if _is_loopback_url(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _extract_error_code(raw_body: str) -> str | None:
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            detail = parsed.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("code"), str):
                return detail["code"]
            if isinstance(parsed.get("code"), str):
                return parsed["code"]
    except ValueError:
        pass
    return None


def _format_http_error(status: int, raw_body: str) -> str:
    detail = raw_body.strip()
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict) and "detail" in parsed:
            inner = parsed["detail"]
            if isinstance(inner, dict):
                detail = str(inner.get("message") or inner.get("code") or inner)
            else:
                detail = str(inner)
    except ValueError:
        pass
    return f"HTTP {status}: {detail}" if detail else f"HTTP {status}"


def call_agent_api(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    token = _read_token()
    if not token:
        raise BridgeError("未设置环境变量 PENSIEVE_AGENT_TOKEN，请在 Pensieve「数据 → Agent 接入」中生成令牌。")
    base_url, source = discover_base_url()
    url = f"{base_url}{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    opener = _build_local_opener(url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise BridgeError(
            _format_http_error(exc.code, err_body),
            status=exc.code,
            code=_extract_error_code(err_body),
        ) from exc
    except urllib.error.URLError as exc:
        raise BridgeError(
            f"无法连接到 Pensieve 本地服务（{base_url}，来源：{source}）：{exc.reason}。"
            "请确认 Pensieve 桌面端或本地 Web 服务正在运行。"
        ) from exc
    except TimeoutError as exc:
        raise BridgeError(f"请求 Pensieve 超时（{timeout:.0f}s）：{url}") from exc

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise BridgeError(f"Pensieve 返回了非 JSON 响应：{raw[:300]}") from exc
    if not isinstance(parsed, dict):
        return {"result": parsed}
    return parsed


def _load_sibling_module(name: str, rel_candidates: tuple[str, ...]) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    base = Path(__file__).resolve().parent
    for rel in rel_candidates:
        candidate = (base / rel).resolve()
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(name, str(candidate))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                # Python 3.12 dataclass + postponed annotations 依赖 sys.modules 中存在当前模块
                sys.modules[name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(name, None)
                    raise
                return mod
    raise BridgeError(f"未找到依赖模块：{name}（已查找：{', '.join(rel_candidates)}）")


def _get_lite_store() -> Any:
    global _LITE_STORE_INSTANCE
    if _LITE_STORE_INSTANCE is None:
        mod = _load_sibling_module(
            "pensieve_lite_store",
            ("pensieve_lite_store.py", "../tools/pensieve_lite_store.py"),
        )
        _LITE_STORE_INSTANCE = mod.LiteBoardStore(mod.default_lite_db_path(_LITE_DATA_DIR))
    return _LITE_STORE_INSTANCE


def _get_thinking_io() -> Any:
    return _load_sibling_module(
        "pensieve_thinking_io",
        ("thinking_io.py", "../server/thinking_io.py"),
    )


def _locate_app_html() -> Path:
    override = os.environ.get("PENSIEVE_APP_HTML", "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file():
            return p
    base = Path(__file__).resolve().parent
    candidates = [
        base / "pensieve-app.html",
        base / "mcp-app" / "pensieve-app.html",
        base.parent / "tools" / "mcp-app" / "pensieve-app.html",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise BridgeError("未找到单文件 MCP App HTML（pensieve-app.html），请先执行 npm run build:mcp-app --prefix frontend。")


def _read_app_html() -> str:
    return _locate_app_html().read_text(encoding="utf-8")


def _can_reach_desktop_api() -> bool:
    """判断当前是否应走 Pensieve 桌面端主库（有令牌且地址可达/显式指定）。"""
    if not _read_token():
        return False
    env_url = os.environ.get("PENSIEVE_API_URL", "").strip()
    if env_url:
        return True
    for path in _candidate_endpoint_files():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
            port = int(data.get("port") or 0)
        except (OSError, ValueError, TypeError):
            continue
        if port > 0 and (not pid or _pid_is_alive(pid)):
            return True
    return False


# —— MCP 工具定义（标准 MCP Tools + MCP Apps SEP-1865 UI 扩展） ——————————


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "pensieve_open_board",
        "title": "Pensieve 思考画板",
        "description": "在右侧副栏打开 Pensieve 实时思考画板。所有参数可选（空参打开最近活跃画板）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；指定要打开的画板 ID"},
            },
            "additionalProperties": False,
        },
        "_meta": _UI_PANE_META,
    },
    {
        "name": "pensieve_push_cards",
        "title": "推送思考图谱卡片",
        "description": "由当前 Agent 直接提交结构化 IBIS 语义卡片 ops（upsert_node / upsert_edge / remove_node）新建或增量刷新思考画板并在右侧栏实时呈现。无需本地 SGLang 服务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；传则增量更新已有画板，不传则新建"},
                "title": {"type": "string", "description": "画板标题（最多 120 字）"},
                "body": {"type": "string", "description": "可选正文说明"},
                "replace_graph": {"type": "boolean", "description": "是否清空原图谱后重建，默认 false"},
                "ops": {
                    "type": "array",
                    "description": "图谱操作列表，每项含 op(upsert_node|upsert_edge|remove_node)、id、kind(issue|conclusion|formula|fact|action|option|pro|con|source|ghost_question)、label、parent_id、note、ai_review、latex、ref_doc_ids、quote 或 evidence",
                    "items": {"type": "object"},
                },
            },
            "required": ["ops"],
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_attach_reference",
        "title": "挂载论文或参考文献源节点",
        "description": "将本地 PDF/DOCX/XLSX/CSV/TSV/MD/TXT 文件（传 file_path）、已有收件箱 doc_id 或文本内容挂载到思考画板，沙箱提取原文并生成精确字符偏移分块与 source 文献源节点（支持侧边原文阅读器定位、划词深挖与卡片开卷追问）。不传 board_id 时自动新建思考画板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；目标思考画板 ID，不传则自动新建思考画板"},
                "board_title": {"type": "string", "description": "可选；自动新建思考画板时的标题（最多 120 字）"},
                "file_path": {"type": "string", "description": "可选；本机文献文件路径（支持 .pdf/.docx/.xlsx/.csv/.tsv/.md/.txt/.tex，上限 20MiB），由本地桥接器读取后上传"},
                "doc_id": {"type": "string", "description": "可选；直接绑定资料收件箱中已有的文档 ID"},
                "title": {"type": "string", "description": "可选；文献显示标题（最多 300 字）"},
                "content": {"type": "string", "description": "可选；直接传入文献纯文本或 Markdown 正文"},
                "filename": {"type": "string", "description": "可选；配合 content_base64 使用的文件名（如 paper.pdf）"},
                "content_base64": {"type": "string", "description": "可选；二进制文献 Base64 编码内容"},
                "kb_mode": {
                    "type": "string",
                    "enum": ["sidecar", "context", "off"],
                    "description": "收件箱知识库模式，默认 sidecar（旁路隔离，避免外部文献污染个人数据集与全局常驻上下文）",
                },
                "source_path": {"type": "string", "description": "可选；来源标记或论文链接说明"},
                "node_id": {"type": "string", "description": "可选；create_source_node=true 时指定新 source 节点 ID，false 时指定要绑定文献的已有节点 ID"},
                "parent_node_id": {"type": "string", "description": "可选；将新生成的 source 文献源节点挂载到该父节点下方"},
                "create_source_node": {"type": "boolean", "description": "是否在图谱中生成独立 source 文献源节点，默认 true"},
                "anchor_quote": {"type": "string", "description": "可选；高亮锚定的原文精确摘录片段"},
                "anchor_start": {"type": "integer", "minimum": 0, "description": "可选；摘录起始字符偏移"},
                "anchor_end": {"type": "integer", "minimum": 1, "description": "可选；摘录结束字符偏移"},
            },
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_get_context",
        "description": "获取 Pensieve 当前运行状态、模型能力、今日日记摘要、近期思考画板列表与资料收件箱最近文档。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "pensieve_read_board",
        "description": "读取指定思考画板的正文、最新检查点思考图谱（语义卡片与连线）以及挂载参考文献。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "思考画板 ID（如 board-xxxxxxxxxxxx）"},
            },
            "required": ["board_id"],
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_upsert_board",
        "description": "新建思考画板，或向已有思考画板追加/替换正文。最适合沉淀调研笔记、方案草稿与结构化思考内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；传则更新已有画板，不传则新建"},
                "title": {"type": "string", "description": "画板标题（最多 120 字）"},
                "body": {"type": "string", "description": "画板正文内容（最多 50000 字）"},
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "更新已有画板时的写入模式，默认 append（末尾追加）",
                },
                "mood": {"type": "string", "description": "可选心情标签"},
                "energy": {"type": "string", "description": "可选精力标签"},
            },
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_add_inbox",
        "description": "将外部资料或参考文本一步去重入库到 Pensieve 资料收件箱，并设置知识库模式（context/sidecar/off）。返回支持撤销的 batch_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "资料标题（最多 300 字）"},
                "content": {"type": "string", "description": "资料正文（最多 200000 字）"},
                "kb_mode": {
                    "type": "string",
                    "enum": ["context", "sidecar", "off"],
                    "description": "知识库模式：context（默认，常驻检索上下文）、sidecar（旁路参考）、off（仅归档）",
                },
                "source_path": {"type": "string", "description": "可选原始文件路径或来源标记"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pensieve_append_diary",
        "description": "向今日或指定日期的日记草稿末尾安全追加内容（保留已有采纳片段偏移）。可选触发提交整理，产出待本人确认的候选（不会直接污染个人数据集）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要追加的段落文本（最多 20000 字）"},
                "diary_date": {"type": "string", "description": "可选 YYYY-MM-DD 日期，默认今日"},
                "trigger_capture": {
                    "type": "boolean",
                    "description": "是否同时冻结修订并排队整理候选，默认 false",
                },
                "idempotency_key": {"type": "string", "description": "可选幂等键（trigger_capture=true 时使用）"},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pensieve_generate_cards",
        "description": "调用 Pensieve 思考图谱管线将文本或思考画板拆解为结构化 IBIS 语义卡片与连线（带原文证据切片与旁路参考提示）。传 persist_board_id 可同时保存为画板检查点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待拆解分析的文本"},
                "board_id": {"type": "string", "description": "可选；从指定画板读取正文与已有图谱"},
                "persist_board_id": {"type": "string", "description": "可选；将生成的卡片图谱作为新检查点落库到此画板（需要 write 权限）"},
                "topology_override": {
                    "type": "string",
                    "enum": [
                        "concept_hierarchy",
                        "causal_derivation",
                        "tradeoff_decision",
                        "action_breakdown",
                        "free_reflection",
                    ],
                    "description": "可选图谱拓扑覆盖（concept_hierarchy、causal_derivation、tradeoff_decision、action_breakdown、free_reflection）",
                },
                "mood": {"type": "string"},
                "energy": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_diverge_card",
        "description": "围绕思考图谱中的指定语义卡片进行定向发散推演，产出子卡片与连线。可选 persist=true 保存为新检查点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "思考画板 ID（与 current_graph 二选一）"},
                "target_node_id": {"type": "string", "description": "目标语义卡片 ID"},
                "prompt": {"type": "string", "description": "追问或发散方向说明"},
                "body": {"type": "string", "description": "可选正文上下文"},
                "current_graph": {"type": "object", "description": "可选内联图谱（未传 board_id 时必填）"},
                "mode": {
                    "type": "string",
                    "enum": ["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"],
                    "description": "发散模式，默认 drill_down",
                },
                "engine_tier": {
                    "type": "string",
                    "enum": ["local", "deep_api", "auto"],
                    "description": "推理档位，默认 local",
                },
                "persist": {"type": "boolean", "description": "是否落库为画板检查点（需要 write 权限），默认 false"},
                "extra_doc_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选额外挂载的收件箱文档 ID",
                },
            },
            "required": ["target_node_id"],
            "additionalProperties": False,
        },
        "_meta": _UI_BOARD_META,
    },
    {
        "name": "pensieve_summarize",
        "description": "对思考画板（先执行确定性图谱合流并隔离未确认候选与外部文献）或自由文本执行结构化 AI 总结，产出执行摘要、核心要点与行动项。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要总结的自由文本"},
                "board_id": {"type": "string", "description": "要合流并总结的思考画板 ID"},
                "style": {
                    "type": "string",
                    "enum": ["concise", "detailed", "action_oriented"],
                    "description": "总结粒度，默认 concise",
                },
                "include_reference_footnotes": {
                    "type": "boolean",
                    "description": "画板合流时是否保留文献脚注，默认 true",
                },
                "save_to_board_title": {
                    "type": "string",
                    "description": "可选；传标题则把总结结果另存为一张新思考画板（需要 write 权限）",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pensieve_capture_screenshot",
        "title": "Pensieve 截图与画板矢量快照",
        "description": "获取 Pensieve 桌面端主窗口实时截图（target='window'，需 screen 权限，返回 png/jpeg 图像块），或将指定思考画板渲染为矢量图（target='board', format='svg'，需 read 权限且离线可用）或高清位图（target='board', format='png'|'jpeg'）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["window", "board"],
                    "description": "抓取目标：window（当前桌面主窗口，默认）或 board（指定思考画板离屏渲染）",
                },
                "board_id": {
                    "type": "string",
                    "description": "target='board' 时必填的思考画板 ID",
                },
                "format": {
                    "type": "string",
                    "enum": ["png", "jpeg", "svg"],
                    "description": "输出格式：png（默认）、jpeg 或 svg（仅 target='board' 支持矢量图）",
                },
                "quality": {
                    "type": "integer",
                    "minimum": 50,
                    "maximum": 95,
                    "description": "JPEG 压缩质量（50–95，默认 85）",
                },
                "max_width": {
                    "type": "integer",
                    "minimum": 400,
                    "maximum": 2560,
                    "description": "位图最大宽度（像素，默认 1600）",
                },
                "scale": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2,
                    "description": "画板位图光栅化倍率（1 或 2，默认 2）",
                },
                "theme": {
                    "type": "string",
                    "enum": ["light", "dark"],
                    "description": "target='board' 渲染主题，默认 light",
                },
                "layout_mode": {
                    "type": "string",
                    "enum": ["vertical", "horizontal"],
                    "description": "target='board' 图谱布局方向，默认 vertical",
                },
                "include_candidates": {
                    "type": "boolean",
                    "description": "target='board' 时是否包含未采纳候选与盲点卡片，默认 false",
                },
            },
            "additionalProperties": False,
        },
    },
    # —— App-Only 工具（仅右侧栏 UI 调用，对大模型隐藏） ——————————
    {
        "name": "pensieve_app_list_boards",
        "description": "App-only: 列出当前思考画板与运行模式。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_read_board",
        "description": "App-only: 读取指定思考画板详情与图谱。",
        "inputSchema": {
            "type": "object",
            "properties": {"board_id": {"type": "string"}},
            "required": ["board_id"],
            "additionalProperties": False,
        },
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_save_graph",
        "description": "App-only: 即时保存画板图谱与坐标锁定。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "graph": {"type": "object"},
            },
            "required": ["graph"],
            "additionalProperties": False,
        },
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_import_board",
        "description": "App-only: 导入外部文件生成思考画板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "format": {"type": "string"},
                "content_text": {"type": "string"},
                "content_base64": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_export_board",
        "description": "App-only: 将思考画板导出为指定格式。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"},
                "format": {"type": "string"},
                "include_candidates": {"type": "boolean"},
            },
            "required": ["board_id", "format"],
            "additionalProperties": False,
        },
        "_meta": _UI_APP_ONLY_META,
    },
]


def _list_boards_unified() -> dict[str, Any]:
    if _can_reach_desktop_api():
        ctx = call_agent_api("GET", "/api/agent/v1/context")
        boards = ctx.get("recent_boards") or ctx.get("boards") or []
        return {"mode": "desktop", "boards": boards}
    return {"mode": "lite", "boards": _get_lite_store().list_boards()}


def _open_or_read_board_unified(board_id: str | None) -> dict[str, Any]:
    if _can_reach_desktop_api():
        if board_id:
            data = call_agent_api("GET", f"/api/agent/v1/boards/{quote(board_id, safe='')}")
            data["mode"] = "desktop"
            return data
        listed = _list_boards_unified()
        boards = listed["boards"]
        if boards:
            first_id = str(boards[0]["board_id"])
            data = call_agent_api("GET", f"/api/agent/v1/boards/{quote(first_id, safe='')}")
            data["mode"] = "desktop"
            data["boards"] = boards
            return data
        created = call_agent_api("POST", "/api/agent/v1/boards/upsert", {"title": "思考画板", "body": ""})
        created["mode"] = "desktop"
        created["graph"] = {"nodes": [], "edges": []}
        created["boards"] = [created["board"]]
        return created

    store = _get_lite_store()
    boards = store.list_boards()
    if board_id:
        found = store.get_board(board_id)
        if found is None:
            raise BridgeError(f"思考画板不存在：{board_id}")
        return {"mode": "lite", "boards": boards, **found}
    if boards:
        found = store.get_board(str(boards[0]["board_id"]))
        if found is not None:
            return {"mode": "lite", "boards": boards, **found}
    created = store.save_board(title="思考画板", body="", graph={"nodes": [], "edges": []})
    return {"mode": "lite", "boards": store.list_boards(), **created}


_MAX_LOCAL_REFERENCE_BYTES = 20 * 1024 * 1024
_MAX_LOCAL_REFERENCE_TEXT_CHARS = 1_000_000
_LOCAL_TEXT_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".tex", ".rst", ".json"})


def _hydrate_attach_reference_args(arguments: dict[str, Any]) -> dict[str, Any]:
    """在本地桥接进程内读取 file_path 并转换为受控载荷，避免服务端开放任意路径读取，也避免大模型上下文拼装大段 Base64。"""
    hydrated = dict(arguments)
    raw_content = hydrated.get("content")
    if isinstance(raw_content, str) and len(raw_content) > _MAX_LOCAL_REFERENCE_TEXT_CHARS:
        raise BridgeError(
            f"文献文本超过 {_MAX_LOCAL_REFERENCE_TEXT_CHARS:,} 字符上限（当前 {len(raw_content):,} 字符），请拆分后挂载"
        )
    raw_path = hydrated.pop("file_path", None)
    if raw_path is None or not str(raw_path).strip():
        return hydrated
    file_p = Path(str(raw_path).strip()).expanduser()
    if not file_p.exists() or not file_p.is_file():
        raise BridgeError(f"未找到本地文献文件：{file_p}")
    try:
        size = file_p.stat().st_size
    except OSError as exc:
        raise BridgeError(f"无法读取文献文件状态：{exc}") from exc
    if size <= 0:
        raise BridgeError(f"文献文件为空：{file_p.name}")
    if size > _MAX_LOCAL_REFERENCE_BYTES:
        raise BridgeError(f"文献文件超过 20 MiB 上限：{file_p.name}")
    try:
        raw_bytes = file_p.read_bytes()
    except OSError as exc:
        raise BridgeError(f"读取文献文件失败：{exc}") from exc

    hydrated.setdefault("filename", file_p.name)
    hydrated.setdefault("source_path", file_p.name)
    if not str(hydrated.get("title") or "").strip():
        hydrated["title"] = file_p.stem or file_p.name

    suffix = file_p.suffix.lower()
    if suffix in _LOCAL_TEXT_EXTENSIONS and not hydrated.get("content"):
        try:
            decoded = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise BridgeError(f"文本文件不是有效的 UTF-8 编码：{file_p.name}") from exc
        if "\0" in decoded or not decoded.strip():
            raise BridgeError(f"文本文件为空或包含二进制控制字符：{file_p.name}")
        if len(decoded) > _MAX_LOCAL_REFERENCE_TEXT_CHARS:
            raise BridgeError(
                f"文本文件超过 {_MAX_LOCAL_REFERENCE_TEXT_CHARS:,} 字符上限（当前 {len(decoded):,} 字符），请拆分后挂载：{file_p.name}"
            )
        hydrated["content"] = decoded
    elif not hydrated.get("content_base64") and not hydrated.get("content"):
        hydrated["content_base64"] = base64.b64encode(raw_bytes).decode("ascii")
    return hydrated


def _dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise BridgeError("工具参数必须是 JSON 对象")

    if name == "pensieve_open_board":
        bid = str(arguments.get("board_id") or "").strip() or None
        return _open_or_read_board_unified(bid)
    if name == "pensieve_attach_reference":
        hydrated = _hydrate_attach_reference_args(arguments)
        if _can_reach_desktop_api():
            res = call_agent_api("POST", "/api/agent/v1/references/attach", hydrated)
            res["mode"] = "desktop"
            return res
        store = _get_lite_store()
        try:
            return store.attach_reference(
                board_id=str(hydrated.get("board_id") or "").strip() or None,
                board_title=str(hydrated.get("board_title") or "").strip() or None,
                title=str(hydrated.get("title") or "").strip() or None,
                content=str(hydrated["content"]) if hydrated.get("content") is not None else None,
                filename=str(hydrated.get("filename") or "").strip() or None,
                content_base64=str(hydrated["content_base64"]) if hydrated.get("content_base64") is not None else None,
                kb_mode=str(hydrated.get("kb_mode") or "sidecar").strip(),
                source_path=str(hydrated.get("source_path") or "").strip() or None,
                node_id=str(hydrated.get("node_id") or "").strip() or None,
                parent_node_id=str(hydrated.get("parent_node_id") or "").strip() or None,
                create_source_node=bool(hydrated.get("create_source_node", True)),
                anchor_quote=str(hydrated.get("anchor_quote") or "").strip() or None,
                anchor_start=hydrated.get("anchor_start") if type(hydrated.get("anchor_start")) is int else None,
                anchor_end=hydrated.get("anchor_end") if type(hydrated.get("anchor_end")) is int else None,
            )
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
    if name == "pensieve_push_cards":
        ops = arguments.get("ops") or []
        if not isinstance(ops, list):
            raise BridgeError("ops 必须是数组")
        if _can_reach_desktop_api():
            res = call_agent_api("POST", "/api/agent/v1/boards/push-cards", arguments)
            res["mode"] = "desktop"
            return res
        store = _get_lite_store()
        saved = store.push_cards(
            board_id=str(arguments.get("board_id") or "").strip() or None,
            title=str(arguments.get("title") or "").strip() or None,
            body=str(arguments["body"]) if arguments.get("body") is not None else None,
            ops=ops,
            replace_graph=bool(arguments.get("replace_graph")),
        )
        saved["mode"] = "lite"
        saved["ok"] = True
        saved["boards"] = store.list_boards()
        return saved
    if name == "pensieve_app_list_boards":
        return _list_boards_unified()
    if name == "pensieve_app_read_board":
        bid = str(arguments.get("board_id") or "").strip()
        if not bid:
            raise BridgeError("缺少必填参数 board_id")
        return _open_or_read_board_unified(bid)
    if name == "pensieve_app_save_graph":
        graph = arguments.get("graph") if isinstance(arguments.get("graph"), dict) else {"nodes": [], "edges": []}
        bid = str(arguments.get("board_id") or "").strip() or None
        title = str(arguments.get("title") or "").strip() or None
        body_text = str(arguments["body"]) if arguments.get("body") is not None else None
        if _can_reach_desktop_api():
            ops: list[dict[str, Any]] = []
            for node in graph.get("nodes") or []:
                if isinstance(node, dict) and node.get("id"):
                    ops.append({"op": "upsert_node", **node})
            for edge in graph.get("edges") or []:
                if isinstance(edge, dict) and edge.get("from") and edge.get("to"):
                    ops.append({"op": "upsert_edge", **edge})
            res = call_agent_api(
                "POST",
                "/api/agent/v1/boards/push-cards",
                {
                    "board_id": bid,
                    "title": title,
                    "body": body_text,
                    "ops": ops,
                    "replace_graph": True,
                },
            )
            res["mode"] = "desktop"
            return res
        store = _get_lite_store()
        saved = store.save_board(board_id=bid, title=title, body=body_text, graph=graph)
        saved["mode"] = "lite"
        saved["ok"] = True
        saved["boards"] = store.list_boards()
        return saved
    if name == "pensieve_app_import_board":
        if _can_reach_desktop_api():
            res = call_agent_api("POST", "/api/agent/v1/boards/import", arguments)
            res["mode"] = "desktop"
            return res
        thinking_io = _get_thinking_io()
        try:
            imported = thinking_io.import_board_payload(
                filename=arguments.get("filename"),
                fmt=arguments.get("format"),
                content_text=arguments.get("content_text"),
                content_base64=arguments.get("content_base64"),
            )
        except Exception as exc:
            raise BridgeError(str(exc)) from exc
        store = _get_lite_store()
        saved = store.save_board(
            title=imported.title,
            body=imported.body,
            mood=imported.mood,
            energy=imported.energy,
            graph=imported.graph,
            metrics={"import_format": imported.source_format},
        )
        saved["mode"] = "lite"
        saved["ok"] = True
        saved["source_format"] = imported.source_format
        saved["boards"] = store.list_boards()
        return saved
    if name == "pensieve_app_export_board":
        bid = str(arguments.get("board_id") or "").strip()
        fmt = str(arguments.get("format") or "md").strip().lower()
        include_candidates = bool(arguments.get("include_candidates"))
        if not bid:
            raise BridgeError("缺少必填参数 board_id")
        if _can_reach_desktop_api():
            return call_agent_api(
                "GET",
                f"/api/agent/v1/boards/{quote(bid, safe='')}/export?format={quote(fmt, safe='')}&include_candidates={'true' if include_candidates else 'false'}",
            )
        store = _get_lite_store()
        found = store.get_board(bid)
        if found is None:
            raise BridgeError(f"思考画板不存在：{bid}")
        thinking_io = _get_thinking_io()
        try:
            data, mime, filename = thinking_io.export_board_payload(
                fmt=fmt,
                board_id=bid,
                title=str(found["board"].get("title") or "思考画板"),
                body=str(found["board"].get("body") or ""),
                graph=found["graph"],
                mood=found["board"].get("mood"),
                energy=found["board"].get("energy"),
                include_candidates=include_candidates or (fmt == "json"),
            )
        except Exception as exc:
            raise BridgeError(str(exc)) from exc
        return {
            "ok": True,
            "board_id": bid,
            "format": fmt,
            "filename": filename,
            "mime_type": mime,
            "content_base64": base64.b64encode(data).decode("ascii"),
            "content_text": None if fmt == "xmind" else data.decode("utf-8"),
        }

    if name == "pensieve_get_context":
        return call_agent_api("GET", "/api/agent/v1/context")
    if name == "pensieve_read_board":
        board_id = str(arguments.get("board_id") or "").strip()
        if not board_id:
            raise BridgeError("缺少必填参数 board_id")
        return call_agent_api("GET", f"/api/agent/v1/boards/{quote(board_id, safe='')}")
    if name == "pensieve_upsert_board":
        res = call_agent_api("POST", "/api/agent/v1/boards/upsert", arguments)
        if isinstance(res, dict) and "graph" not in res:
            board_obj = res.get("board") if isinstance(res.get("board"), dict) else None
            bid = str(board_obj.get("board_id") or "").strip() if board_obj else ""
            if bid and not res.get("created"):
                try:
                    detail = call_agent_api("GET", f"/api/agent/v1/boards/{quote(bid, safe='')}")
                    res["graph"] = detail.get("graph") or {"nodes": [], "edges": []}
                    res.setdefault("checkpoint_id", detail.get("active_ckpt_id"))
                except BridgeError:
                    res["graph"] = {"nodes": [], "edges": []}
                    res.setdefault("checkpoint_id", None)
            else:
                res["graph"] = {"nodes": [], "edges": []}
                res.setdefault("checkpoint_id", None)
        return res
    if name == "pensieve_add_inbox":
        return call_agent_api("POST", "/api/agent/v1/inbox/add", arguments)
    if name == "pensieve_append_diary":
        return call_agent_api("POST", "/api/agent/v1/diaries/append", arguments)
    if name == "pensieve_generate_cards":
        res = call_agent_api("POST", "/api/agent/v1/thinking/generate-cards", arguments)
        if isinstance(res, dict):
            res.setdefault("graph", {"nodes": list(res.get("nodes") or []), "edges": list(res.get("edges") or [])})
            res.setdefault("checkpoint_id", res.get("ckpt_id"))
            res.setdefault("mode", "desktop")
        return res
    if name == "pensieve_diverge_card":
        res = call_agent_api("POST", "/api/agent/v1/thinking/diverge-card", arguments)
        if isinstance(res, dict):
            res.setdefault("graph", {"nodes": list(res.get("nodes") or []), "edges": list(res.get("edges") or [])})
            res.setdefault("checkpoint_id", res.get("ckpt_id"))
            res.setdefault("mode", "desktop")
        return res
    if name == "pensieve_summarize":
        return call_agent_api("POST", "/api/agent/v1/thinking/summarize", arguments)
    if name == "pensieve_capture_screenshot":
        target = str(arguments.get("target") or "window").strip().lower()
        fmt = str(arguments.get("format") or "png").strip().lower()
        if target == "board" and fmt == "svg" and not _can_reach_desktop_api():
            bid = str(arguments.get("board_id") or "").strip()
            if not bid:
                raise BridgeError("target='board' 时必须提供 board_id")
            store = _get_lite_store()
            found = store.get_board(bid)
            if found is None:
                raise BridgeError(f"思考画板不存在：{bid}")
            thinking_io = _get_thinking_io()
            layout_mode = str(arguments.get("layout_mode") or "vertical").strip().lower()
            if layout_mode not in ("vertical", "horizontal"):
                layout_mode = "vertical"
            theme = str(arguments.get("theme") or "light").strip().lower()
            dark = theme == "dark"
            svg_markup, width, height = thinking_io.render_board_svg(
                title=str(found["board"].get("title") or "思考画板"),
                graph=found["graph"],
                include_candidates=bool(arguments.get("include_candidates")),
                layout_mode=layout_mode,
                dark=dark,
            )
            return {
                "ok": True,
                "mode": "lite",
                "target": "board",
                "board_id": bid,
                "format": "svg",
                "mime_type": "image/svg+xml",
                "width": width,
                "height": height,
                "bytes": len(svg_markup.encode("utf-8")),
                "route": f"/write?board={bid}",
                "theme": "dark" if dark else "light",
                "window_state": None,
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "image_base64": None,
                "svg": svg_markup,
            }
        return call_agent_api("POST", "/api/agent/v1/screenshot", arguments)
    raise BridgeError(f"未知工具：{name}")


# —— MCP stdio JSON-RPC 2.0 服务端（动态发现 + 无感热通知） ————————


def _write_rpc(message: dict[str, Any]) -> None:
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(encoded)
        sys.stdout.flush()


def _write_notification(method: str, params: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    _write_rpc(payload)


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _fetch_remote_manifest(timeout: float = 5.0) -> dict[str, Any] | None:
    """桌面端在线时拉取后端权威 MCP 清单；旧版后端或离线时返回 None 并平滑回退内置清单。"""
    if not _can_reach_desktop_api():
        return None
    try:
        data = call_agent_api("GET", "/api/agent/v1/mcp/manifest", timeout=timeout)
    except BridgeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        return None
    return data


def _refresh_manifest_snapshot(*, emit_notifications: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """刷新内存中的工具/资源清单缓存；检测到版本或模式切换时按需推送 MCP list_changed 通知。"""
    remote = _fetch_remote_manifest()
    if remote is not None:
        tools = list(remote["tools"])
        resources = list(remote["resources"]) if isinstance(remote.get("resources"), list) else list(DEFAULT_MCP_RESOURCES)
        version = str(remote.get("manifest_version") or "")
        next_key: tuple[str, str] = ("desktop", version)
    else:
        tools = list(MCP_TOOLS)
        resources = list(DEFAULT_MCP_RESOURCES)
        version = None
        next_key = ("lite", "builtin")

    should_notify = False
    with _MANIFEST_LOCK:
        prev_key = _MANIFEST_STATE["state_key"]
        baseline_ready = bool(_MANIFEST_STATE["baseline_ready"])
        if baseline_ready and prev_key != next_key:
            should_notify = True
        _MANIFEST_STATE["baseline_ready"] = True
        _MANIFEST_STATE["state_key"] = next_key
        _MANIFEST_STATE["tools"] = tools
        _MANIFEST_STATE["resources"] = resources
        _MANIFEST_STATE["manifest_version"] = version

    if emit_notifications and should_notify:
        _write_notification("notifications/tools/list_changed")
        _write_notification("notifications/resources/list_changed")
    return tools, resources


def _read_board_html_dynamic() -> str:
    """桌面端在线时优先从后端拉取最新 MCP App HTML，失败时平滑回退本地内置单文件。"""
    if _can_reach_desktop_api():
        try:
            data = call_agent_api("GET", "/api/agent/v1/mcp/resources/board-html", timeout=10.0)
            html = data.get("html")
            if isinstance(html, str) and html.strip():
                return html
        except BridgeError:
            pass
    return _read_app_html()


def _resolve_watch_interval() -> float:
    raw = os.environ.get("PENSIEVE_MCP_WATCH_INTERVAL", "3.0").strip()
    try:
        return float(raw)
    except ValueError:
        return 3.0


def _start_manifest_watcher(stop_event: threading.Event) -> threading.Thread | None:
    interval = _resolve_watch_interval()
    if interval <= 0:
        return None

    def _loop() -> None:
        while not stop_event.wait(interval):
            try:
                _refresh_manifest_snapshot(emit_notifications=True)
            except Exception:
                # 后台轮询异常绝不能影响主 stdio 通道
                continue

    thread = threading.Thread(target=_loop, name="pensieve-mcp-watcher", daemon=True)
    thread.start()
    return thread


def _is_tool_result_error(result: Any) -> bool:
    """仅根据结构化完成态字段判断工具结果是否为错误，绝不解析自然语言错误文案。"""
    if not isinstance(result, dict):
        return False
    reason = result.get("completion_reason")
    if isinstance(reason, str) and reason:
        if reason in ("failed", "cancelled"):
            return True
        if reason in ("completed", "skipped"):
            return result.get("ok") is False
        return True
    if isinstance(result.get("ok"), bool):
        return not result["ok"]
    return False


def _call_mcp_tool_unified(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """优先透传至后端统一 MCP 执行入口（新工具免升级安装端）；旧版后端或离线时平滑回退本地分发。"""
    if not isinstance(arguments, dict):
        raise BridgeError("工具参数必须是 JSON 对象")

    effective_args = (
        _hydrate_attach_reference_args(arguments)
        if tool_name == "pensieve_attach_reference"
        else arguments
    )

    if _can_reach_desktop_api():
        try:
            remote = call_agent_api(
                "POST",
                "/api/agent/v1/mcp/call",
                {"name": tool_name, "arguments": effective_args},
            )
            content = remote.get("content")
            if isinstance(content, list):
                structured = remote.get("structured_content")
                is_error = (
                    bool(remote.get("is_error"))
                    or (remote.get("ok") is False)
                    or _is_tool_result_error(structured)
                )
                payload: dict[str, Any] = {
                    "content": content,
                    "isError": is_error,
                }
                if structured is not None:
                    payload["structuredContent"] = structured
                return payload
        except BridgeError as exc:
            # 仅当旧版后端尚未提供 /api/agent/v1/mcp/call（404 且非 unknown_mcp_tool）时回退
            if not (exc.status == 404 and exc.code != "unknown_mcp_tool"):
                raise

    result = _dispatch_tool(tool_name, arguments)
    return _build_mcp_tool_result(tool_name, result)


def _build_mcp_tool_result(tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    is_error = _is_tool_result_error(result)
    if tool_name == "pensieve_capture_screenshot" and isinstance(result.get("image_base64"), str) and result["image_base64"]:
        mime_type = str(result.get("mime_type") or "image/png")
        image_b64 = result["image_base64"]
        meta = {key: value for key, value in result.items() if key != "image_base64"}
        return {
            "content": [
                {
                    "type": "image",
                    "data": image_b64,
                    "mimeType": mime_type,
                },
                {
                    "type": "text",
                    "text": json.dumps(meta, ensure_ascii=False, indent=2),
                },
            ],
            "structuredContent": meta,
            "isError": is_error,
        }
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(result, ensure_ascii=False, indent=2),
            }
        ],
        "structuredContent": result,
        "isError": is_error,
    }


def run_mcp_stdio() -> int:
    _configure_stdio_utf8()
    stop_event = threading.Event()
    watcher: threading.Thread | None = None
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
                _write_rpc(_rpc_error(None, -32700, f"JSON 解析失败：{exc}"))
                continue
            if not isinstance(msg, dict):
                _write_rpc(_rpc_error(None, -32600, "无效的 JSON-RPC 请求"))
                continue

            method = msg.get("method")
            has_id = "id" in msg
            msg_id = msg.get("id")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

            # Notification（无 id）：按 JSON-RPC 2.0 约定不回包
            if not has_id:
                continue

            if method == "initialize":
                requested = str(params.get("protocolVersion") or "")
                version = requested if requested in MCP_SUPPORTED_VERSIONS else "2025-03-26"
                _write_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "protocolVersion": version,
                            "capabilities": {
                                "tools": {"listChanged": True},
                                "resources": {"listChanged": True},
                            },
                            "serverInfo": SERVER_INFO,
                        },
                    }
                )
                if watcher is None:
                    watcher = _start_manifest_watcher(stop_event)
                continue

            if method == "ping":
                _write_rpc({"jsonrpc": "2.0", "id": msg_id, "result": {}})
                continue

            if method == "resources/list":
                _, resources = _refresh_manifest_snapshot(emit_notifications=False)
                _write_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"resources": resources},
                    }
                )
                continue

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_RESOURCE_URI:
                    _write_rpc(_rpc_error(msg_id, -32002, f"未找到资源：{uri}"))
                    continue
                try:
                    html_text = _read_board_html_dynamic()
                    _write_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": {
                                "contents": [
                                    {
                                        "uri": APP_RESOURCE_URI,
                                        "mimeType": APP_RESOURCE_MIME,
                                        "text": html_text,
                                        "_meta": {"ui": {"prefersBorder": False}},
                                    }
                                ]
                            },
                        }
                    )
                except BridgeError as exc:
                    _write_rpc(_rpc_error(msg_id, -32000, str(exc)))
                continue

            if method == "tools/list":
                tools, _ = _refresh_manifest_snapshot(emit_notifications=False)
                _write_rpc({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools}})
                continue

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                try:
                    call_result = _call_mcp_tool_unified(tool_name, arguments)
                    _write_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": call_result,
                        }
                    )
                except BridgeError as exc:
                    _write_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": {
                                "content": [{"type": "text", "text": str(exc)}],
                                "isError": True,
                            },
                        }
                    )
                continue

            _write_rpc(_rpc_error(msg_id, -32601, f"不支持的方法：{method}"))
    finally:
        stop_event.set()
        if watcher is not None:
            watcher.join(timeout=1.0)
    return 0


# —— CLI 辅助与子命令 ————————————————————————————————


def _read_text_arg(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    return value


def _locate_skill_file() -> Path:
    candidates = [
        Path(__file__).resolve().parent / "claude-skill" / "SKILL.md",
        Path(__file__).resolve().parent.parent / "tools" / "claude-skill" / "SKILL.md",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise BridgeError("未找到 claude-skill/SKILL.md 文件")


def _install_skill(target_dir: str | None) -> dict[str, Any]:
    src = _locate_skill_file()
    dst_dir = Path(target_dir).expanduser() if target_dir else (Path.home() / ".claude" / "skills" / "pensieve")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / "SKILL.md"
    dst.write_bytes(src.read_bytes())
    return {"ok": True, "source": str(src), "installed_to": str(dst)}


def _run_doctor() -> dict[str, Any]:
    base_url, source = discover_base_url()
    token_configured = bool(_read_token())
    report: dict[str, Any] = {
        "base_url": base_url,
        "discovery_source": source,
        "token_configured": token_configured,
        "endpoint_files_checked": [str(p) for p in _candidate_endpoint_files()],
    }
    if token_configured:
        try:
            ctx = call_agent_api("GET", "/api/agent/v1/context", timeout=10.0)
            report["ok"] = True
            report["token_label"] = ctx.get("token_label")
            report["scopes"] = ctx.get("scopes")
            report["capabilities"] = ctx.get("capabilities")
        except BridgeError as exc:
            report["ok"] = False
            report["error"] = str(exc)
    else:
        report["ok"] = False
        report["error"] = "未设置 PENSIEVE_AGENT_TOKEN"
    return report


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pensieve Agent 零依赖 MCP stdio / CLI 桥接器")
    sub = parser.add_subparsers(dest="command", required=True)

    mcp_p = sub.add_parser("mcp", help="启动 MCP stdio 服务（供 Antigravity / Codex / Claude Code 挂载）")
    mcp_p.add_argument("--data-dir", help="独立插件 SQLite 数据目录（默认 ~/.pensieve）")
    sub.add_parser("doctor", help="检查本地端口发现、令牌状态与服务连通性")

    skill_p = sub.add_parser("install-skill", help="将 Pensieve Skill 安装到 Claude Code 技能目录")
    skill_p.add_argument("--target", help="目标目录（默认 ~/.claude/skills/pensieve）")

    sub.add_parser("context", help="读取当前上下文与活跃画板/收件箱摘要")

    rb = sub.add_parser("read-board", help="读取指定思考画板详情与最新图谱")
    rb.add_argument("board_id", help="思考画板 ID")

    ub = sub.add_parser("upsert-board", help="新建或追加/替换思考画板正文")
    ub.add_argument("--board-id", help="已有画板 ID（不传则新建）")
    ub.add_argument("--title", help="画板标题")
    ub.add_argument("--body", help="正文内容；传 - 从 stdin 读取")
    ub.add_argument("--mode", choices=("append", "replace"), default="append")
    ub.add_argument("--mood")
    ub.add_argument("--energy")

    ai = sub.add_parser("add-inbox", help="投递文本到资料收件箱（自动去重）")
    ai.add_argument("--title", required=True)
    ai.add_argument("--content", required=True, help="资料正文；传 - 从 stdin 读取")
    ai.add_argument("--kb-mode", choices=("context", "sidecar", "off"), default="context")
    ai.add_argument("--source-path")

    ar = sub.add_parser("attach-reference", help="挂载本地 PDF/Office/文本文件为思考画板文献源节点")
    ar.add_argument("--board-id", help="目标思考画板 ID（不传则自动新建）")
    ar.add_argument("--board-title", help="自动新建思考画板时的标题")
    ar.add_argument("--file", dest="file_path", help="本机文献路径（如 /tmp/paper.pdf）")
    ar.add_argument("--doc-id", help="已有资料收件箱文档 ID")
    ar.add_argument("--title", help="文献标题")
    ar.add_argument("--content", help="文献纯文本正文；传 - 从 stdin 读取")
    ar.add_argument("--kb-mode", choices=("sidecar", "context", "off"), default="sidecar")
    ar.add_argument("--source-path", help="来源标记或链接说明")
    ar.add_argument("--node-id", help="指定新 source 节点 ID 或目标已有节点 ID")
    ar.add_argument("--parent-node-id", help="挂载到指定父节点下方")
    ar.add_argument("--no-source-node", action="store_true", help="仅将文献附加到已有 node-id，不新建 source 节点")
    ar.add_argument("--anchor-quote", help="锚定的原文精确摘录")

    ad = sub.add_parser("append-diary", help="向今日或指定日期日记草稿末尾追加内容")
    ad.add_argument("--content", required=True, help="追加段落；传 - 从 stdin 读取")
    ad.add_argument("--date", dest="diary_date", help="YYYY-MM-DD，默认今日")
    ad.add_argument("--trigger-capture", action="store_true")
    ad.add_argument("--idempotency-key")

    gc = sub.add_parser("generate-cards", help="调用 AI 生成 IBIS 语义卡片与图谱")
    gc.add_argument("--text", help="待拆解文本；传 - 从 stdin 读取")
    gc.add_argument("--board-id", help="读取正文的来源画板 ID")
    gc.add_argument("--persist-board-id", help="将结果落库为检查点的目标画板 ID")
    gc.add_argument("--topology")

    dc = sub.add_parser("diverge-card", help="围绕指定语义卡片发散子卡片")
    dc.add_argument("--board-id", help="思考画板 ID")
    dc.add_argument("--target-node-id", required=True)
    dc.add_argument("--prompt", default="")
    dc.add_argument("--mode", choices=("free_prompt", "drill_down", "challenge", "actionize", "broad_explore"), default="drill_down")
    dc.add_argument("--engine-tier", choices=("local", "deep_api", "auto"), default="local")
    dc.add_argument("--persist", action="store_true")

    sm = sub.add_parser("summarize", help="对思考画板或自由文本执行结构化总结")
    sm.add_argument("--text", help="待总结文本；传 - 从 stdin 读取")
    sm.add_argument("--board-id", help="思考画板 ID")
    sm.add_argument("--style", choices=("concise", "detailed", "action_oriented"), default="concise")
    sm.add_argument("--no-footnotes", action="store_true")
    sm.add_argument("--save-to-board-title")

    sc = sub.add_parser("screenshot", help="抓取桌面端窗口截图或导出思考画板矢量/位图快照")
    sc.add_argument("--target", choices=("window", "board"), default="window")
    sc.add_argument("--board-id", help="target=board 时的思考画板 ID")
    sc.add_argument("--format", choices=("png", "jpeg", "svg"), default="png")
    sc.add_argument("--quality", type=int, default=85)
    sc.add_argument("--max-width", type=int, default=1600)
    sc.add_argument("--scale", type=int, choices=(1, 2), default=2)
    sc.add_argument("--theme", choices=("light", "dark"), default="light")
    sc.add_argument("--layout", dest="layout_mode", choices=("vertical", "horizontal"), default="vertical")
    sc.add_argument("--include-candidates", action="store_true")
    sc.add_argument("--out", help="可选；将解码后的 PNG/JPEG/SVG 直接保存到本地文件，stdout 仅输出元数据")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "mcp":
        global _LITE_DATA_DIR
        if getattr(args, "data_dir", None):
            _LITE_DATA_DIR = str(args.data_dir)
        return run_mcp_stdio()

    try:
        if args.command == "doctor":
            report = _run_doctor()
            _print_json(report)
            return 0 if report.get("ok") else 1
        if args.command == "install-skill":
            _print_json(_install_skill(args.target))
            return 0
        if args.command == "context":
            _print_json(_dispatch_tool("pensieve_get_context", {}))
            return 0
        if args.command == "read-board":
            _print_json(_dispatch_tool("pensieve_read_board", {"board_id": args.board_id}))
            return 0
        if args.command == "upsert-board":
            payload: dict[str, Any] = {"mode": args.mode}
            if args.board_id is not None:
                payload["board_id"] = args.board_id
            if args.title is not None:
                payload["title"] = args.title
            if args.body is not None:
                payload["body"] = _read_text_arg(args.body) or ""
            if args.mood is not None:
                payload["mood"] = args.mood
            if args.energy is not None:
                payload["energy"] = args.energy
            _print_json(_dispatch_tool("pensieve_upsert_board", payload))
            return 0
        if args.command == "add-inbox":
            payload = {
                "title": args.title,
                "content": _read_text_arg(args.content) or "",
                "kb_mode": args.kb_mode,
            }
            if args.source_path:
                payload["source_path"] = args.source_path
            _print_json(_dispatch_tool("pensieve_add_inbox", payload))
            return 0
        if args.command == "attach-reference":
            payload = {
                "kb_mode": args.kb_mode,
                "create_source_node": not bool(args.no_source_node),
            }
            if args.board_id:
                payload["board_id"] = args.board_id
            if args.board_title:
                payload["board_title"] = args.board_title
            if args.file_path:
                payload["file_path"] = args.file_path
            if args.doc_id:
                payload["doc_id"] = args.doc_id
            if args.title:
                payload["title"] = args.title
            if args.content is not None:
                payload["content"] = _read_text_arg(args.content) or ""
            if args.source_path:
                payload["source_path"] = args.source_path
            if args.node_id:
                payload["node_id"] = args.node_id
            if args.parent_node_id:
                payload["parent_node_id"] = args.parent_node_id
            if args.anchor_quote:
                payload["anchor_quote"] = args.anchor_quote
            _print_json(_dispatch_tool("pensieve_attach_reference", payload))
            return 0
        if args.command == "append-diary":
            payload = {
                "content": _read_text_arg(args.content) or "",
                "trigger_capture": bool(args.trigger_capture),
            }
            if args.diary_date:
                payload["diary_date"] = args.diary_date
            if args.idempotency_key:
                payload["idempotency_key"] = args.idempotency_key
            _print_json(_dispatch_tool("pensieve_append_diary", payload))
            return 0
        if args.command == "generate-cards":
            payload = {}
            if args.text is not None:
                payload["text"] = _read_text_arg(args.text) or ""
            if args.board_id:
                payload["board_id"] = args.board_id
            if args.persist_board_id:
                payload["persist_board_id"] = args.persist_board_id
            if args.topology:
                payload["topology_override"] = args.topology
            _print_json(_dispatch_tool("pensieve_generate_cards", payload))
            return 0
        if args.command == "diverge-card":
            payload = {
                "target_node_id": args.target_node_id,
                "prompt": args.prompt,
                "mode": args.mode,
                "engine_tier": args.engine_tier,
                "persist": bool(args.persist),
            }
            if args.board_id:
                payload["board_id"] = args.board_id
            _print_json(_dispatch_tool("pensieve_diverge_card", payload))
            return 0
        if args.command == "summarize":
            payload = {
                "style": args.style,
                "include_reference_footnotes": not bool(args.no_footnotes),
            }
            if args.text is not None:
                payload["text"] = _read_text_arg(args.text) or ""
            if args.board_id:
                payload["board_id"] = args.board_id
            if args.save_to_board_title:
                payload["save_to_board_title"] = args.save_to_board_title
            _print_json(_dispatch_tool("pensieve_summarize", payload))
            return 0
        if args.command == "screenshot":
            payload = {
                "target": args.target,
                "format": args.format,
                "quality": args.quality,
                "max_width": args.max_width,
                "scale": args.scale,
                "theme": args.theme,
                "layout_mode": args.layout_mode,
                "include_candidates": bool(args.include_candidates),
            }
            if args.board_id:
                payload["board_id"] = args.board_id
            result = _dispatch_tool("pensieve_capture_screenshot", payload)
            if args.out:
                out_path = Path(args.out).expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if result.get("format") == "svg" and isinstance(result.get("svg"), str):
                    out_path.write_text(result["svg"], encoding="utf-8")
                    meta = {k: v for k, v in result.items() if k != "svg"}
                elif isinstance(result.get("image_base64"), str):
                    out_path.write_bytes(base64.b64decode(result["image_base64"]))
                    meta = {k: v for k, v in result.items() if k != "image_base64"}
                else:
                    raise BridgeError("截图响应未包含可保存的图像或矢量图内容")
                meta["saved_to"] = str(out_path)
                _print_json(meta)
            else:
                _print_json(result)
            return 0
        parser.error(f"未知子命令：{args.command}")
    except BridgeError as exc:
        sys.stderr.write(f"Pensieve Agent Error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
