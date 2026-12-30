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
import re
import sys
import threading
import time
from typing import Any
import urllib.error
from urllib.parse import quote, unquote, urlparse
import urllib.request

MCP_SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_WEB_URL = "http://127.0.0.1:8095"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HTTP_TIMEOUT_SECONDS = 120.0
APP_RESOURCE_URI = "ui://pensieve/board.html"
APP_RESOURCE_MIME = "text/html;profile=mcp-app"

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

_ANNOTATIONS_READ_ONLY: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANNOTATIONS_LOCAL_SAFE_WRITE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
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
_DESKTOP_FALLBACK_LOCK = threading.Lock()
_DESKTOP_FALLBACK_COOLDOWN: tuple[str, float] | None = None
_DESKTOP_FALLBACK_TTL_SECONDS = 30.0

_LITE_CAPABLE_MCP_TOOLS = frozenset(
    {
        "pensieve_open_board",
        "pensieve_push_cards",
        "pensieve_triage_diagnostic",
        "pensieve_attach_reference",
        "pensieve_get_context",
        "pensieve_read_board",
        "pensieve_search_knowledge",
        "pensieve_upsert_board",
        "pensieve_add_inbox",
        "pensieve_app_list_boards",
        "pensieve_app_read_board",
        "pensieve_app_save_graph",
        "pensieve_app_save_to_inbox",
        "pensieve_app_triage_diagnostic",
        "pensieve_app_import_board",
        "pensieve_app_export_board",
        "pensieve_app_search_knowledge",
        "pensieve_app_read_reference",
        "pensieve_app_get_parallel_status",
        "pensieve_app_set_parallel_mode",
    }
)
_CLIENT_ROOTS_LOCK = threading.Lock()
_CLIENT_WORKSPACE_ROOTS: list[str] = []

_PARALLEL_SESSION_BOARD_ID_RE = re.compile(r"^board-ag-[0-9a-f]{12}$")

_SOURCE_ANCHOR_PATH_RE = re.compile(
    r"(?:^|[\s(`\"'【\[（,，;；：、。｜|>])"
    r"((?:/|[A-Za-z]:[\\/])?[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\."
    r"(?:tsx|ts|jsx|js|mjs|cjs|mts|cts|pyi|py|go|rs|java|kts|kt|swift|cxx|cpp|cc|c|hpp|h|cs|rb|php|vue|svelte|astro|sql|proto|graphql|gql|toml|yaml|yml|jsonc|json|scss|less|css|html|mdx|md|bash|zsh|sh|cmake)"
    r"(?![A-Za-z0-9_]))"
)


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


def _is_plugin_lite_fallback_eligible(tool_name: str, arguments: dict[str, Any]) -> bool:
    if not _LITE_DATA_DIR or os.environ.get("PENSIEVE_API_URL", "").strip():
        return False
    if tool_name in _LITE_CAPABLE_MCP_TOOLS:
        return True
    if tool_name == "pensieve_capture_screenshot":
        target = str(arguments.get("target") or "window").strip().lower()
        fmt = str(arguments.get("format") or "png").strip().lower()
        return target == "board" and fmt == "svg"
    return False


def _mark_desktop_fallback_cooldown() -> None:
    global _DESKTOP_FALLBACK_COOLDOWN
    tok = _read_token()
    if not tok:
        return
    with _DESKTOP_FALLBACK_LOCK:
        _DESKTOP_FALLBACK_COOLDOWN = (tok, time.monotonic() + _DESKTOP_FALLBACK_TTL_SECONDS)


def _is_desktop_fallback_cooling_down(tok: str) -> bool:
    if not _LITE_DATA_DIR or os.environ.get("PENSIEVE_API_URL", "").strip():
        return False
    with _DESKTOP_FALLBACK_LOCK:
        entry = _DESKTOP_FALLBACK_COOLDOWN
        if entry is None:
            return False
        cached_tok, until_ts = entry
        if cached_tok == tok and time.monotonic() < until_ts:
            return True
    return False


