#!/usr/bin/env python3
"""Pensieve 并行伴随思考画板后台 Worker（零外部依赖，仅用 Python 3.10+ 标准库）。

职责：
1. 管理按 conversation_id 隔离的本地会话账本与单实例租约锁；
2. 基于字节游标增量读取并投影 Antigravity transcript.jsonl（含报错时按需回查 transcript_full.jsonl）；
3. 执行两阶段语义状态机（Stage 1 零幻觉起手 + 虚线假设；Stage 2 事实收敛与 dev_status 推进）；
4. 按环境自适应路由三档生卡引擎：
   - Tier 1: Pensieve 桌面端主服务（SGLang 双模型 / Deep API）
   - Tier 2: 本机回环 SGLang (:30000) 或显式配置的 PENSIEVE_PARALLEL_API_URL
   - Tier 3: 纯离线零模型确定性引擎（triage_diagnostic + 历史踩坑召回 + 结论提取）
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import quote, urlparse
import urllib.request

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HYDRATED_MCP_ENV_KEYS = frozenset(
    {
        "PENSIEVE_AGENT_TOKEN",
        "PENSIEVE_API_URL",
        "PENSIEVE_ENDPOINT_FILE",
        "PENSIEVE_PLUGIN_DATA",
        "PENSIEVE_PARALLEL_MODE",
        "PENSIEVE_PARALLEL_API_URL",
        "PENSIEVE_PARALLEL_MODEL",
        "PENSIEVE_PARALLEL_API_KEY",
    }
)
MAX_HTTP_RESPONSE_BYTES = 256 * 1024
VALID_PARALLEL_MODES = frozenset({"smart", "always", "off"})
SESSION_DIR_NAME = "parallel_sessions"
CONFIG_FILE_NAME = "parallel_config.json"
MAX_SESSION_AGE_SECONDS = 14 * 24 * 3600
LEASE_STALE_SECONDS = 90.0
MAX_WORKER_PASSES = 3
MAX_DELTA_SUMMARY_CHARS = 3200
MAX_FULL_LINE_BYTES = 32_768
MAX_SUMMARY_CARDS_PER_KIND = 4
MAX_SUMMARY_LABEL_CHARS = 108
MAX_SUMMARY_NOTE_CHARS = 560
LOCAL_SGLANG_URL = "http://127.0.0.1:30000/v1"

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_INSTRUCTIONS)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_INSTRUCTIONS)>",
    re.S,
)
_DIAGNOSTIC_SIGNAL_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|diff --git\s+a/|error TS\d+:|error\[E\d+\]:|FAILED\s+\S+::|AssertionError:|SyntaxError:|TypeError:|ReferenceError:|ModuleNotFoundError:|ImportError:|AttributeError:|KeyError:|ValueError:|OperationalError:)",
    re.I,
)
_STRUCTURED_AUTO_DIAG_KINDS = frozenset(
    {"python_traceback", "js_stack", "test_report", "compiler_diag"}
)
_NON_FAILURE_TOOLS = frozenset(
    {
        "read_file",
        "search_web",
        "list_resources",
        "read_resource",
        "manage_task",
        "manage_subagents",
        "update_focus",
        "update_steps",
        "schedule",
        "send_message",
        "invoke_subagent",
        "define_subagent",
        "list_plugin_accounts",
        "search_marketplace",
        "ask_question",
    }
)
_SHOWING_LINES_PREFIX_RE = re.compile(r"^(?:Showing lines \d+-\d+ of \d+|Partial read \(lines \d+-\d+)", re.I)
_CMD_EXIT_ZERO_RE = re.compile(r"^\s*Command\s+exited\s+with\s+code\s+0\.?\s*$", re.I | re.M)
_SANDBOX_PERM_ERR_RE = re.compile(
    r"(?:Operation not permitted|ConnectError:\s*\[Errno 1\]|PermissionError:\s*\[Errno 1\])",
    re.I,
)
_CMD_WRAPPER_LINE_RE = re.compile(
    r"^(?:"
    r"(?:Created|Completed)\s+At\s*:\s*\d{4}-\d{2}-\d{2}[T\s].*|"
    r"Command\s+exited\s+with\s+code\s+-?\d+\.?|"
    r"Command\s+output\s*:|"
    r"No\s+output\s+from\s+the\s+command\.?|"
    r"There\s+were\s+sandbox\s+errors\b.*|"
    r"If\s+you\s+think\s+the\s+failure\s+is\s+because\s+of\s+running\s+in\s+the\s+sandbox\b.*"
    r")$",
    re.I,
)
_SANDBOX_RUNTIME_NOISE_LINE_RE = re.compile(
    r"(?:Failed\s+to\s+initialize\s+sandbox|gpu_process_host\.cc|GPU\s+process\s+isn'?t\s+usable|FATAL:.*sandbox|BypassSandbox|sandbox\s+errors)",
    re.I,
)
_TRANSCRIPT_JSON_KEYS = (
    '"step_index"',
    '"created_at"',
    '"tool_calls"',
    '"source":"model"',
    '"source": "model"',
    '"type":"generic"',
    '"type": "generic"',
)
_CHROMIUM_NOISE_LOG_RE = re.compile(
    r"^\[\d+:\d{4}/\d{6}\.\d+:(?:ERROR|WARNING|INFO|FATAL):.*(?:gpu_process_host\.cc|GPU\s+process\s+isn'?t\s+usable|sandbox)",
    re.I,
)
_ERROR_ESSENCE_LINE_RE = re.compile(
    r"(?:AssertionError|TypeError|ValueError|KeyError|AttributeError|ImportError|ModuleNotFoundError|OperationalError|PermissionError|RuntimeError|SyntaxError|ReferenceError|FAILED\s+\S+::|^\s*FAIL\s+|error TS\d+:|error\[E\d+\]:|EADDRINUSE|ENOENT|EACCES|EPERM|Permission\s+denied|npm\s+ERR!|Failed\s+to\s+connect|Error:|Exception:|FATAL:|panic:)",
    re.I,
)
_SCRATCH_SCRIPT_PATH_RE = re.compile(r"(?:/\.gemini/antigravity/brain/[^/\s]+/scratch/|/tmp/)", re.I)

STAGE1_LLM_SYSTEM_PROMPT = (
    "你是 Pensieve 并行思考图谱助手（阶段1：提炼可核查的拆解假设与关键追问）。\n"
    "核心准则：面向人类快速扫读，只输出简洁、高可读性的结论型假设或关键追问，绝不复述用户大段原文，绝不输出终端日志、时间戳或 JSON 片段。\n"
    "输出约束：\n"
    "- 只输出合法 JSON 对象 {\"ops\": [...]}，最多 3 张子卡片，全部挂在 parent_id='p_root' 下。\n"
    "- 每项含 op='upsert_node', id(以 p_h_ 开头), kind(仅限 option 或 ghost_question), "
    "tag(2-6字纯文本直指定位，无Emoji), label(一句自然中文，12-50字), parent_id='p_root', stage='candidate'。\n"
    "- 严禁抢跑下实线事实结论，严禁臆造代码路径或行号。"
)

STAGE2_LLM_SYSTEM_PROMPT = (
    "你是 Pensieve 并行思考图谱助手（阶段2：把开发与排查进展提炼为高可读性的结论判断）。\n"
    "核心准则（必须严格遵守）：\n"
    "1. 结论判断优先：将报错、调试过程、方案对比与代码修改消化为人话结论——先亮明判断/根因定性/取舍结果，再给 1-3 条简明支撑依据，让读者 3 秒看懂。\n"
    "2. 严禁输出大段原始日志：绝不把命令回显、stdout/stderr 原文、Created At/Completed At 时间戳、Command exited with code 模板、沙箱提示(BypassSandbox)、原始 JSON/JSONL 或未提炼的堆栈原文写进 label 或 note；一闪而过或已重试绕过的中间报错直接忽略，不建卡。\n"
    "3. 卡片结构规范：\n"
    "   - 只输出合法 JSON 对象 {\"ops\": [...]}，每轮最多 3 条操作。\n"
    "   - kind 仅限 fact / option / pro / con / conclusion / action / formula。\n"
    "   - tag 用 2-6 字纯文本点明语义定位（如「根因定位」「方案拍板」「性能瓶颈」「验证结论」「风险护栏」），无 Emoji，禁止「日志分诊」「日志上下文」这类机械标签。\n"
    "   - label 写一句完整、直白的结论判断（15-65 字），严禁只写空章节名或半截日志。\n"
    "   - note 最多 2-3 条短句分点（每行以 '• ' 开头，单行 <=55 字），仅放核心依据、影响面或关键 file:line 锚点。\n"
    "4. 收敛防重复：同主题多要点必须合并进同一张卡，每轮 conclusion 最多 1 张；与已有结论卡重合时复用原 id 原地更新；被证伪的 candidate 假设用 remove_node 清理；严禁删除 p_root。"
)
_TECH_OR_REASONING_SIGNAL_RE = re.compile(
    r"(?:[?？]|报错|错误|异常|失败|崩溃|排查|调试|卡顿|阻塞|方案|对比|权衡|架构|设计|重构|优化|计划|分析|修复|实现|为什么|怎么|如何|区别|并发|竞态|锁|迁移|测试|性能|缓存|模型|插件|上下文|traceback|error|exception|bug|fix|diff|pytest|vitest|sqlite|api|sql|http|git|\b[\w.-]+\.(?:py|tsx?|jsx?|go|rs|java|kt|swift|cpp|c|h|sql|json|yaml|yml|md)\b)",
    re.I,
)
_TRIVIAL_INPUT_RE = re.compile(
    r"^(?:你好|您好|hi|hello|hey|ok|okay|好的|好|行|嗯|收到|明白|了解|谢谢|多谢|感谢|继续|开始|好的继续|没问题|可以|同意|批准|proceed|continue|yes|no|y|n|/\w[\w-]*)[!！。.,，~～\s]*$",
    re.I,
)
_FILE_ANCHOR_RE = re.compile(
    r"(?:^|[\s(`\"'【\[（,，;；：、。｜|>])"
    r"((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:tsx?|jsx?|py|go|rs|java|kt|swift|cpp|c|h|sql|json|yaml|yml|md)(?::\d+(?:-\d+)?)?)"
)
_EMOJI_STRIP_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\uFE0E\uFE0F\u200D]"
)
_PASS_TEST_RE = re.compile(
    r"(?:\b\d+\s+passed\b|\bTests\s+\d+\s+passed\b|\bPASS\s+src/|\bOK\s+\(\d+\s+tests?\))",
    re.I,
)
_STAGE1_ALLOWED_LLM_KINDS = frozenset({"option", "ghost_question", "pro", "con"})
_STAGE2_ALLOWED_LLM_KINDS = frozenset(
    {"fact", "option", "pro", "con", "conclusion", "action", "formula", "ghost_question"}
)
_VALID_DEV_STATUSES = frozenset({"open", "investigating", "located", "verified", "pitfall"})
_BOILERPLATE_HEADING_ZH_KEYWORDS = (
    "代码变更清单",
    "文件修改清单",
    "关键代码前后比对",
    "完整变更报告",
    "变更报告",
    "逻辑变化总览",
    "参考文献",
)
_BOILERPLATE_HEADING_EXACT = frozenset({"references", "appendix", "changelog"})
_ACTION_HEADING_ZH_KEYWORDS = (
    "建议",
    "行动",
    "步骤",
    "落地",
    "下一步",
    "操作",
    "执行",
    "修复方案",
    "排查步骤",
)
_ACTION_HEADING_EN_RE = re.compile(r"\b(?:todo|next\s+steps?|actions?)\b", re.I)
_ACTION_BULLET_PREFIX_KEYWORDS = (
    "步骤",
    "行动",
    "修复",
    "建议",
    "落地",
    "下一步",
    "执行",
    "操作",
    "运行",
)
_GENERIC_HEADING_NAMES = frozenset(
    {"核心结论", "结论", "总结", "要点", "关键要点", "说明", "概览", "概述", "概要", "summary", "conclusion"}
)
_GENERIC_SUMMARY_TAGS = frozenset(
    {
        "核心结论",
        "执行建议",
        "关键要点",
        "排查结论",
        "方案结论",
        "优化方案",
        "对比结论",
        "落地建议",
        "修复步骤",
        "操作步骤",
    }
)
_GENERIC_TABLE_HEADERS = frozenset({"维度", "项目", "指标", "说明", "内容", "详情", "描述", "备注", "项", "类别"})
_GENERIC_FILLER_RE = re.compile(
    r"^(?:好的|收到|明白|没问题|当然|这里|下面|以下|总结如下|简而言之|综上|具体如下|对比如下)[，,：:。!！\s]*$"
)
# 无重叠量词的线性 O(n) 链接正则，杜绝畸形未闭合 URL 引发 ReDoS 回溯
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((?=[^)\s])[^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?=[^)\s])[^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)")
_INLINE_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_HEADING_PREFIX_RE = re.compile(r"^(?:[一二三四五六七八九十]+[、.．]\s*|\d+[.、)）]\s*|Step\s*\d+[:：.\s]+)", re.I)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _strip_emoji(text: str) -> str:
    cleaned = _EMOJI_STRIP_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_raw_transcript_json_line(text: str) -> bool:
    """精确识别 Antigravity JSONL 转录行，保留合法 API 报错 JSON。"""
    clean = str(text or "").strip()
    if not clean.startswith("{"):
        return False
    lower = clean.lower()
    if '"step_index"' in lower:
        return True
    return sum(1 for key in _TRANSCRIPT_JSON_KEYS if key in lower) >= 2


def _strip_command_log_boilerplate(text: str) -> str:
    """剥离宿主命令包装（时间戳/退出码/沙箱提示/无输出占位/原始 JSONL），只留有价值的实质文本。"""
    kept: list[str] = []
    for raw in str(text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if _CMD_WRAPPER_LINE_RE.match(s) or _is_raw_transcript_json_line(s):
            continue
        kept.append(raw)
    return "\n".join(kept).strip()


def _is_noise_command_failure(raw_text: str, cleaned_text: str) -> bool:
    """识别无实质业务报错的噪音退出（如 rg 未命中退出码 1、纯沙箱阻断/权限/回环拦截、GPU 初始化报错）。"""
    if not cleaned_text:
        return True
    raw_low = raw_text.lower()
    has_sandbox_notice = "there were sandbox errors" in raw_low or "bypasssandbox" in raw_low
    if has_sandbox_notice and _SANDBOX_PERM_ERR_RE.search(cleaned_text):
        return True
    if _DIAGNOSTIC_SIGNAL_RE.search(cleaned_text):
        return False
    lines = [ln.strip() for ln in cleaned_text.splitlines() if ln.strip()]
    if not lines:
        return True
    non_noise = [
        ln
        for ln in lines
        if not _SANDBOX_RUNTIME_NOISE_LINE_RE.search(ln)
        and not _CHROMIUM_NOISE_LOG_RE.match(ln)
    ]
    if not non_noise:
        return True
    return False


def _is_low_readability_log_text(text: str) -> bool:
    """判断单条卡片文本是否为原始日志/JSONL/时间戳垃圾，用于在入板前兜底拦截。"""
    clean = str(text or "").strip()
    if not clean:
        return True
    if _is_raw_transcript_json_line(clean):
        return True
    first_line = clean.splitlines()[0].strip()
    if _CMD_WRAPPER_LINE_RE.match(first_line) or _CHROMIUM_NOISE_LOG_RE.match(first_line):
        return True
    lower = clean.lower()
    if "there were sandbox errors" in lower and "bypasssandbox" in lower:
        return True
    return False


def _summarize_error_for_delta(cleaned_text: str) -> str:
    """将报错输出压缩为 1-2 行高信号异常摘要供 LLM 消化，绝不喂入整段原始终端日志。"""
    lines = [ln.strip() for ln in cleaned_text.splitlines() if ln.strip()]
    if not lines:
        return ""
    hits = [ln for ln in lines if _ERROR_ESSENCE_LINE_RE.search(ln)]
    if hits:
        is_tb = "Traceback" in cleaned_text
        picked = hits[-1] if is_tb else hits[0]
        frame_iter = reversed(lines) if is_tb else iter(lines)
        extra = next((ln for ln in frame_iter if 'File "' in ln and ln != picked), "")
        combined = f"{picked} ({extra})" if extra else picked
        return _smart_truncate(combined, 220)
    return _smart_truncate(lines[-1], 200)


def _strip_emoji_multiline(text: str) -> str:
    cleaned = _EMOJI_STRIP_RE.sub("", text or "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    non_empty = [ln for ln in lines if ln]
    return "\n".join(non_empty)


def _clean_markdown_inline(text: str) -> str:
    """清理 Markdown 行内语法与链接壳，保护行内代码与 __dunder__/snake_case 标识符不被误伤。"""
    s = str(text or "")
    # 先保护行内代码段，避免其中的 __init__、**kwargs、a * b 被后续粗斜体规则破坏
    code_spans: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_spans)
        code_spans.append(match.group(1))
        return f"\x00CODE{idx}\x00"

    s = _INLINE_CODE_SPAN_RE.sub(_stash_code, s)
    s = _MD_IMAGE_RE.sub(r"\1", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = re.sub(r"(?<!\w)\*\*([^*\n]+)\*\*(?!\w)", r"\1", s)
    s = re.sub(r"(?<!\w)__([^_\n]+)__(?!\w)", r"\1", s)
    s = re.sub(r"~~([^~\n]+)~~", r"\1", s)
    s = re.sub(r"(?<!\w)\*([^\s*\n](?:[^*\n]*[^\s*\n])?)\*(?!\w)", r"\1", s)
    s = s.replace("`", "")
    for idx, span in enumerate(code_spans):
        s = s.replace(f"\x00CODE{idx}\x00", span)
    return _strip_emoji(s)


def _is_sentence_boundary(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch in "。！？；":
        return True
    if ch not in ".!?;":
        return False
    nxt = text[pos + 1] if pos + 1 < len(text) else ""
    # ASCII 句点/感叹号后必须紧跟空白、中文或句末，绝不切在 .py / 0.1.112 / sh.kettu.app 中间
    if nxt and (nxt.isascii() and not nxt.isspace()):
        return False
    if ch == "." and pos > 0 and text[pos - 1].isdigit():
        return False
    return True


def _is_clause_boundary(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch in "，、":
        return True
    if ch == ",":
        nxt = text[pos + 1] if pos + 1 < len(text) else ""
        return not nxt or nxt.isspace() or not nxt.isascii()
    return False


def _smart_truncate(text: str, max_len: int) -> str:
    """在真实句子/短语或英文词边界智能截断，不误切文件名、版本号或半个英文单词。"""
    clean = str(text or "").strip()
    if max_len <= 0 or len(clean) <= max_len:
        return clean
    if max_len == 1:
        return clean[:1]
    limit = max_len - 1
    min_cut = int(limit * 0.55)
    for pos in range(limit, min_cut - 1, -1):
        if _is_sentence_boundary(clean, pos):
            return clean[: pos + 1].strip()
    for pos in range(limit, min_cut - 1, -1):
        if _is_clause_boundary(clean, pos):
            return clean[:pos].rstrip("，、,:：;；-—([（【 ") + "…"
    cut = limit
    if cut < len(clean) and clean[cut - 1].isascii() and clean[cut - 1].isalnum() and clean[cut].isascii() and clean[cut].isalnum():
        window = clean[: limit + 1]
        ws_pos = max(window.rfind(" "), window.rfind("/"), window.rfind("-"))
        if ws_pos >= min_cut:
            cut = ws_pos
    return clean[:cut].rstrip("，、,:：;；-—([（【 ") + "…"


def _head_tail_excerpt(text: str, *, head: int = 600, tail: int = 600) -> str:
    clean = str(text or "").strip()
    if len(clean) <= head + tail + 16:
        return clean
    return f"{clean[:head].rstrip()}\n…\n{clean[-tail:].lstrip()}"


def _safe_tag(raw: Any, fallback: str) -> str:
    cleaned = _strip_emoji(str(raw or "")).strip("[]【】「」()（）:：·-—_ ")
    if not cleaned:
        return fallback
    return cleaned[:6]


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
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
                sys.modules[name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(name, None)
                    raise
                return mod
    raise RuntimeError(f"未找到依赖模块：{name}")


def _get_lite_store_module() -> Any:
    return _load_sibling_module(
        "pensieve_lite_store",
        ("pensieve_lite_store.py", "../tools/pensieve_lite_store.py"),
    )


def _get_agent_bridge_module() -> Any:
    return _load_sibling_module(
        "pensieve_agent",
        ("pensieve_agent.py", "../tools/pensieve_agent.py"),
    )


def resolve_plugin_data_dir(explicit: str | None = None) -> Path:
    raw = (
        str(explicit or "").strip()
        or os.environ.get("PLUGIN_DATA", "").strip()
        or os.environ.get("PENSIEVE_PLUGIN_DATA", "").strip()
    )
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".pensieve"


def hydrate_plugin_mcp_env(mcp_config_path: Path | None = None) -> dict[str, str]:
    """当 Hook / 后台 Worker 进程未继承 mcp_config.json 中的令牌与配置时，安全回填缺失环境变量，避免与 MCP 主进程脑裂。"""
    candidates: list[Path] = []
    if mcp_config_path is not None:
        candidates.append(mcp_config_path)
    else:
        plugin_root = os.environ.get("PLUGIN_ROOT", "").strip()
        if plugin_root:
            candidates.append(Path(plugin_root).expanduser() / "mcp_config.json")
        candidates.append(Path(__file__).resolve().parent.parent / "mcp_config.json")

    loaded: dict[str, str] = {}
    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_env = ((data.get("mcpServers") or {}).get("pensieve") or {}).get("env")
        if not isinstance(raw_env, dict):
            continue
        for k, v in raw_env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            key = k.strip()
            val = v.strip()
            if key not in _HYDRATED_MCP_ENV_KEYS or not val:
                continue
            if not os.environ.get(key, "").strip():
                os.environ[key] = val
                loaded[key] = val
        break
    return loaded


def deterministic_session_board_id(conversation_id: str) -> str:
    digest = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:12]
    return f"board-ag-{digest}"


def _session_hash(conversation_id: str) -> str:
    return hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]


def session_state_path(data_dir: Path, conversation_id: str) -> Path:
    return data_dir / SESSION_DIR_NAME / f"{_session_hash(conversation_id)}.json"


def _session_lock_path(data_dir: Path, conversation_id: str) -> Path:
    return data_dir / SESSION_DIR_NAME / f"{_session_hash(conversation_id)}.lock"


def _session_pending_path(data_dir: Path, conversation_id: str) -> Path:
    return data_dir / SESSION_DIR_NAME / f"{_session_hash(conversation_id)}.pending"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(raw)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prune_stale_sessions(sessions_dir: Path) -> None:
    try:
        if not sessions_dir.is_dir():
            return
        now = time.time()
        # 清理超过 1 小时的孤立 .input-* 临时提示文件
        for tmp_in in sessions_dir.glob(".input-*"):
            try:
                if (now - tmp_in.stat().st_mtime) > 3600:
                    tmp_in.unlink(missing_ok=True)
            except OSError:
                continue
        entries = list(sessions_dir.glob("*.json"))
        if len(entries) <= 64:
            return
        cutoff = now - MAX_SESSION_AGE_SECONDS
        for item in entries:
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink(missing_ok=True)
                    item.with_suffix(".lock").unlink(missing_ok=True)
                    item.with_suffix(".state.lock").unlink(missing_ok=True)
                    item.with_suffix(".pending").unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        return


def _session_state_lock_path(data_dir: Path, conversation_id: str) -> Path:
    return data_dir / SESSION_DIR_NAME / f"{_session_hash(conversation_id)}.state.lock"


def load_session_state(data_dir: Path, conversation_id: str) -> dict[str, Any]:
    path = session_state_path(data_dir, conversation_id)
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def update_session_state(
    data_dir: Path,
    conversation_id: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """在独立状态文件锁内执行「读最新 → 字段级增量更新 → 原子落盘」，杜绝 Hook 与 Worker 互相覆盖游标/注入状态。"""
    path = session_state_path(data_dir, conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _session_state_lock_path(data_dir, conversation_id)

    if _fcntl is not None:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            cur = load_session_state(data_dir, conversation_id)
            updated = mutator(dict(cur))
            next_state = {
                **updated,
                "conversation_id": conversation_id,
                "updated_at": _now_iso(),
            }
            _atomic_write_json(path, next_state)
            _prune_stale_sessions(path.parent)
            return next_state
        finally:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    # 非 POSIX 回退：短自旋独占锁文件（上限 150ms）
    acquired_fallback = False
    for _ in range(30):
        try:
            lfd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(lfd)
            acquired_fallback = True
            break
        except FileExistsError:
            try:
                if (time.time() - lock_path.stat().st_mtime) > 5.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(0.005)
    try:
        cur = load_session_state(data_dir, conversation_id)
        updated = mutator(dict(cur))
        next_state = {
            **updated,
            "conversation_id": conversation_id,
            "updated_at": _now_iso(),
        }
        _atomic_write_json(path, next_state)
        _prune_stale_sessions(path.parent)
        return next_state
    finally:
        if acquired_fallback:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def save_session_state(data_dir: Path, conversation_id: str, state: dict[str, Any]) -> None:
    update_session_state(data_dir, conversation_id, lambda cur: {**cur, **state})


def resolve_parallel_mode(data_dir: Path) -> str:
    env_mode = os.environ.get("PENSIEVE_PARALLEL_MODE", "").strip().lower()
    if env_mode in VALID_PARALLEL_MODES:
        return env_mode
    cfg_path = data_dir / CONFIG_FILE_NAME
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_mode = str((parsed or {}).get("mode") or "").strip().lower()
            if cfg_mode in VALID_PARALLEL_MODES:
                return cfg_mode
        except (OSError, ValueError):
            pass
    return "smart"


def set_parallel_mode(data_dir: Path, mode: str) -> str:
    clean = str(mode or "").strip().lower()
    if clean not in VALID_PARALLEL_MODES:
        raise ValueError(f"非法并行模式：{mode}")
    _atomic_write_json(data_dir / CONFIG_FILE_NAME, {"mode": clean, "updated_at": _now_iso()})
    return clean


def extract_clean_user_request(raw_text: str) -> str:
    """从 USER_INPUT 或 Hook lastUserInput 中剥离系统元信息，仅保留用户真实诉求。"""
    text = str(raw_text or "")
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    stripped = _META_BLOCK_RE.sub("", text).strip()
    return stripped


def is_trivial_user_input(raw_text: str) -> bool:
    clean = extract_clean_user_request(raw_text)
    if not clean:
        return True
    if _TRIVIAL_INPUT_RE.match(clean):
        return True
    compact = re.sub(r"\s+", "", clean)
    if len(compact) < 12 and not _TECH_OR_REASONING_SIGNAL_RE.search(clean):
        return True
    return False


def is_subagent_conversation(
    *,
    transcript_path: str | None = None,
    last_user_input: str = "",
) -> bool:
    """本地零延迟判断当前会话是否为后台子代理会话，避免给 research/code-reviewer 误建画板。"""
    if os.environ.get("ANTIGRAVITY_IS_SUBAGENT", "").strip().lower() in ("1", "true", "yes"):
        return True
    trimmed = str(last_user_input or "").lstrip()
    if trimmed.startswith(("<SUBAGENT_TASK>", "[Subagent]", "Subagent role:")):
        return True
    if transcript_path:
        p = Path(transcript_path)
        if p.is_file():
            try:
                with p.open("rb") as fh:
                    head = fh.readline(8192)
                if head:
                    first = json.loads(head.decode("utf-8", errors="replace"))
                    if isinstance(first, dict):
                        source = str(first.get("source") or "").strip().upper()
                        step_type = str(first.get("type") or "").strip().upper()
                        if step_type == "USER_INPUT" and source and source != "USER_EXPLICIT":
                            return True
            except (OSError, ValueError):
                pass
    return False


def should_start_parallel_board(
    *,
    mode: str,
    last_user_input: str,
    transcript_path: str | None = None,
    has_existing_board: bool = False,
) -> bool:
    if mode == "off":
        return False
    if is_subagent_conversation(transcript_path=transcript_path, last_user_input=last_user_input):
        return False
    if has_existing_board:
        return True
    if mode == "always":
        return bool(extract_clean_user_request(last_user_input))
    return not is_trivial_user_input(last_user_input)


def mark_pending_trigger(data_dir: Path, conversation_id: str) -> None:
    pending_path = _session_pending_path(data_dir, conversation_id)
    try:
        pending_path.parent.mkdir(parents=True, exist_ok=True)
        pending_path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
    except OSError:
        pass


def consume_pending_trigger(data_dir: Path, conversation_id: str) -> bool:
    pending_path = _session_pending_path(data_dir, conversation_id)
    if not pending_path.is_file():
        return False
    try:
        pending_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def acquire_worker_lease(data_dir: Path, conversation_id: str) -> bool:
    lock_path = _session_lock_path(data_dir, conversation_id)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "ts": time.time()}, stream)
            return True
        except FileExistsError:
            stale = False
            try:
                raw = json.loads(lock_path.read_text(encoding="utf-8"))
                owner_pid = int(raw.get("pid") or 0)
                lock_ts = float(raw.get("ts") or 0.0)
                if (time.time() - lock_ts) > LEASE_STALE_SECONDS or (owner_pid > 0 and not _pid_is_alive(owner_pid)):
                    stale = True
            except (OSError, ValueError, TypeError):
                try:
                    stale = (time.time() - lock_path.stat().st_mtime) > LEASE_STALE_SECONDS
                except OSError:
                    stale = True
            if stale:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return False
                continue
            return False
        except OSError:
            return False
    return False


def release_worker_lease(data_dir: Path, conversation_id: str) -> None:
    lock_path = _session_lock_path(data_dir, conversation_id)
    try:
        if lock_path.is_file():
            raw = json.loads(lock_path.read_text(encoding="utf-8"))
            if int(raw.get("pid") or 0) == os.getpid():
                lock_path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _lookup_full_transcript_step(transcript_path: Path, target_step_index: int) -> str | None:
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return None
    try:
        with full_path.open("rb") as fh:
            for raw_line in fh:
                if b'"step_index"' not in raw_line:
                    continue
                if len(raw_line) > MAX_FULL_LINE_BYTES * 4:
                    prefix = raw_line[:160].decode("utf-8", errors="ignore")
                    if f'"step_index":{target_step_index}' not in prefix and f'"step_index": {target_step_index}' not in prefix:
                        continue
                try:
                    rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("step_index") == target_step_index:
                    content = rec.get("content")
                    if isinstance(content, str) and content.strip():
                        return content[:MAX_FULL_LINE_BYTES]
                    return None
    except OSError:
        return None
    return None


def _parse_arg_string(raw: Any) -> str:
    if not isinstance(raw, str):
        return str(raw or "")
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed
        except ValueError:
            pass
    return s


def read_transcript_delta(
    transcript_path: str | Path | None,
    byte_offset: int = 0,
) -> dict[str, Any]:
    """按字节游标安全增量读取 transcript.jsonl，去噪并投影为紧凑结构化增量。"""
    empty: dict[str, Any] = {
        "new_byte_offset": max(0, int(byte_offset or 0)),
        "last_step_index": -1,
        "user_messages": [],
        "assistant_texts": [],
        "failed_outputs": [],
        "edited_files": [],
        "read_files": [],
        "passed_test_commands": False,
        "delta_summary": "",
        "has_meaningful_delta": False,
    }
    if not transcript_path:
        return empty
    path = Path(transcript_path)
    if not path.is_file():
        return empty

    try:
        file_size = path.stat().st_size
    except OSError:
        return empty
    start_offset = max(0, int(byte_offset or 0))
    if file_size < start_offset:
        start_offset = 0
    if file_size == start_offset:
        return empty

    raw_lines: list[bytes] = []
    consumed_offset = start_offset
    try:
        with path.open("rb") as fh:
            fh.seek(start_offset)
            while True:
                line = fh.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    break
                consumed_offset += len(line)
                raw_lines.append(line)
    except OSError:
        return empty

    user_messages: list[str] = []
    assistant_texts: list[str] = []
    failed_outputs: list[str] = []
    edited_files: list[str] = []
    read_files: list[str] = []
    passed_tests = False
    last_step_index = -1
    pending_tool_names: list[str] = []
    summary_parts: list[str] = []

    for raw_line in raw_lines:
        try:
            rec = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        step_idx = rec.get("step_index")
        if isinstance(step_idx, int):
            last_step_index = max(last_step_index, step_idx)
        rec_type = str(rec.get("type") or "").upper()

        if rec_type == "USER_INPUT":
            clean_u = extract_clean_user_request(str(rec.get("content") or ""))
            if clean_u:
                user_messages.append(clean_u)
                summary_parts.append(f"[用户] {clean_u[:320]}")
            pending_tool_names.clear()
            continue

        if rec_type == "PLANNER_RESPONSE":
            pending_tool_names.clear()
            for text_key in ("response", "content", "text"):
                val = rec.get(text_key)
                if isinstance(val, str) and val.strip():
                    assistant_texts.append(val.strip())
                    summary_parts.append(f"[助手结论] {_head_tail_excerpt(val.strip())}")
                    break
            tool_calls = rec.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "").strip()
                    pending_tool_names.append(tname)
                    if tname.startswith("pensieve_"):
                        continue
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    if tname in ("edit_file", "write_file"):
                        p_val = _parse_arg_string(targs.get("Path") or targs.get("path"))
                        if p_val and p_val not in edited_files:
                            edited_files.append(p_val)
                            summary_parts.append(f"[修改文件] {p_val}")
                    elif tname == "read_file":
                        p_val = _parse_arg_string(targs.get("Path") or targs.get("path"))
                        if p_val and p_val not in read_files:
                            read_files.append(p_val)
                    elif tname == "run_command":
                        cmd = _parse_arg_string(targs.get("CommandLine") or targs.get("command"))
                        if cmd:
                            summary_parts.append(f"[执行命令] {cmd[:140]}")
            continue

        if rec_type == "GENERIC":
            matched_tool = pending_tool_names.pop(0) if pending_tool_names else ""
            if matched_tool.startswith("pensieve_") or matched_tool in _NON_FAILURE_TOOLS:
                continue
            content = str(rec.get("content") or "")
            exit_code = rec.get("exit_code")
            is_failed = isinstance(exit_code, int) and exit_code != 0
            truncated = rec.get("truncated_fields")
            if is_failed and isinstance(truncated, list) and "content" in truncated and isinstance(step_idx, int):
                recovered = _lookup_full_transcript_step(path, step_idx)
                if recovered:
                    content = recovered
            cleaned_content = _strip_command_log_boilerplate(content)
            # 严禁把 read_file 文件内容或 exit_code=0 的成功命令（如 rg/git diff）误判为报错日志
            if _SHOWING_LINES_PREFIX_RE.match(cleaned_content) or _CMD_EXIT_ZERO_RE.search(content):
                is_failed = False
                if exit_code == 0 or _CMD_EXIT_ZERO_RE.search(content):
                    if _PASS_TEST_RE.search(cleaned_content):
                        passed_tests = True
                        pass_line = next(
                            (ln.strip() for ln in reversed(cleaned_content.splitlines()) if _PASS_TEST_RE.search(ln)),
                            cleaned_content[-160:],
                        )
                        summary_parts.append(f"[验证通过] {pass_line[:160]}")
                continue
            if is_failed and not _is_noise_command_failure(content, cleaned_content):
                snippet = cleaned_content[:4000]
                if snippet:
                    failed_outputs.append(snippet)
                    err_essence = _summarize_error_for_delta(snippet)
                    if err_essence:
                        summary_parts.append(f"[异常摘要] {err_essence}")
            elif exit_code == 0 and _PASS_TEST_RE.search(cleaned_content):
                passed_tests = True
                pass_line = next(
                    (ln.strip() for ln in reversed(cleaned_content.splitlines()) if _PASS_TEST_RE.search(ln)),
                    cleaned_content[-160:],
                )
                summary_parts.append(f"[验证通过] {pass_line[:160]}")

    summary = _head_tail_excerpt("\n".join(summary_parts), head=1400, tail=1700)[:MAX_DELTA_SUMMARY_CHARS]
    has_delta = bool(user_messages or assistant_texts or failed_outputs or edited_files or passed_tests)
    return {
        "new_byte_offset": consumed_offset,
        "last_step_index": last_step_index,
        "user_messages": user_messages,
        "assistant_texts": assistant_texts,
        "failed_outputs": failed_outputs,
        "edited_files": edited_files,
        "read_files": read_files,
        "passed_test_commands": passed_tests,
        "delta_summary": summary,
        "has_meaningful_delta": has_delta,
    }


def _extract_file_anchors(text: str) -> list[str]:
    found: list[str] = []
    for m in _FILE_ANCHOR_RE.finditer(text or ""):
        cand = m.group(1).strip()
        if cand and cand not in found:
            found.append(cand)
        if len(found) >= 5:
            break
    return found


def _summarize_title(text: str) -> str:
    first_line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    clean = _clean_markdown_inline(re.sub(r"^[#>*\-\d.\s]+", "", first_line))
    if not clean:
        return "思考画板"
    return _smart_truncate(clean, 48)


def _summarize_root_label(text: str) -> str:
    clean = _clean_markdown_inline(re.sub(r"^[#>\s]+", "", str(text or "")))
    if not clean:
        return "核心议题"
    return _smart_truncate(clean, 110)


def _extract_stage1_skeleton_candidates(user_text: str) -> list[dict[str, Any]]:
    """纯确定性 Stage 1 骨架提取：只产 stage='candidate' 虚线假设/追问，绝不下实线 fact 结论。"""
    clean = extract_clean_user_request(user_text)
    ops: list[dict[str, Any]] = []
    seen_labels: set[str] = set()

    # 1. 检测显式多子问题或分点诉求
    raw_segments = [s.strip() for s in re.split(r"[\n。；;]+", clean) if s.strip()]
    questions: list[str] = []
    for seg in raw_segments:
        stripped = _strip_emoji(re.sub(r"^(?:[-*•]|\d+[.、)])\s*", "", seg))
        if len(stripped) < 6:
            continue
        if ("?" in stripped or "？" in stripped) and stripped not in questions:
            questions.append(stripped)
        if len(questions) >= 3:
            break

    if len(questions) >= 2:
        for idx, q in enumerate(questions[:3], start=1):
            label = q[:90]
            if label in seen_labels:
                continue
            seen_labels.add(label)
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f"p_q{idx}",
                    "kind": "ghost_question",
                    "tag": f"关键追问{idx}",
                    "label": label,
                    "parent_id": "p_root",
                    "origin": "node_input",
                    "stage": "candidate",
                }
            )
    elif re.search(r"(?:对比|比较|权衡|选型|还是|\bvs\.?\b)", clean, re.I):
        ops.append(
            {
                "op": "upsert_node",
                "id": "p_cmp_dim",
                "kind": "ghost_question",
                "tag": "权衡维度",
                "label": "待明确各备选方案的收益、复杂度与边界风险",
                "parent_id": "p_root",
                "origin": "node_input",
                "stage": "candidate",
            }
        )
    return ops


def _split_table_cells(line: str) -> list[str]:
    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|") and not trimmed.endswith(r"\|"):
        trimmed = trimmed[:-1]
    # 先保护行内代码中的竖线（如 `a | b`），避免表格拆列误切
    stashed: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(stashed)
        stashed.append(match.group(0))
        return f"\x00TBL{idx}\x00"

    safe = _INLINE_CODE_SPAN_RE.sub(_stash_code, trimmed)
    raw_cells = re.split(r"(?<!\\)\|", safe)
    out: list[str] = []
    for cell in raw_cells:
        restored = cell
        for idx, token in enumerate(stashed):
            restored = restored.replace(f"\x00TBL{idx}\x00", token)
        out.append(_clean_markdown_inline(restored.replace(r"\|", "|")))
    return out


def _is_table_separator_row(row: list[str]) -> bool:
    non_empty = [c for c in row if c]
    return bool(non_empty) and all(_TABLE_SEP_CELL_RE.match(c) for c in non_empty)


def _parse_markdown_table_rows(table_lines: list[str]) -> list[str]:
    """从 Markdown 表格提取最多 3 行高信息密度摘要，严格按列索引对齐表头与单元格（不因空单元格左移错列）。"""
    parsed_rows = [_split_table_cells(ln) for ln in table_lines if "|" in ln]
    parsed_rows = [r for r in parsed_rows if any(c for c in r)]
    if not parsed_rows:
        return []
    headers: list[str] = []
    data_rows: list[list[str]] = []
    sep_idx = next((idx for idx, row in enumerate(parsed_rows) if _is_table_separator_row(row)), -1)
    if sep_idx == 1:
        headers = parsed_rows[0]
        data_rows = parsed_rows[2:]
    elif sep_idx == 0:
        data_rows = parsed_rows[1:]
    else:
        data_rows = parsed_rows

    out: list[str] = []
    for row in data_rows:
        dim = row[0] if row else ""
        value_pairs: list[tuple[int, str]] = [(idx, val) for idx, val in enumerate(row[1:], start=1) if val]
        if not dim or not value_pairs:
            continue
        if len(row) == 2 and len(value_pairs) == 1:
            summary = f"{dim}：{value_pairs[0][1]}"
        else:
            pairs: list[str] = []
            for col_idx, val in value_pairs[:2]:
                hdr = headers[col_idx] if col_idx < len(headers) else ""
                if hdr and len(hdr) <= 12 and hdr not in _GENERIC_TABLE_HEADERS:
                    pairs.append(f"{hdr} {val}")
                else:
                    pairs.append(val)
            summary = f"{dim}：{'；'.join(pairs)}"
        if len(summary) >= 8:
            out.append(_smart_truncate(summary, 86))
        if len(out) >= 3:
            break
    return out


def _is_boilerplate_heading(heading: str) -> bool:
    low = heading.strip().lower()
    return low in _BOILERPLATE_HEADING_EXACT or any(k in low for k in _BOILERPLATE_HEADING_ZH_KEYWORDS)


def _is_action_heading(heading: str) -> bool:
    clean = heading.strip()
    if not clean:
        return False
    low = clean.lower()
    if any(k in low for k in ("结论", "对比", "差异", "根因", "基线")) and not clean.endswith(
        ("建议", "步骤", "行动", "下一步")
    ):
        return False
    return any(k in clean for k in _ACTION_HEADING_ZH_KEYWORDS) or bool(_ACTION_HEADING_EN_RE.search(clean))


def _parse_markdown_sections(markdown_text: str) -> list[dict[str, Any]]:
    """按 Markdown 标题将回复切分为带实质正文的章节块，严格匹配围栏字符避免嵌套代码泄漏。"""
    sections: list[dict[str, Any]] = [{"heading": "", "items": [], "skip": False}]
    fence_char = ""
    fence_len = 0
    table_buf: list[str] = []

    def _flush_table() -> None:
        if not table_buf:
            return
        cur = sections[-1]
        if not cur["skip"]:
            for row_text in _parse_markdown_table_rows(table_buf):
                cur["items"].append({"kind": "table", "title": "", "text": row_text, "is_action": False})
        table_buf.clear()

    for raw_line in (markdown_text or "").splitlines():
        s = raw_line.strip()
        m_fence = _FENCE_OPEN_RE.match(s)
        if m_fence:
            marker = m_fence.group(1)
            if not fence_char:
                _flush_table()
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and s[len(marker) :].strip() == "":
                fence_char = ""
                fence_len = 0
                continue
        if fence_char:
            continue
        if s.startswith("|") and s.count("|") >= 2:
            table_buf.append(s)
            continue
        _flush_table()
        if not s or re.match(r"^(?:---+|\*\*\*+|___+)$", s):
            continue

        m_head = re.match(r"^#{1,4}\s+(.+)$", s)
        if m_head:
            raw_h = _clean_markdown_inline(m_head.group(1))
            clean_h = _HEADING_PREFIX_RE.sub("", raw_h).strip()
            sections.append({"heading": clean_h, "items": [], "skip": _is_boilerplate_heading(clean_h)})
            continue

        cur = sections[-1]
        if cur["skip"]:
            continue

        m_bold_item = re.match(r"^(?:[-*•]|\d+[.、)])\s+\*\*([^*]{1,28})\*\*[：:]\s*(.+)$", s)
        if m_bold_item:
            title_part = _clean_markdown_inline(m_bold_item.group(1))
            detail_part = _clean_markdown_inline(m_bold_item.group(2))
            if detail_part:
                is_act = any(k in title_part for k in _ACTION_BULLET_PREFIX_KEYWORDS)
                cur["items"].append(
                    {
                        "kind": "bullet",
                        "title": title_part,
                        "text": _smart_truncate(f"{title_part}：{detail_part}", 104),
                        "is_action": is_act,
                    }
                )
            continue

        m_plain_item = re.match(r"^(?:[-*•]|\d+[.、)])\s+(.+)$", s)
        if m_plain_item:
            body = _clean_markdown_inline(m_plain_item.group(1))
            if len(body) >= 6 and not _GENERIC_FILLER_RE.match(body) and not _is_low_readability_log_text(body):
                prefix = body.split("：", 1)[0] if "：" in body else (body.split(":", 1)[0] if ":" in body else "")
                is_act = bool(prefix and len(prefix) <= 14 and any(k in prefix for k in _ACTION_BULLET_PREFIX_KEYWORDS))
                cur["items"].append({"kind": "bullet", "title": prefix if len(prefix) <= 14 else "", "text": _smart_truncate(body, 104), "is_action": is_act})
            continue

        prose = _clean_markdown_inline(re.sub(r"^>\s*", "", s))
        if len(prose) < 8 or _GENERIC_FILLER_RE.match(prose) or _is_low_readability_log_text(prose):
            continue
        if prose.endswith(("：", ":")) and len(prose) <= 22:
            continue
        cur["items"].append({"kind": "prose", "title": "", "text": _smart_truncate(prose, 104), "is_action": False})

    _flush_table()

    valid: list[dict[str, Any]] = []
    for sec in sections:
        if sec["skip"]:
            continue
        if sec["items"]:
            valid.append({"heading": sec["heading"], "items": sec["items"]})
        elif sec["heading"] and ("：" in sec["heading"] or ":" in sec["heading"]) and len(sec["heading"]) >= 20:
            # 仅当标题本身已是完整断言句时兜底，绝不把短目录名当卡片
            valid.append(
                {
                    "heading": "",
                    "items": [{"kind": "prose", "title": "", "text": _smart_truncate(sec["heading"], 104), "is_action": False}],
                }
            )
    return valid


def _infer_summary_tag(sections: list[dict[str, Any]], *, is_action: bool) -> str:
    headings = " ".join(str(s.get("heading") or "") for s in sections)
    lead_blob = " ".join(
        str(it.get("text") or "") for s in sections[:2] for it in (s.get("items") or [])[:2]
    )
    combined = f"{headings} {lead_blob}"
    if is_action:
        if any(k in headings for k in ("落地", "建议")):
            return "落地建议"
        if any(k in headings for k in ("修复", "排查")):
            return "修复步骤"
        if any(k in headings for k in ("安装", "启动", "配置", "操作")):
            return "操作步骤"
        return "执行建议"

    for keywords, tag in (
        (("对比", "差异", "区别", "权衡", "选型"), "对比结论"),
        (("根因", "排查", "定位", "故障", "诊断"), "排查结论"),
        (("安装", "部署", "环境"), "安装结果"),
        (("优化", "重构", "性能", "改造"), "优化方案"),
        (("架构", "设计", "方案"), "方案结论"),
    ):
        if any(k in combined for k in keywords):
            return tag

    non_empty_headings = [str(s["heading"]).strip() for s in sections if str(s.get("heading") or "").strip()]
    if len(non_empty_headings) == 1:
        single = non_empty_headings[0]
        if single not in _GENERIC_HEADING_NAMES and 2 <= len(single) <= 6:
            return _safe_tag(single, "核心结论")
    return "核心结论"


def _semantic_tokens(text: str) -> set[str]:
    clean = _clean_markdown_inline(text).lower()
    tokens: set[str] = set()
    for word in re.findall(r"[a-z0-9_.-]{2,}", clean):
        if word not in {"http", "https", "true", "false", "none", "file", "line"}:
            tokens.add(word)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", clean):
        if len(chunk) <= 3:
            tokens.add(chunk)
        else:
            for idx in range(len(chunk) - 1):
                tokens.add(chunk[idx : idx + 2])
    return tokens


def _token_overlap_ratio(a: set[str], b: set[str]) -> tuple[float, float]:
    if not a or not b:
        return 0.0, 0.0
    inter = len(a & b)
    union = len(a | b)
    min_len = min(len(a), len(b))
    return (inter / union if union else 0.0), (inter / min_len if min_len else 0.0)


def _format_note_point(heading: str, point: str, *, include_heading: bool) -> str:
    clean_p = point.strip()
    if include_heading and heading and heading not in _GENERIC_HEADING_NAMES:
        short_h = _smart_truncate(heading, 14).rstrip("…")
        if not clean_p.startswith(short_h) and not clean_p.startswith(heading):
            head_prefix = clean_p[:16]
            sep = " · " if ("：" in head_prefix or ":" in head_prefix) else "："
            return f"• {short_h}{sep}{_smart_truncate(clean_p, 84)}"
    return f"• {_smart_truncate(clean_p, 96)}"


def _synthesize_merged_card(
    sections: list[dict[str, Any]],
    *,
    kind: str,
    anchor_note: str,
) -> dict[str, Any] | None:
    """将同语义组的多个章节合并为单张高密度卡片（label 放总判断，note 分行放各节核心要点）。"""
    if not sections:
        return None
    is_action = kind == "action"
    tag = _infer_summary_tag(sections, is_action=is_action)

    # 选出最具概括力的主句作为 label：优先开篇无标题总论，否则取首节首条实质内容
    lead_sec_idx = 0
    lead_item_idx = 0
    if sections[0]["heading"] == "" and sections[0]["items"]:
        for idx, it in enumerate(sections[0]["items"]):
            if any(k in it["text"] for k in ("结论", "推荐", "根因", "核心", "建议")):
                lead_item_idx = idx
                break
    lead_text = sections[lead_sec_idx]["items"][lead_item_idx]["text"]
    label = _smart_truncate(lead_text, MAX_SUMMARY_LABEL_CHARS)
    used_indices: set[tuple[int, int]] = {(lead_sec_idx, lead_item_idx)}
    used_token_sets = [_semantic_tokens(label)]

    # 按章节均衡收集支撑要点（每节至少贡献 1 条，避免后段章节被前段挤掉）
    note_lines: list[str] = []
    max_note_items = 4

    def _try_add_note(sec_idx: int, item_idx: int, sec_heading: str, item_text: str, *, with_heading: bool) -> bool:
        if len(note_lines) >= max_note_items or (sec_idx, item_idx) in used_indices:
            return False
        used_indices.add((sec_idx, item_idx))
        toks = _semantic_tokens(item_text)
        if any(_token_overlap_ratio(toks, seen)[1] >= 0.82 for seen in used_token_sets if seen and toks):
            return False
        used_token_sets.append(toks)
        note_lines.append(_format_note_point(sec_heading, item_text, include_heading=with_heading))
        return True

    # 第一轮：优先覆盖每个后续章节的首条要点
    for s_idx, sec in enumerate(sections):
        for i_idx, it in enumerate(sec["items"]):
            if (s_idx, i_idx) in used_indices:
                continue
            if _try_add_note(s_idx, i_idx, sec["heading"], it["text"], with_heading=(s_idx != lead_sec_idx)):
                break
    # 第二轮：若配额未满，再补充各章节其余高价值要点
    for s_idx, sec in enumerate(sections):
        for i_idx, it in enumerate(sec["items"]):
            if (s_idx, i_idx) in used_indices:
                continue
            _try_add_note(s_idx, i_idx, sec["heading"], it["text"], with_heading=False)
            if len(note_lines) >= max_note_items:
                break
        if len(note_lines) >= max_note_items:
            break

    # 为参考源码锚点预留预算，确保长要点不会把文件路径腰斩
    clean_anchor = _strip_emoji(anchor_note) if anchor_note else ""
    body_budget = MAX_SUMMARY_NOTE_CHARS - (len(clean_anchor) + 1 if clean_anchor else 0)
    kept_lines: list[str] = []
    used_len = 0
    for ln in note_lines:
        add_len = len(ln) + (1 if kept_lines else 0)
        if kept_lines and used_len + add_len > max(120, body_budget):
            break
        kept_lines.append(ln)
        used_len += add_len
    if clean_anchor:
        kept_lines.append(clean_anchor)

    note = _strip_emoji_multiline("\n".join(kept_lines))[:MAX_SUMMARY_NOTE_CHARS]
    return {"kind": kind, "tag": tag, "label": label, "note": note}


def _resolve_summary_node_id(
    existing_graph: dict[str, Any] | None,
    *,
    kind: str,
    tag: str,
    label: str,
    note: str,
) -> str:
    """多轮去重收敛：同主题原地更新，超出每类上限时合并入最相近旧卡，防止 p_root 无限堆叠。"""
    prefix = "p_sum_a_" if kind == "action" else "p_sum_c_"
    fresh_id = f"{prefix}{hashlib.sha1(f'{tag}:{label}'.encode('utf-8')).hexdigest()[:6]}"
    if not isinstance(existing_graph, dict):
        return fresh_id

    cand_nodes = [
        n
        for n in (existing_graph.get("nodes") or [])
        if isinstance(n, dict)
        and str(n.get("id") or "").startswith("p_sum_")
        and n.get("parent_id") == "p_root"
        and str(n.get("kind") or "") == kind
    ]
    if not cand_nodes:
        return fresh_id

    new_tokens = _semantic_tokens(f"{tag} {label} {note}")
    best_id = ""
    best_score = -1.0
    for node in cand_nodes:
        nid = str(node.get("id") or "")
        old_tag = str(node.get("tag") or "")
        old_tokens = _semantic_tokens(f"{old_tag} {node.get('label') or ''} {node.get('note') or ''}")
        jaccard, overlap = _token_overlap_ratio(new_tokens, old_tokens)
        same_specific_tag = bool(tag and tag == old_tag and tag not in _GENERIC_SUMMARY_TAGS)
        if jaccard >= 0.40 or (overlap >= 0.65 and min(len(new_tokens), len(old_tokens)) >= 4) or (same_specific_tag and jaccard >= 0.30):
            if jaccard > best_score:
                best_score = jaccard
                best_id = nid

    if best_id:
        return best_id

    if len(cand_nodes) >= MAX_SUMMARY_CARDS_PER_KIND:
        # 优先合并入最相近节点；相似度持平时倾向最近一轮，保护首轮基础结论不被覆写
        _, ranked_node = max(
            enumerate(cand_nodes),
            key=lambda pair: (
                _token_overlap_ratio(
                    new_tokens,
                    _semantic_tokens(
                        f"{pair[1].get('tag') or ''} {pair[1].get('label') or ''} {pair[1].get('note') or ''}"
                    ),
                )[0],
                pair[0],
            ),
        )
        return str(ranked_node.get("id") or fresh_id)

    return fresh_id


def _merge_note_with_existing(new_label: str, new_note: str, existing_node: dict[str, Any] | None) -> str:
    """原地更新已有摘要卡时保留未重复的历史高价值要点，避免多轮补充洗掉前轮信息。"""
    if not isinstance(existing_node, dict):
        return new_note
    base_lines = [ln for ln in (new_note or "").splitlines() if ln.strip()]
    anchor_lines = [ln for ln in base_lines if ln.startswith("参考源码：")]
    body_lines = [ln for ln in base_lines if not ln.startswith("参考源码：")]
    seen_sets = [_semantic_tokens(new_label), *(_semantic_tokens(ln) for ln in body_lines)]

    old_candidates: list[str] = []
    old_label = _strip_emoji(str(existing_node.get("label") or ""))
    if old_label:
        old_candidates.append(f"• {_smart_truncate(old_label, 90)}")
    for old_ln in str(existing_node.get("note") or "").splitlines():
        s = old_ln.strip()
        if not s:
            continue
        if s.startswith("参考源码："):
            if not anchor_lines:
                anchor_lines.append(s)
            continue
        old_candidates.append(s if s.startswith("•") else f"• {s}")

    for cand in old_candidates:
        if len(body_lines) >= 4:
            break
        toks = _semantic_tokens(cand)
        if not toks or any(_token_overlap_ratio(toks, seen)[1] >= 0.72 for seen in seen_sets if seen):
            continue
        seen_sets.append(toks)
        body_lines.append(cand)

    anchor_block = anchor_lines[0] if anchor_lines else ""
    budget = MAX_SUMMARY_NOTE_CHARS - (len(anchor_block) + 1 if anchor_block else 0)
    kept: list[str] = []
    used = 0
    for ln in body_lines:
        add_len = len(ln) + (1 if kept else 0)
        if kept and used + add_len > max(120, budget):
            break
        kept.append(ln)
        used += add_len
    if anchor_block:
        kept.append(anchor_block)
    return _strip_emoji_multiline("\n".join(kept))[:MAX_SUMMARY_NOTE_CHARS]


def _extract_stop_conclusions(
    assistant_text: str,
    *,
    existing_graph: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """纯离线 Tier 3 在 Stop 阶段按章节聚合主助手回复：每轮合并为 1 张结论卡 + 可选 1 张行动卡。"""
    stripped = (assistant_text or "").strip()
    if len(stripped) < 30:
        return []
    has_structure = bool(re.search(r"(?:^|\n)(?:#{1,4}\s+|(?:[-*•]|\d+[.、)])\s+|\|.+\|)", stripped))
    if len(stripped) < 60 and not has_structure:
        return []
    sections = _parse_markdown_sections(assistant_text)
    if not sections:
        return []

    anchors = _extract_file_anchors(assistant_text)
    anchor_note = ("参考源码：" + "，".join(anchors[:3])) if anchors else ""

    conclusion_secs: list[dict[str, Any]] = []
    action_secs: list[dict[str, Any]] = []
    for sec in sections:
        if _is_action_heading(sec["heading"]):
            action_secs.append(sec)
        else:
            conclusion_secs.append(sec)

    # 无独立行动章节时，仅当存在 >=2 条显式行动项且仍保留结论主体，才拆出 1 张绿色行动卡
    if not action_secs and conclusion_secs:
        extracted_actions: list[dict[str, Any]] = []
        remaining_conclusions: list[dict[str, Any]] = []
        for sec in conclusion_secs:
            acts = [it for it in sec["items"] if it.get("is_action")]
            others = [it for it in sec["items"] if not it.get("is_action")]
            extracted_actions.extend(acts)
            if others:
                remaining_conclusions.append({"heading": sec["heading"], "items": others})
        if len(extracted_actions) >= 2 and remaining_conclusions:
            conclusion_secs = remaining_conclusions
            action_secs = [{"heading": "执行建议", "items": extracted_actions}]

    cards: list[dict[str, Any]] = []
    if conclusion_secs:
        c_card = _synthesize_merged_card(conclusion_secs, kind="conclusion", anchor_note=anchor_note)
        if c_card is not None:
            cards.append(c_card)
    if action_secs:
        a_card = _synthesize_merged_card(
            action_secs,
            kind="action",
            anchor_note="" if cards else anchor_note,
        )
        if a_card is not None:
            cards.append(a_card)

    existing_by_id = {
        str(n.get("id")): n
        for n in ((existing_graph or {}).get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    ops: list[dict[str, Any]] = []
    for card in cards:
        nid = _resolve_summary_node_id(
            existing_graph,
            kind=card["kind"],
            tag=card["tag"],
            label=card["label"],
            note=card["note"],
        )
        merged_note = _merge_note_with_existing(card["label"], card["note"], existing_by_id.get(nid))
        node_op: dict[str, Any] = {
            "op": "upsert_node",
            "id": nid,
            "kind": card["kind"],
            "tag": card["tag"],
            "label": card["label"],
            "parent_id": "p_root",
            "origin": "node_input",
            "stage": "committed",
        }
        if merged_note:
            node_op["note"] = merged_note
        ops.append(node_op)
    return ops


def _build_file_progress_ops(
    existing_graph: dict[str, Any],
    *,
    edited_files: list[str],
    passed_tests: bool,
) -> list[dict[str, Any]]:
    """当主 Agent 修改了命中卡点源码锚点的文件或测试通过时，确定性推进 dev_status。"""
    ops: list[dict[str, Any]] = []
    norm_edited = [p.replace("\\", "/").lower() for p in edited_files if p]
    for node in existing_graph.get("nodes") or []:
        if not isinstance(node, dict) or not node.get("id"):
            continue
        nid = str(node["id"])
        ds = str(node.get("dev_status") or "")
        blob = f"{node.get('note') or ''} {node.get('label') or ''}".replace("\\", "/").lower()
        file_hit = any(
            ep.endswith(tok) or tok in ep
            for ep in norm_edited
            for tok in (Path(ep).name.lower(), "/".join(ep.split("/")[-2:]))
            if tok and tok in blob
        )
        if file_hit and ds in ("open", "investigating"):
            ops.append(
                {
                    "op": "upsert_node",
                    "id": nid,
                    "kind": node.get("kind") or "fact",
                    "label": node.get("label") or nid,
                    "parent_id": node.get("parent_id"),
                    "dev_status": "verified" if passed_tests else "located",
                    "stage": "committed",
                }
            )
        elif passed_tests and ds == "located":
            ops.append(
                {
                    "op": "upsert_node",
                    "id": nid,
                    "kind": node.get("kind") or "fact",
                    "label": node.get("label") or nid,
                    "parent_id": node.get("parent_id"),
                    "dev_status": "verified",
                    "stage": "committed",
                }
            )
    return ops


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    parsed = urlparse(url)
    if (parsed.hostname or "").strip().lower() in LOOPBACK_HOSTS:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _discover_tier2_llm_config() -> tuple[str, str, str] | None:
    """探测 Tier 2 快速模型配置：(base_url, model_name, api_key)。仅探测显式环境变量（限 http/https）或本机回环 SGLang :30000。"""
    env_url = os.environ.get("PENSIEVE_PARALLEL_API_URL", "").strip().rstrip("/")
    env_model = os.environ.get("PENSIEVE_PARALLEL_MODEL", "").strip()
    env_key = os.environ.get("PENSIEVE_PARALLEL_API_KEY", "").strip()
    if env_url:
        if not _is_http_url(env_url):
            return None
        base = env_url if env_url.endswith("/v1") or "/chat/completions" in env_url else f"{env_url}/v1"
        if env_model:
            return base, env_model, env_key
        # 尝试从 /models 探测默认模型名
        models_url = base.replace("/chat/completions", "") + "/models"
        try:
            req = urllib.request.Request(models_url, headers={"Accept": "application/json"})
            if env_key:
                req.add_header("Authorization", f"Bearer {env_key}")
            with _build_opener(models_url).open(req, timeout=1.5) as resp:
                data = json.loads(resp.read(MAX_HTTP_RESPONSE_BYTES).decode("utf-8", errors="replace"))
            items = data.get("data") if isinstance(data, dict) else None
            if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("id"):
                return base, str(items[0]["id"]), env_key
        except Exception:
            return None
        return None

    # 显式禁止本机探测时跳过
    if os.environ.get("PENSIEVE_PARALLEL_DISABLE_LOCAL_PROBE", "").strip() in ("1", "true"):
        return None
    models_url = f"{LOCAL_SGLANG_URL}/models"
    try:
        req = urllib.request.Request(models_url, headers={"Accept": "application/json"})
        with _build_opener(models_url).open(req, timeout=0.45) as resp:
            data = json.loads(resp.read(MAX_HTTP_RESPONSE_BYTES).decode("utf-8", errors="replace"))
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("id"):
            return LOCAL_SGLANG_URL, str(items[0]["id"]), ""
    except Exception:
        return None
    return None


def _call_tier1_desktop_ops(
    *,
    board_id: str,
    stage: str,
    text: str,
    existing_graph: dict[str, Any],
) -> list[dict[str, Any]]:
    """Tier 1：借助运行中的 Pensieve 桌面端（SGLang 双模型 / Deep API）干跑生成增量语义卡片。"""
    clean_text = (text or "").strip()
    if len(clean_text) < 16:
        return []
    try:
        bridge = _get_agent_bridge_module()
        res = bridge.call_agent_api(
            "POST",
            "/api/agent/v1/thinking/generate-cards",
            {
                "text": clean_text[:3000],
                "board_id": board_id,
                "persist_board_id": None,
            },
            timeout=10.0,
        )
    except Exception:
        return []
    nodes = res.get("nodes") if isinstance(res, dict) else None
    if not isinstance(nodes, list):
        return []
    existing_ids = {
        str(n.get("id"))
        for n in (existing_graph.get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    raw_ops: list[dict[str, Any]] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "").strip()
        if not nid or nid in existing_ids or nid == "p_root":
            continue
        raw_ops.append(
            {
                "op": "upsert_node",
                "id": nid,
                "kind": n.get("kind"),
                "tag": n.get("tag"),
                "label": n.get("label"),
                "parent_id": n.get("parent_id") or "p_root",
                "stage": "candidate" if stage == "stage1" else (n.get("stage") or "committed"),
                "dev_status": n.get("dev_status"),
                "note": n.get("note"),
                "latex": n.get("latex"),
            }
        )
    return raw_ops


def _call_tier2_llm_ops(
    *,
    stage: str,
    outline_md: str,
    delta_text: str,
    user_request: str,
) -> list[dict[str, Any]]:
    cfg = _discover_tier2_llm_config()
    if cfg is None:
        return []
    base_url, model_name, api_key = cfg
    chat_url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    if stage == "stage1":
        sys_prompt = STAGE1_LLM_SYSTEM_PROMPT
        user_msg = f"当前画板大纲：\n{outline_md or '(空)'}\n\n用户诉求：\n{user_request[:1200]}"
    else:
        sys_prompt = STAGE2_LLM_SYSTEM_PROMPT
        user_msg = (
            f"当前画板大纲：\n{outline_md or '(空)'}\n\n"
            f"本轮增量进展（已去噪，请提炼为高可读性结论判断，勿照抄日志）：\n{_head_tail_excerpt(delta_text, head=1100, tail=1300)}"
        )

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.2,
        "max_tokens": 550,
    }
    lower_model = model_name.lower()
    if "qwen4" in lower_model:
        # 严格遵守 AGENTS.md: Qwen4 reasoning_effort 仅限 off/low/high/xhigh
        payload["reasoning_effort"] = "off" if stage == "stage1" else "low"
    elif "qwen3" in lower_model:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        chat_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with _build_opener(chat_url).open(req, timeout=8.0) as resp:
            body = json.loads(resp.read(MAX_HTTP_RESPONSE_BYTES).decode("utf-8", errors="replace"))
    except Exception:
        return []
    try:
        content = str(body["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return []
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return []
    try:
        parsed = json.loads(match.group(0))
    except ValueError:
        return []
    raw_ops = parsed.get("ops") if isinstance(parsed, dict) else None
    return raw_ops if isinstance(raw_ops, list) else []


def sanitize_parallel_ops(
    raw_ops: list[dict[str, Any]],
    *,
    stage: str,
    existing_graph: dict[str, Any],
) -> list[dict[str, Any]]:
    """严格硬约束两阶段语义隔离：Stage 1 强制 candidate 且禁 fact/verified；Stage 2 禁删 committed/p_root。"""
    existing_by_id = {
        str(n.get("id")): n
        for n in (existing_graph.get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    valid_parent_ids = set(existing_by_id.keys()) | {"p_root"}
    cleaned: list[dict[str, Any]] = []

    for item in raw_ops[:6]:
        if not isinstance(item, dict):
            continue
        op_type = str(item.get("op") or "upsert_node").strip()
        nid = str(item.get("id") or "").strip()[:64]
        if not nid:
            continue

        if op_type == "remove_node":
            if stage == "stage1" or nid == "p_root":
                continue
            target = existing_by_id.get(nid)
            if target is None or target.get("stage") != "candidate":
                continue
            cleaned.append({"op": "remove_node", "id": nid})
            continue

        if op_type != "upsert_node":
            continue
        label = _strip_emoji(str(item.get("label") or ""))[:140]
        if not label or _is_low_readability_log_text(label):
            continue

        raw_kind = str(item.get("kind") or "").strip()
        if stage == "stage1":
            kind = raw_kind if raw_kind in _STAGE1_ALLOWED_LLM_KINDS else "ghost_question"
            node_stage = "candidate"
            dev_status = None
        else:
            kind = raw_kind if raw_kind in _STAGE2_ALLOWED_LLM_KINDS else "fact"
            node_stage = "candidate" if item.get("stage") == "candidate" else "committed"
            raw_ds = str(item.get("dev_status") or "").strip()
            dev_status = raw_ds if raw_ds in _VALID_DEV_STATUSES else None

        parent_id = str(item.get("parent_id") or "p_root").strip()
        if parent_id not in valid_parent_ids or parent_id == nid:
            parent_id = "p_root"

        raw_tag = item.get("tag")
        if str(raw_tag or "").strip() in ("日志分诊", "日志上下文"):
            raw_tag = ""
        op_out: dict[str, Any] = {
            "op": "upsert_node",
            "id": nid,
            "kind": kind,
            "tag": _safe_tag(raw_tag, "待验证假设" if stage == "stage1" else "核心判断"),
            "label": label,
            "parent_id": parent_id,
            "origin": "node_input",
            "stage": node_stage,
        }
        if dev_status:
            op_out["dev_status"] = dev_status
        note_clean = _strip_command_log_boilerplate(str(item.get("note") or ""))
        note = _strip_emoji_multiline(note_clean)[:MAX_SUMMARY_NOTE_CHARS]
        if note and not _is_low_readability_log_text(note):
            op_out["note"] = note
        if kind == "formula" and isinstance(item.get("latex"), str) and item["latex"].strip():
            op_out["latex"] = item["latex"].strip()[:500]
        # 阶段2 强制收敛：同一批次内若 LLM 吐出多张平铺在 p_root 下的黄色 conclusion 卡，自动合入首张卡的 note
        if stage == "stage2" and kind == "conclusion" and parent_id == "p_root":
            first_conc = next(
                (c for c in cleaned if c.get("op") == "upsert_node" and c.get("kind") == "conclusion" and c.get("parent_id") == "p_root"),
                None,
            )
            if first_conc is not None and first_conc.get("id") != nid:
                extra_parts = [f"• {label}"]
                if op_out.get("note"):
                    extra_parts.append(str(op_out["note"]))
                combined_note = "\n".join(p for p in (first_conc.get("note") or "", *extra_parts) if p)
                first_conc["note"] = _strip_emoji_multiline(combined_note)[:MAX_SUMMARY_NOTE_CHARS]
                continue
        valid_parent_ids.add(nid)
        cleaned.append(op_out)
    return cleaned


def _storage_read_board(data_dir: Path, board_id: str, *, use_desktop: bool) -> dict[str, Any] | None:
    if use_desktop:
        bridge = _get_agent_bridge_module()
        try:
            return bridge.call_agent_api("GET", f"/api/agent/v1/boards/{quote(board_id, safe='')}", timeout=5.0)
        except Exception:
            return None
    lite_mod = _get_lite_store_module()
    store = lite_mod.LiteBoardStore(lite_mod.default_lite_db_path(str(data_dir)))
    try:
        return store.get_board(board_id)
    finally:
        store.close()


def _storage_push_ops(
    data_dir: Path,
    *,
    board_id: str,
    title: str | None,
    workspace_root: str | None,
    ops: list[dict[str, Any]],
    use_desktop: bool,
    source_tag: str,
) -> dict[str, Any] | None:
    if not ops:
        return None
    if use_desktop:
        bridge = _get_agent_bridge_module()
        payload: dict[str, Any] = {"board_id": board_id, "ops": ops, "replace_graph": False}
        if title:
            payload["title"] = title
        try:
            return bridge.call_agent_api("POST", "/api/agent/v1/boards/push-cards", payload, timeout=10.0)
        except Exception:
            return None
    lite_mod = _get_lite_store_module()
    store = lite_mod.LiteBoardStore(lite_mod.default_lite_db_path(str(data_dir)))
    try:
        return store.push_cards(
            board_id=board_id,
            title=title,
            workspace_root=workspace_root,
            ops=ops,
            metrics={"source": source_tag, "topology": "concept_hierarchy"},
        )
    finally:
        store.close()


def _storage_recall_pitfalls(
    data_dir: Path,
    keywords: list[str],
    *,
    exclude_board_id: str,
    use_desktop: bool,
) -> list[dict[str, Any]]:
    if not keywords:
        return []
    if use_desktop:
        bridge = _get_agent_bridge_module()
        hits: list[dict[str, Any]] = []
        try:
            q = " ".join(keywords[:3])
            res = bridge.call_agent_api("GET", f"/api/agent/v1/search?q={quote(q, safe='')}&scope=all&limit=5", timeout=3.0)
            for item in (res.get("hits") or [])[:3]:
                if isinstance(item, dict) and item.get("board_id") != exclude_board_id:
                    hits.append(
                        {
                            "source_kind": str(item.get("kind") or "card"),
                            "board_id": item.get("board_id"),
                            "doc_id": item.get("doc_id"),
                            "board_title": str(item.get("badge") or "历史知识库"),
                            "label": str(item.get("title") or ""),
                            "note": str(item.get("snippet") or ""),
                            "dev_status": "pitfall" if item.get("dev_status") == "pitfall" else "verified",
                            "matched_keywords": keywords[:3],
                        }
                    )
        except Exception:
            return []
        return hits
    lite_mod = _get_lite_store_module()
    store = lite_mod.LiteBoardStore(lite_mod.default_lite_db_path(str(data_dir)))
    try:
        return store.recall_pitfall_candidates(keywords, exclude_board_id=exclude_board_id, limit=3)
    finally:
        store.close()


def _desktop_available() -> bool:
    try:
        bridge = _get_agent_bridge_module()
        return bool(bridge._can_reach_desktop_api())
    except Exception:
        return False


def _extract_stage1_keywords(text: str, anchors: list[str]) -> list[str]:
    """从首轮用户诉求提取中英文技术关键词，供历史踩坑召回（不依赖内部私有函数签名）。"""
    seen: set[str] = set()
    out: list[str] = []
    stop = frozenset(
        {"error", "exception", "traceback", "file", "line", "from", "import", "none", "true", "false", "this", "that", "with"}
    )

    def _push(tok: str) -> None:
        clean = tok.strip()
        low = clean.lower()
        if len(clean) < 2 or low in seen or low in stop:
            return
        seen.add(low)
        out.append(clean)

    for anchor in anchors:
        base = anchor.split(":")[0]
        _push(Path(base).name)
        _push(Path(base).stem)
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_.-]{2,31}", text or ""):
        _push(m.group(0))
    for m in re.finditer(r"[\u4e00-\u9fff]{2,6}", text or ""):
        cand = m.group(0)
        if cand not in ("为什么", "怎么", "如何", "帮我", "一下", "出现", "问题", "这个", "那个"):
            _push(cand)
        if len(out) >= 10:
            break
    return out[:10]


def _log_worker_error(data_dir: Path, context: str, exc: BaseException) -> None:
    try:
        log_path = data_dir / SESSION_DIR_NAME / "worker.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > 128 * 1024:
            log_path.write_text("", encoding="utf-8")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{_now_iso()}] {context}: {type(exc).__name__}: {exc}\n")
    except OSError:
        pass


def _run_stage1(
    *,
    data_dir: Path,
    board_id: str,
    user_input: str,
    workspace_root: str | None,
    use_desktop: bool,
) -> None:
    lite_mod = _get_lite_store_module()
    clean_req = extract_clean_user_request(user_input)
    if not clean_req:
        return
    title = _summarize_title(clean_req)
    anchors = _extract_file_anchors(clean_req)
    has_diag = bool(_DIAGNOSTIC_SIGNAL_RE.search(clean_req))

    root_op: dict[str, Any] = {
        "op": "upsert_node",
        "id": "p_root",
        "kind": "issue",
        "tag": "线上排障" if has_diag else "核心议题",
        "label": _summarize_root_label(clean_req),
        "parent_id": None,
        "origin": "node_input",
        "stage": "committed",
    }
    if has_diag:
        root_op["dev_status"] = "investigating"
    if anchors:
        root_op["note"] = "涉及源码：" + "，".join(anchors[:4])

    ops: list[dict[str, Any]] = [root_op]
    existing_ids = {"p_root"}

    if has_diag:
        plan = lite_mod.parse_diagnostic_to_graph_ops(clean_req, parent_node_id="p_root")
        ops.extend(plan["ops"])
        existing_ids.update(str(op.get("id")) for op in plan["ops"] if op.get("id"))
        kws = list(plan.get("keywords") or [])
    else:
        kws = _extract_stage1_keywords(clean_req, anchors)
        skeleton_ops = _extract_stage1_skeleton_candidates(clean_req)
        ops.extend(skeleton_ops)
        existing_ids.update(str(op.get("id")) for op in skeleton_ops if op.get("id"))

    if kws:
        recalled = _storage_recall_pitfalls(data_dir, kws, exclude_board_id=board_id, use_desktop=use_desktop)
        recall_ops, _ = lite_mod.build_pitfall_recall_ops(
            root_node_id="p_root",
            hits=recalled,
            existing_node_ids=existing_ids,
            max_items=2,
        )
        ops.extend(recall_ops)

    saved = _storage_push_ops(
        data_dir,
        board_id=board_id,
        title=title,
        workspace_root=workspace_root,
        ops=ops,
        use_desktop=use_desktop,
        source_tag="parallel_stage1_deterministic",
    )

    # 可选 Tier 1 桌面端 / Tier 2 本地 SGLang 补全 2–3 张 candidate 虚线拆解假设
    current_graph = (saved or {}).get("graph") or {"nodes": [], "edges": []}
    _, outline_md, _ = lite_mod.project_agent_board_view_connected(current_graph, "outline")
    raw_llm_ops: list[dict[str, Any]] = []
    if use_desktop:
        raw_llm_ops = _call_tier1_desktop_ops(
            board_id=board_id,
            stage="stage1",
            text=clean_req,
            existing_graph=current_graph,
        )
    if not raw_llm_ops:
        raw_llm_ops = _call_tier2_llm_ops(
            stage="stage1",
            outline_md=outline_md or "",
            delta_text="",
            user_request=clean_req,
        )
    safe_llm_ops = sanitize_parallel_ops(raw_llm_ops, stage="stage1", existing_graph=current_graph)
    if safe_llm_ops:
        _storage_push_ops(
            data_dir,
            board_id=board_id,
            title=None,
            workspace_root=workspace_root,
            ops=safe_llm_ops,
            use_desktop=use_desktop,
            source_tag="parallel_stage1_llm",
        )


def _run_stage2(
    *,
    data_dir: Path,
    conversation_id: str,
    board_id: str,
    transcript_path: str | None,
    workspace_root: str | None,
    event_name: str,
    use_desktop: bool,
) -> None:
    lite_mod = _get_lite_store_module()
    state = load_session_state(data_dir, conversation_id)
    prev_offset = int(state.get("transcript_byte_offset") or 0)
    delta = read_transcript_delta(transcript_path, prev_offset)

    def _commit_cursor() -> None:
        def _mut(cur: dict[str, Any]) -> dict[str, Any]:
            cur["transcript_byte_offset"] = max(int(cur.get("transcript_byte_offset") or 0), int(delta["new_byte_offset"]))
            if delta["last_step_index"] >= 0:
                cur["last_step_index"] = max(int(cur.get("last_step_index") or -1), int(delta["last_step_index"]))
            return cur
        update_session_state(data_dir, conversation_id, _mut)

    if not delta["has_meaningful_delta"]:
        if delta["new_byte_offset"] > prev_offset:
            _commit_cursor()
        return

    found = _storage_read_board(data_dir, board_id, use_desktop=use_desktop)
    if found is None and use_desktop:
        # 桌面端瞬时读失败时不推进字节游标，等待下一次触发安全重试
        return
    existing_graph = (found or {}).get("graph") or {"nodes": [], "edges": []}
    existing_ids = {str(n.get("id")) for n in existing_graph.get("nodes") or [] if isinstance(n, dict) and n.get("id")}
    ops: list[dict[str, Any]] = []

    if "p_root" not in existing_ids and delta["user_messages"]:
        first_u = delta["user_messages"][0]
        ops.append(
            {
                "op": "upsert_node",
                "id": "p_root",
                "kind": "issue",
                "tag": "核心议题",
                "label": _summarize_root_label(first_u),
                "parent_id": None,
                "origin": "node_input",
                "stage": "committed",
            }
        )
        existing_ids.add("p_root")

    # 1. 仅对真实项目结构化报错提炼 1 张精炼可读卡（绝不把一次失败炸成 4-7 张堆栈/日志子卡）
    has_resolved_turn = event_name == "Stop" and (
        bool(delta["passed_test_commands"]) or bool(delta["assistant_texts"])
    )
    if not has_resolved_turn:
        tag_by_diag_kind = {
            "python_traceback": "异常卡点",
            "js_stack": "运行异常",
            "test_report": "单测未过",
            "compiler_diag": "编译报错",
        }
        existing_diag_count = sum(
            1
            for n in (existing_graph.get("nodes") or [])
            if isinstance(n, dict) and str(n.get("id") or "").startswith(("p_diag_", "diag_"))
        )
        for err_text in delta["failed_outputs"][:1]:
            if existing_diag_count >= 2:
                break
            plan = lite_mod.parse_diagnostic_to_graph_ops(err_text, parent_node_id="p_root")
            diag_kind = str(plan.get("diagnostic_kind") or "")
            if diag_kind not in _STRUCTURED_AUTO_DIAG_KINDS:
                continue
            anchors = plan.get("anchors") or []
            if anchors and all(_SCRATCH_SCRIPT_PATH_RE.search(str(a.get("path") or "")) for a in anchors):
                continue
            plan_root = next((op for op in (plan.get("ops") or []) if op.get("id") == plan.get("root_node_id")), None)
            if not isinstance(plan_root, dict):
                continue
            compact_label = _smart_truncate(_strip_emoji(str(plan_root.get("label") or "")), 96)
            if not compact_label or _is_low_readability_log_text(compact_label):
                continue
            note_lines: list[str] = []
            root_note = _strip_emoji(str(plan_root.get("note") or ""))
            if root_note:
                note_lines.append(f"• {_smart_truncate(root_note, 110)}")
            proj_anchors = [
                str(a.get("canonical") or "")
                for a in anchors
                if a.get("canonical") and not _SCRATCH_SCRIPT_PATH_RE.search(str(a.get("path") or ""))
            ]
            if proj_anchors and not any(proj_anchors[0] in ln for ln in note_lines):
                note_lines.append("• 定位源码：" + "，".join(proj_anchors[:3]))
            compact_id = f"p_diag_{hashlib.sha1(compact_label.encode('utf-8')).hexdigest()[:6]}"
            compact_op: dict[str, Any] = {
                "op": "upsert_node",
                "id": compact_id,
                "kind": "issue",
                "tag": tag_by_diag_kind.get(diag_kind, "异常卡点"),
                "dev_status": "open",
                "label": compact_label,
                "parent_id": "p_root",
                "origin": "node_input",
                "stage": "committed",
            }
            if note_lines:
                compact_op["note"] = "\n".join(note_lines)[:320]
            ops.append(compact_op)
            existing_ids.add(compact_id)
            existing_diag_count += 1
            if plan.get("keywords"):
                recalled = _storage_recall_pitfalls(
                    data_dir,
                    list(plan["keywords"]),
                    exclude_board_id=board_id,
                    use_desktop=use_desktop,
                )
                recall_ops, _ = lite_mod.build_pitfall_recall_ops(
                    root_node_id=compact_id,
                    hits=recalled,
                    existing_node_ids=existing_ids,
                    max_items=1,
                )
                ops.extend(recall_ops)

    # 2. 文件修改与测试通过确定性推进 dev_status
    if delta["edited_files"] or delta["passed_test_commands"]:
        ops.extend(
            _build_file_progress_ops(
                existing_graph,
                edited_files=delta["edited_files"],
                passed_tests=bool(delta["passed_test_commands"]),
            )
        )

    if ops:
        saved = _storage_push_ops(
            data_dir,
            board_id=board_id,
            title=None,
            workspace_root=workspace_root,
            ops=ops,
            use_desktop=use_desktop,
            source_tag="parallel_stage2_deterministic",
        )
        if saved is None:
            # 确定性落库瞬时失败时不推进游标，避免永久跳过报错与状态更新
            return
        if isinstance(saved.get("graph"), dict):
            existing_graph = saved["graph"]

    _commit_cursor()

    # 3. 语义收敛（Tier 1 桌面端 → Tier 2 本地 SGLang/API → Tier 3 Stop 阶段纯离线结论抽取）
    _, outline_md, _ = lite_mod.project_agent_board_view_connected(existing_graph, "outline")
    raw_llm_ops: list[dict[str, Any]] = []
    if use_desktop:
        raw_llm_ops = _call_tier1_desktop_ops(
            board_id=board_id,
            stage="stage2",
            text=delta["delta_summary"],
            existing_graph=existing_graph,
        )
    if not raw_llm_ops:
        raw_llm_ops = _call_tier2_llm_ops(
            stage="stage2",
            outline_md=outline_md or "",
            delta_text=delta["delta_summary"],
            user_request="",
        )
    safe_llm_ops = sanitize_parallel_ops(raw_llm_ops, stage="stage2", existing_graph=existing_graph)
    if safe_llm_ops:
        _storage_push_ops(
            data_dir,
            board_id=board_id,
            title=None,
            workspace_root=workspace_root,
            ops=safe_llm_ops,
            use_desktop=use_desktop,
            source_tag="parallel_stage2_llm",
        )
        return

    if event_name == "Stop" and delta["assistant_texts"]:
        fallback_ops = _extract_stop_conclusions(
            delta["assistant_texts"][-1],
            existing_graph=existing_graph,
        )
        if fallback_ops:
            _storage_push_ops(
                data_dir,
                board_id=board_id,
                title=None,
                workspace_root=workspace_root,
                ops=fallback_ops,
                use_desktop=use_desktop,
                source_tag="parallel_stage2_offline_summary",
            )


def run_worker_job(
    *,
    data_dir: Path,
    conversation_id: str,
    board_id: str,
    stage: str,
    event_name: str,
    user_input: str = "",
    transcript_path: str | None = None,
    workspace_root: str | None = None,
    use_desktop: bool | None = None,
) -> int:
    if not acquire_worker_lease(data_dir, conversation_id):
        mark_pending_trigger(data_dir, conversation_id)
        return 0
    try:
        resolved_desktop = _desktop_available() if use_desktop is None else bool(use_desktop)
        current_stage = stage
        for pass_idx in range(MAX_WORKER_PASSES):
            if current_stage == "stage1" and pass_idx == 0:
                _run_stage1(
                    data_dir=data_dir,
                    board_id=board_id,
                    user_input=user_input,
                    workspace_root=workspace_root,
                    use_desktop=resolved_desktop,
                )
            else:
                _run_stage2(
                    data_dir=data_dir,
                    conversation_id=conversation_id,
                    board_id=board_id,
                    transcript_path=transcript_path,
                    workspace_root=workspace_root,
                    event_name=event_name,
                    use_desktop=resolved_desktop,
                )
            if not consume_pending_trigger(data_dir, conversation_id):
                break
            current_stage = "stage2"
        return 0
    except Exception as exc:
        _log_worker_error(data_dir, f"run_worker_job({conversation_id}, {stage}, {event_name})", exc)
        return 0
    finally:
        release_worker_lease(data_dir, conversation_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pensieve 并行伴随思考画板后台 Worker")
    parser.add_argument("--data-dir", help="插件持久数据目录")
    parser.add_argument("--conversation-id", required=True)
    parser.add_argument("--board-id", required=True)
    parser.add_argument("--stage", choices=("stage1", "stage2"), default="stage2")
    parser.add_argument("--event", default="Stop")
    parser.add_argument("--transcript-path", default="")
    parser.add_argument("--workspace-root", default="")
    parser.add_argument("--user-input-file", default="")
    parser.add_argument("--use-desktop", choices=("auto", "yes", "no"), default="auto")
    args = parser.parse_args(argv)

    data_dir = resolve_plugin_data_dir(args.data_dir)
    hydrate_plugin_mcp_env()
    user_input = ""
    if args.user_input_file:
        up = Path(args.user_input_file)
        try:
            user_input = up.read_text(encoding="utf-8", errors="replace")
        except OSError:
            user_input = ""
        finally:
            try:
                allowed_dir = (data_dir / SESSION_DIR_NAME).resolve()
                if up.name.startswith(".input-") and up.resolve().parent == allowed_dir:
                    up.unlink(missing_ok=True)
            except OSError:
                pass

    use_desktop_opt: bool | None = None
    if args.use_desktop == "yes":
        use_desktop_opt = True
    elif args.use_desktop == "no":
        use_desktop_opt = False

    return run_worker_job(
        data_dir=data_dir,
        conversation_id=args.conversation_id,
        board_id=args.board_id,
        stage=args.stage,
        event_name=args.event,
        user_input=user_input,
        transcript_path=args.transcript_path or None,
        workspace_root=args.workspace_root or None,
        use_desktop=use_desktop_opt,
    )


if __name__ == "__main__":
    raise SystemExit(main())