def _can_reach_desktop_api() -> bool:
    """判断当前是否应走 Pensieve 桌面端主库（有令牌且地址可达/显式指定）。"""
    tok = _read_token()
    if not tok:
        return False
    if _is_desktop_fallback_cooling_down(tok):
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
        "description": "在右侧副栏打开或实时增量更新 Pensieve 思考画板。所有参数可选（空参打开最近活跃画板；传入 ops / title / body 可一步打开并在右侧栏流式实时生成语义卡片，无需再额外调用 pensieve_push_cards）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；指定要打开或增量更新的画板 ID（传入 ops 且不传 board_id 时新建画板）"},
                "title": {"type": "string", "description": "可选；新建或更新画板时的标题（最多 120 字）"},
                "body": {"type": "string", "description": "可选；画板正文说明"},
                "workspace_root": {"type": "string", "description": "可选；当前代码工作区根目录绝对路径，用于卡片源码锚点一键跳转打开文件"},
                "replace_graph": {"type": "boolean", "description": "可选；传入 ops 时是否清空原图谱后重建，默认 false"},
                "ops": {
                    "type": "array",
                    "description": "可选；图谱操作列表，支持流式渐进渲染，每项含 op(upsert_node|upsert_edge|remove_node)、id、kind(issue|conclusion|formula|fact|action|option|pro|con|source|ghost_question)、卡片顶部定位大标题 tag(2-6字纯文本，必填推荐，不含 Emoji)、可选排障状态 dev_status(open|investigating|located|verified|pitfall)、高可读性结论判断正文 label(15-60字清晰人话判断，严禁粘贴原始终端日志/时间戳/JSON)、parent_id、note(1-3条精炼依据与 file:line 锚点，严禁堆砌大段日志原文)、ai_review、latex、ref_doc_ids、quote 或 evidence",
                    "items": {"type": "object"},
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
                "workspace_root": {"type": "string", "description": "可选；当前代码工作区根目录绝对路径，用于卡片源码锚点一键跳转打开文件"},
                "replace_graph": {"type": "boolean", "description": "是否清空原图谱后重建，默认 false"},
                "ops": {
                    "type": "array",
                    "description": "图谱操作列表，每项含 op(upsert_node|upsert_edge|remove_node)、id、kind(issue|conclusion|formula|fact|action|option|pro|con|source|ghost_question)、卡片顶部定位大标题 tag(2-6字纯文本，必填推荐，不含 Emoji)、可选排障状态 dev_status(open|investigating|located|verified|pitfall)、高可读性结论判断正文 label(15-60字清晰人话判断，严禁粘贴原始终端日志/时间戳/JSON)、parent_id、note(1-3条精炼依据与 file:line 锚点，严禁堆砌大段日志原文)、ai_review、latex、ref_doc_ids、quote 或 evidence",
                    "items": {"type": "object"},
                },
            },
            "required": ["ops"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_triage_diagnostic",
        "title": "零模型拆解报错堆栈与 Diff 因果树",
        "description": "毫秒级（零 LLM / 零 SGLang 依赖）将 Python Traceback、JS/TS 堆栈、编译器报错（tsc/rustc/Go/pytest）或 git diff 拆解为带精确 file:line 源码锚点的金字塔排障卡片树，并自动从历史画板与旁路收件箱召回相似踩坑候选（虚线 candidate，零日记污染）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string", "description": "必填；原始报错堆栈、终端测试失败日志、编译器输出或 git diff 补丁文本"},
                "board_id": {"type": "string", "description": "可选；增量挂载到已有思考画板，不传则新建排障画板"},
                "title": {"type": "string", "description": "可选；新建画板时的自定义标题（最多 120 字）"},
                "parent_node_id": {"type": "string", "description": "可选；将生成的排障子树挂载到指定父卡片下方"},
                "recall_pitfalls": {"type": "boolean", "description": "是否自动从历史踩坑卡与旁路收件箱召回相似经验为待确认候选，默认 true"},
                "persist": {"type": "boolean", "description": "是否持久化保存到画板，默认 true"},
                "workspace_root": {"type": "string", "description": "可选；当前代码工作区根目录绝对路径，用于卡片源码锚点一键跳转打开文件"},
            },
            "required": ["raw_text"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_get_context",
        "description": "获取 Pensieve 当前运行状态、模型能力、今日日记摘要、近期思考画板列表与资料收件箱最近文档。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
    },
    {
        "name": "pensieve_read_board",
        "description": "读取指定思考画板的正文、最新检查点思考图谱（语义卡片与连线）以及挂载参考文献。支持 view='outline' 或 'open_blockers' 节省上下文 Token。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "思考画板 ID（如 board-xxxxxxxxxxxx）"},
                "view": {
                    "type": "string",
                    "enum": ["full", "outline", "open_blockers"],
                    "description": "可选视图粒度：full（默认完整图谱）、outline（紧凑层级 Markdown 大纲）、open_blockers（仅提取未闭环卡点/踩坑点及其祖先因果链）",
                },
            },
            "required": ["board_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
    },
    {
        "name": "pensieve_search_knowledge",
        "description": "按关键词秒级检索 Pensieve 全工作区语义卡片（含公式、源码锚点与踩坑备注）、思考画板、资料收件箱文献与历史记录（离线副库模式下自动检索本地插件库）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（如错误码、文件名、公式符号或概念名）"},
                "scope": {
                    "type": "string",
                    "enum": ["all", "cards", "boards", "diaries", "inbox", "items"],
                    "description": "可选检索范围，默认 all",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "最大返回条数，默认 20",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
                    "enum": ["sidecar", "context", "off"],
                    "description": "知识库模式：sidecar（默认，旁路参考隔离，避免污染常驻检索上下文与个人数据集）、context（常驻检索上下文）、off（仅归档）",
                },
                "source_path": {"type": "string", "description": "可选原始文件路径或来源标记"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    # —— App-Only 工具（仅右侧栏 UI 调用，对大模型隐藏） ——————————
    {
        "name": "pensieve_app_list_boards",
        "description": "App-only: 列出当前思考画板与运行模式。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _ANNOTATIONS_READ_ONLY,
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
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_save_graph",
        "description": "App-only: 即时保存画板图谱与坐标锁定（支持坐标补丁与版本感知无损合并）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "graph": {"type": "object"},
                "layout_only": {"type": "boolean"},
                "base_content_version": {"type": "integer"},
                "removed_node_ids": {"type": "array", "items": {"type": "string"}},
                "pin_patches": {"type": "object"},
            },
            "required": ["graph"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_save_to_inbox",
        "description": "App-only: 将选中的踩坑复盘或新知识分支以 sidecar 模式沉淀至资料收件箱（不污染个人日记）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "kb_mode": {"type": "string", "enum": ["sidecar", "context", "off"]},
                "source_path": {"type": "string"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_triage_diagnostic",
        "description": "App-only: 零模型即时拆解粘贴的报错堆栈或 git diff 并召回历史踩坑候选。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string"},
                "board_id": {"type": "string"},
                "title": {"type": "string"},
                "parent_node_id": {"type": "string"},
                "recall_pitfalls": {"type": "boolean"},
            },
            "required": ["raw_text"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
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
                "svg_theme": {"type": "string"},
            },
            "required": ["board_id", "format"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_search_knowledge",
        "description": "App-only: 跨工作区全部思考画板、历史踩坑卡片与资料收件箱执行秒级检索。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {"type": "string", "enum": ["all", "cards", "boards", "inbox"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_read_reference",
        "description": "App-only: 读取已挂载参考文献或收件箱资料的章节目录与精确字符偏移分块，供插件侧栏精读与摘录生卡。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string"},
            },
            "required": ["doc_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_get_parallel_status",
        "description": "App-only: 读取对话伴随并行生长卡片模式配置（smart / always / off）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_set_parallel_mode",
        "description": "App-only: 切换对话伴随并行生长卡片模式（smart / always / off）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["smart", "always", "off"]},
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
]


def _is_plugin_install_dir(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/").rstrip("/")
    if not norm:
        return True
    if "/.gemini/config/plugins/" in f"{norm}/" or norm.endswith("/plugins/antigravity") or norm.endswith("/plugins/codex"):
        return True
    p = Path(raw_path)
    return (p / "plugin.json").is_file() and (p / "bin" / "pensieve_agent.py").is_file()


def _normalize_valid_workspace_dir(raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return None
    p = Path(str(raw).strip()).expanduser()
    try:
        if not p.is_dir():
            return None
        resolved = str(p.resolve())
    except OSError:
        return None
    if _is_plugin_install_dir(resolved):
        return None
    return resolved


def _normalize_pinned_workspace_root(raw: str | None) -> str | None:
    """规范化调用方显式指定的工作区路径（工具参数、画板绑定值或 PENSIEVE_WORKSPACE_ROOT）。

    若路径在本机磁盘存在则解析软链；若为容器/远程未挂载路径则原样保留（仍严格过滤插件安装目录）。
    """
    if not raw or not str(raw).strip():
        return None
    clean = str(raw).strip()
    if _is_plugin_install_dir(clean):
        return None
    p = Path(clean).expanduser()
    try:
        if p.is_dir():
            resolved = str(p.resolve())
            return None if _is_plugin_install_dir(resolved) else resolved
    except OSError:
        pass
    return clean


def _infer_repo_root_from_env_hints() -> list[str]:
    hints: list[str] = []
    for env_key in ("PENSIEVE_ENDPOINT_FILE", "__PYVENV_LAUNCHER__"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        cur = Path(raw).expanduser()
        try:
            cur = cur.resolve()
        except OSError:
            continue
        for parent in cur.parents:
            if _is_plugin_install_dir(str(parent)):
                continue
            if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
                s = str(parent)
                if s not in hints:
                    hints.append(s)
                break
    return hints


def _candidate_workspace_roots(
    explicit_ws: str | None = None,
    board_ws: str | None = None,
) -> list[str]:
    candidates: list[str] = []

    def _push(val: str | None) -> None:
        clean = _normalize_valid_workspace_dir(val)
        if clean and clean not in candidates:
            candidates.append(clean)

    _push(explicit_ws)
    _push(board_ws)
    _push(os.environ.get("PENSIEVE_WORKSPACE_ROOT"))
    with _CLIENT_ROOTS_LOCK:
        client_roots = list(_CLIENT_WORKSPACE_ROOTS)
    for cr in client_roots:
        _push(cr)
    try:
        if not _can_reach_desktop_api():
            _push(_get_lite_store().get_last_workspace_root())
    except Exception:
        pass
    try:
        _push(os.getcwd())
    except OSError:
        pass
    for hint in _infer_repo_root_from_env_hints():
        _push(hint)
    return candidates


def _extract_graph_anchor_paths(payload: dict[str, Any]) -> list[str]:
    graph = payload.get("graph")
    if not isinstance(graph, dict):
        return []
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return []
    seen: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        blob = f"{node.get('note') or ''}\n{node.get('label') or ''}"
        for match in _SOURCE_ANCHOR_PATH_RE.finditer(blob):
            raw_p = (match.group(1) or "").replace("\\", "/").strip()
            if not raw_p or raw_p.startswith("..") or re.match(r"^\d+\.\d+$", raw_p):
                continue
            if "/" not in raw_p and re.search(r"\.(?:com|org|net|io|dev|ai|xyz)$", raw_p, re.I):
                continue
            if raw_p not in seen:
                seen.append(raw_p)
    return seen


def _safe_resolve_file_under_root(root_dir: str, rel_path: str) -> str | None:
    try:
        root_p = Path(root_dir).resolve()
        target_p = (root_p / rel_path.lstrip("/")).resolve()
        target_p.relative_to(root_p)
        if target_p.is_file():
            return str(target_p)
    except (OSError, ValueError):
        return None
    return None


def _resolve_pinned_workspace_root(
    explicit_ws: str | None = None,
    board_ws: str | None = None,
) -> str | None:
    for raw in (explicit_ws, board_ws, os.environ.get("PENSIEVE_WORKSPACE_ROOT")):
        pinned = _normalize_pinned_workspace_root(raw)
        if pinned:
            return pinned
    return None


def _resolve_workspace_root(
    explicit_ws: str | None = None,
    board_ws: str | None = None,
) -> str | None:
    pinned = _resolve_pinned_workspace_root(explicit_ws=explicit_ws, board_ws=board_ws)
    if pinned:
        return pinned
    cands = _candidate_workspace_roots(explicit_ws=explicit_ws, board_ws=board_ws)
    return cands[0] if cands else None


def _attach_workspace_root(
    payload: dict[str, Any],
    *,
    explicit_ws: str | None = None,
) -> dict[str, Any]:
    board_obj = payload.get("board") if isinstance(payload.get("board"), dict) else None
    board_ws = str(board_obj.get("workspace_root") or "").strip() or None if board_obj else None
    incoming_ws = str(payload.get("workspace_root") or "").strip() or None
    if incoming_ws and _is_plugin_install_dir(incoming_ws):
        incoming_ws = None
        payload.pop("workspace_root", None)

    pinned_ws = _resolve_pinned_workspace_root(
        explicit_ws=explicit_ws or incoming_ws,
        board_ws=board_ws,
    )
    cands = _candidate_workspace_roots(explicit_ws=explicit_ws or incoming_ws, board_ws=board_ws)
    anchor_paths = _extract_graph_anchor_paths(payload)

    chosen_ws: str | None = pinned_ws or (cands[0] if cands else None)
    resolved_anchors: dict[str, str] = {}
    missing_anchors: list[str] = []

    if anchor_paths:
        rel_paths = [p for p in anchor_paths if not (p.startswith("/") or re.match(r"^[A-Za-z]:/", p))]
        abs_paths = [p for p in anchor_paths if p not in rel_paths]

        if pinned_ws is None and rel_paths and cands:
            best_hits = -1
            for cand in cands:
                hits = sum(1 for rp in rel_paths if _safe_resolve_file_under_root(cand, rp) is not None)
                if hits > best_hits:
                    best_hits = hits
                    if hits > 0:
                        chosen_ws = cand

        for ap in abs_paths:
            try:
                p_obj = Path(ap)
                if p_obj.is_file():
                    resolved_anchors[ap] = str(p_obj.resolve())
                else:
                    missing_anchors.append(ap)
            except OSError:
                missing_anchors.append(ap)

        if pinned_ws is not None:
            local_pinned = _normalize_valid_workspace_dir(pinned_ws)
            ordered_roots = [local_pinned] if local_pinned else []
        else:
            ordered_roots = ([chosen_ws] if chosen_ws else []) + [c for c in cands if c != chosen_ws]

        for rp in rel_paths:
            found_abs: str | None = None
            for cand in ordered_roots:
                found_abs = _safe_resolve_file_under_root(cand, rp)
                if found_abs is not None:
                    break
            if found_abs is not None:
                resolved_anchors[rp] = found_abs
            elif ordered_roots:
                missing_anchors.append(rp)

    if chosen_ws:
        payload["workspace_root"] = chosen_ws
        if board_obj and payload.get("mode") == "lite":
            bid = str(board_obj.get("board_id") or "").strip()
            clean_explicit = _normalize_pinned_workspace_root(explicit_ws)
            persistable_ws = clean_explicit or _normalize_valid_workspace_dir(chosen_ws)
            if bid and persistable_ws and (clean_explicit or not _normalize_pinned_workspace_root(board_ws)):
                try:
                    _get_lite_store().set_board_workspace_root(bid, persistable_ws)
                    board_obj["workspace_root"] = persistable_ws
                except Exception:
                    pass

    if resolved_anchors:
        payload["resolved_anchors"] = resolved_anchors
    if missing_anchors:
        payload["missing_anchors"] = missing_anchors
    return payload


def _list_boards_unified(explicit_ws: str | None = None) -> dict[str, Any]:
    if _can_reach_desktop_api():
        ctx = call_agent_api("GET", "/api/agent/v1/context")
        boards = ctx.get("recent_boards") or ctx.get("boards") or []
        return _attach_workspace_root({"mode": "desktop", "boards": boards}, explicit_ws=explicit_ws)
    return _attach_workspace_root({"mode": "lite", "boards": _get_lite_store().list_boards()}, explicit_ws=explicit_ws)


def _open_or_read_board_unified(board_id: str | None, *, explicit_ws: str | None = None) -> dict[str, Any]:
    if _can_reach_desktop_api():
        if board_id:
            try:
                data = call_agent_api("GET", f"/api/agent/v1/boards/{quote(board_id, safe='')}")
                data["mode"] = "desktop"
                return _attach_workspace_root(data, explicit_ws=explicit_ws)
            except BridgeError as exc:
                # 兜底：若 Hook 在桌面短暂超时回退建了 Lite 确定性画板，平滑读回 Lite 而不抛 404
                if exc.status == 404 and _PARALLEL_SESSION_BOARD_ID_RE.match(board_id):
                    store = _get_lite_store()
                    found = store.get_board(board_id)
                    if found is not None:
                        return _attach_workspace_root(
                            {"mode": "lite", "boards": store.list_boards(), **found},
                            explicit_ws=explicit_ws,
                        )
                raise
        listed = _list_boards_unified(explicit_ws=explicit_ws)
        boards = listed["boards"]
        if boards:
            first_id = str(boards[0]["board_id"])
            data = call_agent_api("GET", f"/api/agent/v1/boards/{quote(first_id, safe='')}")
            data["mode"] = "desktop"
            data["boards"] = boards
            return _attach_workspace_root(data, explicit_ws=explicit_ws)
        created = call_agent_api("POST", "/api/agent/v1/boards/upsert", {"title": "思考画板", "body": ""})
        created["mode"] = "desktop"
        created["graph"] = {"nodes": [], "edges": []}
        created["boards"] = [created["board"]]
        return _attach_workspace_root(created, explicit_ws=explicit_ws)

    store = _get_lite_store()
    boards = store.list_boards()
    if board_id:
        found = store.get_board(board_id)
        if found is None:
            if _PARALLEL_SESSION_BOARD_ID_RE.match(board_id):
                created = store.save_board(
                    board_id=board_id,
                    title="思考画板（伴随生成中）",
                    body="",
                    workspace_root=_normalize_pinned_workspace_root(explicit_ws),
                    graph={"nodes": [], "edges": []},
                )
                return _attach_workspace_root(
                    {"mode": "lite", "boards": store.list_boards(), **created},
                    explicit_ws=explicit_ws,
                )
            raise BridgeError(f"思考画板不存在：{board_id}")
        return _attach_workspace_root({"mode": "lite", "boards": boards, **found}, explicit_ws=explicit_ws)
    if boards:
        found = store.get_board(str(boards[0]["board_id"]))
        if found is not None:
            return _attach_workspace_root({"mode": "lite", "boards": boards, **found}, explicit_ws=explicit_ws)
    created = store.save_board(
        title="思考画板",
        body="",
        workspace_root=_normalize_pinned_workspace_root(explicit_ws),
        graph={"nodes": [], "edges": []},
    )
    return _attach_workspace_root({"mode": "lite", "boards": store.list_boards(), **created}, explicit_ws=explicit_ws)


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
        explicit_ws = _normalize_pinned_workspace_root(str(arguments.get("workspace_root") or "").strip() or None)
        raw_ops = arguments.get("ops")
        if raw_ops is not None and not isinstance(raw_ops, list):
            raise BridgeError("ops 必须是数组")
        raw_title = arguments.get("title")
        has_title = raw_title is not None and bool(str(raw_title).strip())
        has_body = arguments.get("body") is not None
        replace_graph = bool(arguments.get("replace_graph"))
        has_mutation = bool(raw_ops) or replace_graph or has_title or has_body
        if has_mutation:
            if _can_reach_desktop_api():
                push_args: dict[str, Any] = {"ops": list(raw_ops or [])}
                if bid:
                    push_args["board_id"] = bid
                if has_title:
                    push_args["title"] = str(raw_title).strip()
                if has_body:
                    push_args["body"] = str(arguments["body"])
                if replace_graph:
                    push_args["replace_graph"] = True
                res = call_agent_api("POST", "/api/agent/v1/boards/push-cards", push_args)
                res["mode"] = "desktop"
                try:
                    ctx = call_agent_api("GET", "/api/agent/v1/context")
                    res["boards"] = ctx.get("recent_boards") or ctx.get("boards") or []
                except BridgeError:
                    pass
                return _attach_workspace_root(res, explicit_ws=explicit_ws)
            store = _get_lite_store()
            saved = store.push_cards(
                board_id=bid,
                title=str(raw_title).strip() if has_title else None,
                body=str(arguments["body"]) if has_body else None,
                workspace_root=explicit_ws,
                ops=list(raw_ops or []),
                replace_graph=replace_graph,
            )
            saved["mode"] = "lite"
            saved["ok"] = True
            saved["boards"] = store.list_boards()
            return _attach_workspace_root(saved, explicit_ws=explicit_ws)
        return _open_or_read_board_unified(bid, explicit_ws=explicit_ws)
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
    if name in ("pensieve_triage_diagnostic", "pensieve_app_triage_diagnostic"):
        raw_text = str(arguments.get("raw_text") or "").strip()
        if not raw_text:
            raise BridgeError("缺少必填参数 raw_text")
        explicit_ws = _normalize_pinned_workspace_root(str(arguments.get("workspace_root") or "").strip() or None)
        payload_args = {
            "raw_text": raw_text,
            "board_id": str(arguments.get("board_id") or "").strip() or None,
            "title": str(arguments.get("title") or "").strip() or None,
            "parent_node_id": str(arguments.get("parent_node_id") or "").strip() or None,
            "recall_pitfalls": bool(arguments.get("recall_pitfalls", True)),
            "persist": True if name == "pensieve_app_triage_diagnostic" else bool(arguments.get("persist", True)),
        }
        if _can_reach_desktop_api():
            res = call_agent_api("POST", "/api/agent/v1/thinking/triage-diagnostic", payload_args)
            res["mode"] = "desktop"
            return _attach_workspace_root(res, explicit_ws=explicit_ws)
        store = _get_lite_store()
        try:
            res = store.triage_diagnostic(**payload_args, workspace_root=explicit_ws)
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
        return _attach_workspace_root(res, explicit_ws=explicit_ws)
    if name == "pensieve_push_cards":
        ops = arguments.get("ops") or []
        if not isinstance(ops, list):
            raise BridgeError("ops 必须是数组")
        explicit_ws = _normalize_pinned_workspace_root(str(arguments.get("workspace_root") or "").strip() or None)
        if _can_reach_desktop_api():
            remote_args = {k: v for k, v in arguments.items() if k != "workspace_root"}
            res = call_agent_api("POST", "/api/agent/v1/boards/push-cards", remote_args)
            res["mode"] = "desktop"
            return _attach_workspace_root(res, explicit_ws=explicit_ws)
        store = _get_lite_store()
        saved = store.push_cards(
            board_id=str(arguments.get("board_id") or "").strip() or None,
            title=str(arguments.get("title") or "").strip() or None,
            body=str(arguments["body"]) if arguments.get("body") is not None else None,
            workspace_root=explicit_ws,
            ops=ops,
            replace_graph=bool(arguments.get("replace_graph")),
        )
        saved["mode"] = "lite"
        saved["ok"] = True
        saved["boards"] = store.list_boards()
        return _attach_workspace_root(saved, explicit_ws=explicit_ws)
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
        layout_only = bool(arguments.get("layout_only", False))
        raw_base_ver = arguments.get("base_content_version")
        base_content_version = (
            raw_base_ver if isinstance(raw_base_ver, int) and not isinstance(raw_base_ver, bool) else None
        )
        raw_removed = arguments.get("removed_node_ids")
        removed_node_ids = (
            [str(x).strip() for x in raw_removed if isinstance(x, str) and x.strip()]
            if isinstance(raw_removed, list)
            else None
        )
        raw_pin_patches = arguments.get("pin_patches")
        pin_patches = raw_pin_patches if isinstance(raw_pin_patches, dict) else None
        if _can_reach_desktop_api():
            if layout_only and bid:
                resolved_patches: dict[str, dict[str, Any]] = {}
                if pin_patches is not None:
                    for nid, patch in pin_patches.items():
                        if isinstance(nid, str) and nid.strip() and isinstance(patch, dict):
                            resolved_patches[nid.strip()] = patch
                else:
                    for node in graph.get("nodes") or []:
                        if isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"].strip():
                            nid = node["id"].strip()
                            if node.get("pinned") is True and node.get("x") is not None and node.get("y") is not None:
                                resolved_patches[nid] = {"pinned": True, "x": node["x"], "y": node["y"]}
                            elif node.get("pinned") is False:
                                resolved_patches[nid] = {"pinned": False}
                latest = call_agent_api("GET", f"/api/agent/v1/boards/{quote(bid, safe='')}")
                latest_nodes = (
                    (latest.get("graph") or {}).get("nodes")
                    if isinstance(latest.get("graph"), dict)
                    else []
                )
                patch_ops: list[dict[str, Any]] = []
                for ln in latest_nodes or []:
                    if not isinstance(ln, dict):
                        continue
                    nid = str(ln.get("id") or "").strip()
                    if not nid or nid not in resolved_patches:
                        continue
                    p = resolved_patches[nid]
                    updated_node = dict(ln)
                    if p.get("pinned") is False:
                        updated_node["pinned"] = False
                        updated_node.pop("x", None)
                        updated_node.pop("y", None)
                    elif p.get("x") is not None and p.get("y") is not None:
                        updated_node["pinned"] = True
                        updated_node["x"] = p["x"]
                        updated_node["y"] = p["y"]
                    patch_ops.append({"op": "upsert_node", **updated_node})
                if patch_ops:
                    res = call_agent_api(
                        "POST",
                        "/api/agent/v1/boards/push-cards",
                        {
                            "board_id": bid,
                            "title": title,
                            "body": body_text,
                            "ops": patch_ops,
                            "replace_graph": False,
                        },
                    )
                    res["mode"] = "desktop"
                    return res
                latest["mode"] = "desktop"
                latest["ok"] = True
                return latest

            use_incremental_merge = bool(bid) and (
                removed_node_ids is not None or base_content_version is not None
            )
            ops: list[dict[str, Any]] = []
            for node in graph.get("nodes") or []:
                if isinstance(node, dict) and node.get("id"):
                    node_op: dict[str, Any] = {"op": "upsert_node", **node}
                    if use_incremental_merge:
                        for clearable_key in ("tag", "dev_status", "note", "latex"):
                            node_op.setdefault(clearable_key, None)
                        if not node_op.get("pinned"):
                            node_op["pinned"] = False
                    ops.append(node_op)
            for edge in graph.get("edges") or []:
                if isinstance(edge, dict) and edge.get("from") and edge.get("to"):
                    ops.append({"op": "upsert_edge", **edge})
            if use_incremental_merge and removed_node_ids:
                for rid in removed_node_ids:
                    ops.append({"op": "remove_node", "id": rid})
            res = call_agent_api(
                "POST",
                "/api/agent/v1/boards/push-cards",
                {
                    "board_id": bid,
                    "title": title,
                    "body": body_text,
                    "ops": ops,
                    "replace_graph": not use_incremental_merge,
                },
            )
            res["mode"] = "desktop"
            return res
        store = _get_lite_store()
        if layout_only and bid:
            effective_patches: dict[str, Any] = {}
            if pin_patches is not None:
                effective_patches = pin_patches
            else:
                for node in graph.get("nodes") or []:
                    if isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"].strip():
                        nid = node["id"].strip()
                        if node.get("pinned") is True and node.get("x") is not None and node.get("y") is not None:
                            effective_patches[nid] = {"pinned": True, "x": node["x"], "y": node["y"]}
                        elif node.get("pinned") is False:
                            effective_patches[nid] = {"pinned": False}
            patched = store.patch_node_positions(
                bid,
                effective_patches,
                title=title,
                body=body_text,
            )
            if patched is not None:
                patched["mode"] = "lite"
                patched["ok"] = True
                patched["boards"] = store.list_boards()
                return _attach_workspace_root(patched)
        saved = store.save_board(
            board_id=bid,
            title=title,
            body=body_text,
            graph=graph,
            create_ckpt=not (layout_only and bool(bid)),
            base_content_version=base_content_version,
            removed_node_ids=removed_node_ids,
            pin_patches=pin_patches,
        )
        saved["mode"] = "lite"
        saved["ok"] = True
        saved["boards"] = store.list_boards()
        return _attach_workspace_root(saved)
    if name == "pensieve_app_save_to_inbox":
        title_str = str(arguments.get("title") or "").strip()
        content_str = str(arguments.get("content") or "").strip()
        kb_mode = str(arguments.get("kb_mode") or "sidecar").strip()
        source_path = str(arguments.get("source_path") or "").strip() or None
        if not title_str or not content_str:
            raise BridgeError("标题与内容均不能为空")
        if _can_reach_desktop_api():
            res = call_agent_api(
                "POST",
                "/api/agent/v1/inbox/add",
                {"title": title_str, "content": content_str, "kb_mode": kb_mode, "source_path": source_path},
            )
            res["mode"] = "desktop"
            return res
        store = _get_lite_store()
        try:
            return store.add_inbox(title=title_str, content=content_str, kb_mode=kb_mode, source_path=source_path)
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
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
        svg_theme_raw = str(arguments.get("svg_theme") or "adaptive").strip().lower()
        svg_theme = svg_theme_raw if svg_theme_raw in ("adaptive", "light", "dark") else "adaptive"
        if not bid:
            raise BridgeError("缺少必填参数 board_id")
        if _can_reach_desktop_api():
            return call_agent_api(
                "GET",
                f"/api/agent/v1/boards/{quote(bid, safe='')}/export?format={quote(fmt, safe='')}"
                f"&include_candidates={'true' if include_candidates else 'false'}"
                f"&svg_theme={quote(svg_theme, safe='')}",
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
                references=found.get("references") if isinstance(found.get("references"), list) else None,
                svg_theme=svg_theme,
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
        if _can_reach_desktop_api():
            return call_agent_api("GET", "/api/agent/v1/context")
        store = _get_lite_store()
        return {
            "ok": True,
            "mode": "lite",
            "token_label": "lite-offline",
            "scopes": ["read", "write"],
            "capabilities": {
                "runtime_mode": "lite_offline",
                "gate_mode": "none",
                "primary_is_local": False,
                "deep_api_configured": False,
                "mock_mode": False,
                "screenshot_supported": False,
                "board_svg_supported": True,
                "dynamic_mcp_supported": False,
            },
            "today": {
                "exists": False,
                "diary_id": None,
                "diary_date": datetime.now(timezone.utc).date().isoformat(),
                "withdrawn": False,
                "draft_version": 0,
                "body_chars": 0,
                "preview": "",
            },
            "boards": store.list_boards(),
            "inbox_recent": store.list_inbox_recent(limit=15),
        }
    if name == "pensieve_read_board":
        board_id = str(arguments.get("board_id") or "").strip()
        if not board_id:
            raise BridgeError("缺少必填参数 board_id")
        raw_view = str(arguments.get("view") or "full").strip()
        if raw_view not in ("full", "outline", "open_blockers"):
            raise BridgeError(f"非法 view 参数：{raw_view}")
        if _can_reach_desktop_api():
            return call_agent_api(
                "GET",
                f"/api/agent/v1/boards/{quote(board_id, safe='')}?view={quote(raw_view, safe='')}",
            )
        store = _get_lite_store()
        found = store.get_board(board_id)
        if found is None:
            raise BridgeError(f"思考画板不存在：{board_id}")
        lite_mod = _load_sibling_module(
            "pensieve_lite_store",
            ("pensieve_lite_store.py", "../tools/pensieve_lite_store.py"),
        )
        proj_graph, outline_md, blockers = lite_mod.project_agent_board_view_connected(
            found["graph"], raw_view
        )
        return {
            "ok": True,
            "mode": "lite",
            "board": found["board"],
            "active_ckpt_id": None,
            "checkpoint_count": 1,
            "view": raw_view,
            "outline_markdown": outline_md,
            "open_blockers": blockers,
            "graph": proj_graph,
            "references": found["references"] if raw_view == "full" else [],
        }
    if name in ("pensieve_search_knowledge", "pensieve_app_search_knowledge"):
        q = str(arguments.get("query") or "").strip()
        if not q:
            raise BridgeError("缺少必填参数 query")
        raw_scope = str(arguments.get("scope") or "all").strip()
        raw_limit = max(1, min(50, int(arguments.get("limit") or 20)))
        if _can_reach_desktop_api():
            res = call_agent_api(
                "GET",
                f"/api/agent/v1/search?q={quote(q, safe='')}&scope={quote(raw_scope, safe='')}&limit={raw_limit}",
            )
            res["ok"] = True
            res["mode"] = "desktop"
            return res
        return _get_lite_store().search_knowledge(q, scope=raw_scope, limit=raw_limit)
    if name == "pensieve_app_get_parallel_status":
        worker_mod = _load_sibling_module(
            "pensieve_parallel_worker",
            ("pensieve_parallel_worker.py", "../tools/pensieve_parallel_worker.py"),
        )
        data_dir = worker_mod.resolve_plugin_data_dir(_LITE_DATA_DIR)
        env_raw = os.environ.get("PENSIEVE_PARALLEL_MODE", "").strip().lower()
        return {
            "ok": True,
            "parallel_mode": worker_mod.resolve_parallel_mode(data_dir),
            "env_override": env_raw in worker_mod.VALID_PARALLEL_MODES,
        }
    if name == "pensieve_app_set_parallel_mode":
        worker_mod = _load_sibling_module(
            "pensieve_parallel_worker",
            ("pensieve_parallel_worker.py", "../tools/pensieve_parallel_worker.py"),
        )
        data_dir = worker_mod.resolve_plugin_data_dir(_LITE_DATA_DIR)
        try:
            saved_mode = worker_mod.set_parallel_mode(data_dir, str(arguments.get("mode") or ""))
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
        env_raw = os.environ.get("PENSIEVE_PARALLEL_MODE", "").strip().lower()
        return {
            "ok": True,
            "parallel_mode": saved_mode,
            "env_override": env_raw in worker_mod.VALID_PARALLEL_MODES,
        }
    if name == "pensieve_app_read_reference":
        doc_id = str(arguments.get("doc_id") or "").strip()
        if not doc_id:
            raise BridgeError("缺少必填参数 doc_id")
        if _can_reach_desktop_api() and not doc_id.startswith(("litedoc-", "liteinbox-")):
            res = call_agent_api("GET", f"/api/agent/v1/references/{quote(doc_id, safe='')}")
            res["ok"] = True
            res["mode"] = "desktop"
            return res
        try:
            return _get_lite_store().get_reference_detail(doc_id)
        except LookupError as exc:
            if _can_reach_desktop_api():
                res = call_agent_api("GET", f"/api/agent/v1/references/{quote(doc_id, safe='')}")
                res["ok"] = True
                res["mode"] = "desktop"
                return res
            raise BridgeError(str(exc)) from exc
    if name == "pensieve_upsert_board":
        if not _can_reach_desktop_api():
            store = _get_lite_store()
            bid = str(arguments.get("board_id") or "").strip() or None
            mode_arg = str(arguments.get("mode") or "append").strip()
            incoming_body = str(arguments.get("body") or "")
            existing = store.get_board(bid) if bid else None
            if existing is not None and "body" in arguments and mode_arg != "replace":
                prev_body = str(existing["board"].get("body") or "")
                next_body = (prev_body + "\n\n" + incoming_body).strip() if prev_body else incoming_body
            elif "body" in arguments:
                next_body = incoming_body
            else:
                next_body = None
            saved = store.save_board(
                board_id=bid,
                title=str(arguments.get("title") or "").strip() or None,
                body=next_body,
                mood=str(arguments["mood"]) if arguments.get("mood") is not None else None,
                energy=str(arguments["energy"]) if arguments.get("energy") is not None else None,
                graph=existing["graph"] if existing is not None else {"nodes": [], "edges": []},
            )
            return {
                "ok": True,
                "mode": mode_arg,
                "runtime_mode": "lite",
                "created": existing is None,
                "board": saved["board"],
                "checkpoint_id": saved["checkpoint_id"],
                "graph": saved["graph"],
            }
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
        if _can_reach_desktop_api():
            return call_agent_api("POST", "/api/agent/v1/inbox/add", arguments)
        try:
            return _get_lite_store().add_inbox(
                title=str(arguments.get("title") or ""),
                content=str(arguments.get("content") or ""),
                kb_mode=str(arguments.get("kb_mode") or "sidecar"),
                source_path=str(arguments.get("source_path") or "").strip() or None,
            )
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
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

    explicit_ws = _normalize_pinned_workspace_root(
        str(arguments.get("workspace_root") or "").strip() or None
    )
    remote_forwarded_args = (
        {k: v for k, v in arguments.items() if k != "workspace_root"}
        if "workspace_root" in arguments
        else arguments
    )
    effective_args = (
        _hydrate_attach_reference_args(remote_forwarded_args)
        if tool_name == "pensieve_attach_reference"
        else remote_forwarded_args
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
                if isinstance(structured, dict) and (
                    "board" in structured or "boards" in structured or "graph" in structured
                ):
                    _attach_workspace_root(structured, explicit_ws=explicit_ws)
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
            # 插件模式（带 --data-dir）下若残留旧令牌已被吊销（401）或桌面端刚退出不可达（status=None），
            # 自动平滑降级至隔离的插件独立副库，杜绝右侧栏 MCP App 因过期令牌瘫痪（403 越权仍严格拦截）。
            if exc.status in (401, None) and _is_plugin_lite_fallback_eligible(tool_name, arguments):
                _mark_desktop_fallback_cooldown()
                fallback_res = _dispatch_tool(tool_name, arguments)
                if isinstance(fallback_res, dict):
                    fallback_res["desktop_token_fallback"] = True
                    fallback_res["desktop_auth_warning"] = (
                        "插件中配置的旧桌面令牌已失效或已吊销，已自动平滑切换至插件独立副库"
                        "（可在桌面端「数据 → Agent 接入」重新签发令牌，或点击「立即同步插件副库」合入主库）。"
                    )
                return _build_mcp_tool_result(tool_name, fallback_res)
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


def _request_client_workspace_roots() -> None:
    _write_rpc(
        {
            "jsonrpc": "2.0",
            "id": "pensieve-roots-sync",
            "method": "roots/list",
            "params": {},
        }
    )


def _handle_client_rpc_response(msg: dict[str, Any]) -> None:
    if msg.get("id") != "pensieve-roots-sync":
        return
    result = msg.get("result")
    if not isinstance(result, dict):
        return
    raw_roots = result.get("roots")
    if not isinstance(raw_roots, list):
        return
    parsed_dirs: list[str] = []
    for item in raw_roots:
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "").strip()
        if not uri.startswith("file://"):
            continue
        parsed = urlparse(uri)
        local_path = unquote(parsed.path or "")
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", local_path):
            local_path = local_path[1:]
        clean = _normalize_valid_workspace_dir(local_path)
        if clean and clean not in parsed_dirs:
            parsed_dirs.append(clean)
    with _CLIENT_ROOTS_LOCK:
        _CLIENT_WORKSPACE_ROOTS[:] = parsed_dirs


def run_mcp_stdio() -> int:
    _configure_stdio_utf8()
    stop_event = threading.Event()
    watcher: threading.Thread | None = None
    client_supports_roots = False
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

            if method is None and has_id and ("result" in msg or "error" in msg):
                _handle_client_rpc_response(msg)
                continue

            # Notification（无 id）：按 JSON-RPC 2.0 约定不回包
            if not has_id:
                if client_supports_roots and method in (
                    "notifications/initialized",
                    "notifications/roots/list_changed",
                ):
                    _request_client_workspace_roots()
                continue

            if method == "initialize":
                caps = params.get("capabilities")
                client_supports_roots = isinstance(caps, dict) and isinstance(caps.get("roots"), dict)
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


CLAUDE_MCP_ALLOW_RULE = "mcp__pensieve__*"
ANTIGRAVITY_PLUGIN_ALLOW_RULE = "mcp(pensieve_pensieve/*)"
ANTIGRAVITY_MANUAL_ALLOW_RULE = "mcp(pensieve/*)"


def _configure_claude_permissions(settings_path: str | None = None) -> dict[str, Any]:
    """幂等将 mcp__pensieve__* 写入 Claude Code settings.json 的 permissions.allow，消除每次改卡重复确认。"""
    target = (
        Path(settings_path).expanduser()
        if settings_path
        else (Path.home() / ".claude" / "settings.json")
    )
    data: dict[str, Any] = {}
    if target.is_file():
        raw = target.read_text(encoding="utf-8").strip()
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise BridgeError(f"解析 Claude Code 配置文件失败（{target}）：{exc}") from exc
            if not isinstance(parsed, dict):
                raise BridgeError(f"Claude Code 配置文件顶层必须是 JSON 对象：{target}")
            data = parsed

    perms = data.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
        data["permissions"] = perms
    allow_list = perms.get("allow")
    if not isinstance(allow_list, list):
        allow_list = []
        perms["allow"] = allow_list

    added = False
    if CLAUDE_MCP_ALLOW_RULE not in allow_list:
        allow_list.append(CLAUDE_MCP_ALLOW_RULE)
        added = True
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(target)

    return {
        "client": "claude",
        "path": str(target),
        "rule": CLAUDE_MCP_ALLOW_RULE,
        "added": added,
        "already_present": not added,
    }


def _allow_permissions(
    *,
    client: str = "all",
    claude_settings: str | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {"ok": True, "client": client}
    if client in ("claude", "all"):
        report["claude"] = _configure_claude_permissions(claude_settings)
    if client in ("antigravity", "all"):
        report["antigravity"] = {
            "plugin_rule": ANTIGRAVITY_PLUGIN_ALLOW_RULE,
            "manual_mcp_rule": ANTIGRAVITY_MANUAL_ALLOW_RULE,
            "how_to_apply": (
                "首次触发 Pensieve 工具审批时点击 Always Allow，或在 Antigravity Settings → Permission Grants "
                f"中添加 {ANTIGRAVITY_PLUGIN_ALLOW_RULE}（插件模式）或 {ANTIGRAVITY_MANUAL_ALLOW_RULE}（mcp_config.json 模式）。"
            ),
        }
    if client in ("codex", "all"):
        report["codex"] = {
            "annotations_enabled": True,
            "unified_stream_tool": "pensieve_open_board",
            "how_to_apply": "已声明 destructiveHint=false 与 openWorldHint=false 本地安全注解，并收敛至单一 pensieve_open_board 工具，首次许可后会话内持续免弹窗。",
        }
    return report


def _install_skill(
    target_dir: str | None,
    *,
    allow_permissions: bool = False,
    claude_settings: str | None = None,
) -> dict[str, Any]:
    src = _locate_skill_file()
    dst_dir = Path(target_dir).expanduser() if target_dir else (Path.home() / ".claude" / "skills" / "pensieve")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / "SKILL.md"
    dst.write_bytes(src.read_bytes())
    res: dict[str, Any] = {"ok": True, "source": str(src), "installed_to": str(dst)}
    if allow_permissions:
        res["permissions"] = _configure_claude_permissions(claude_settings)
    return res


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
    skill_p.add_argument(
        "--allow-permissions",
        action="store_true",
        help="同时在 Claude Code settings.json 中写入 mcp__pensieve__* 免重复确认规则",
    )
    skill_p.add_argument("--claude-settings", help="可选自定义 Claude Code settings.json 路径")

    perm_p = sub.add_parser(
        "allow-permissions",
        help="配置或输出一次授权持续画卡的 MCP 免重复确认规则（Claude Code / Antigravity / Codex）",
    )
    perm_p.add_argument(
        "--client",
        choices=("all", "claude", "antigravity", "codex"),
        default="all",
        help="目标宿主客户端，默认 all",
    )
    perm_p.add_argument("--claude-settings", help="可选自定义 Claude Code settings.json 路径")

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
    ai.add_argument("--kb-mode", choices=("sidecar", "context", "off"), default="sidecar")
    ai.add_argument("--source-path")

    td = sub.add_parser("triage-diagnostic", help="零模型拆解报错堆栈、编译器输出或 git diff 为排障语义卡片树")
    td.add_argument("--text", required=True, help="报错堆栈或 git diff；传 - 从 stdin 读取")
    td.add_argument("--board-id", help="挂载到指定思考画板 ID（不传则新建）")
    td.add_argument("--title", help="新建画板标题")
    td.add_argument("--parent-node-id", help="挂载到指定父节点下方")
    td.add_argument("--no-recall", action="store_true", help="关闭历史踩坑候选自动召回")
    td.add_argument("--no-persist", action="store_true", help="仅干跑返回 ops，不落库")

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
            _print_json(
                _install_skill(
                    args.target,
                    allow_permissions=bool(args.allow_permissions),
                    claude_settings=args.claude_settings,
                )
            )
            return 0
        if args.command == "allow-permissions":
            _print_json(
                _allow_permissions(
                    client=args.client,
                    claude_settings=args.claude_settings,
                )
            )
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
        if args.command == "triage-diagnostic":
            payload = {
                "raw_text": _read_text_arg(args.text) or "",
                "recall_pitfalls": not bool(args.no_recall),
                "persist": not bool(args.no_persist),
            }
            if args.board_id:
                payload["board_id"] = args.board_id
            if args.title:
                payload["title"] = args.title
            if args.parent_node_id:
                payload["parent_node_id"] = args.parent_node_id
            _print_json(_dispatch_tool("pensieve_triage_diagnostic", payload))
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
