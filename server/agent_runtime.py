"""Pi execution boundary; direct HTTP is an explicit rollback switch."""
from __future__ import annotations
from collections.abc import Callable
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)

VALID_QWEN4_EFFORTS = frozenset({'off', 'low', 'high', 'xhigh'})
_DEFAULT_NODE_FALLBACKS: tuple[str, ...] = (
    '/tools/node/bin/node',
    '/usr/local/bin/node',
    '/opt/homebrew/bin/node',
    '/usr/bin/node',
)


def resolve_node_bin(*, fallback_candidates: tuple[str, ...] = _DEFAULT_NODE_FALLBACKS) -> str:
    """解析 Pi Runtime 的 Node 可执行文件：优先 PENSIEVE_NODE_BIN -> PATH -> 常见标准安装路径（含 Colab /tools/node/bin）。"""
    explicit = (os.environ.get('PENSIEVE_NODE_BIN') or '').strip()
    if explicit:
        return explicit
    found = shutil.which('node')
    if found:
        return found
    for cand in fallback_candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return 'node'

# 测试显式注入的全局传输层（例如 httpx.MockTransport）；生产态为 None，
# 测试与生产共用同一套 httpx.Client 超时、代理与离线策略，不再探测 httpx.post 补丁。
DEFAULT_HTTP_TRANSPORT: Any = None


def post_json_respecting_offline(
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any],
    timeout: float,
    httpx_mod: Any = None,
    post_fn: Callable[..., Any] | None = None,
    transport: Any = None,
) -> Any:
    """发 JSON POST：支持显式注入 ``transport`` / ``post_fn``，生产与测试统一经过 Client 策略。"""
    if post_fn is not None:
        return post_fn(url, headers=headers, json=json_body, timeout=timeout)
    import httpx

    mod = httpx if httpx_mod is None else httpx_mod
    resolved_transport = transport if transport is not None else DEFAULT_HTTP_TRANSPORT
    client_kwargs: dict[str, Any] = {
        'timeout': timeout,
        'trust_env': should_trust_env(url),
    }
    if resolved_transport is not None:
        client_kwargs['transport'] = resolved_transport
    with mod.Client(**client_kwargs) as client:
        return client.post(url, headers=headers, json=json_body)


def is_offline_mode() -> bool:
    return os.environ.get('PENSIEVE_OFFLINE', '0').strip().lower() in ('1', 'true', 'yes', 'on')


def is_local_or_private_url(base_url: str) -> bool:
    """判断 URL 主机是否属于本机环回、.local、局域网 RFC1918、链路本地或 Tailscale 内网。"""
    try:
        host = (urlparse(base_url).hostname or '').strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ('localhost', '127.0.0.1', '::1') or host.endswith('.local'):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip in ipaddress.ip_network('100.64.0.0/10')
        )
    except ValueError:
        return False


def should_trust_env(base_url: str) -> bool:
    """本机、局域网、Tailscale 与离线模式直连，避免系统/SOCKS 代理阻断本地 SGLang。"""
    if is_offline_mode():
        return False
    return not is_local_or_private_url(base_url)


def adapt_extract_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """按目标模型系列统一适配提取请求参数（Qwen3 禁长思考、Qwen4 限 low 档、GLM-5.3 保留 low）。"""
    adapted = dict(payload)
    model = str(adapted.get('model') or '')
    lowered = model.strip().lower()
    if lowered.startswith('glm-5.3'):
        adapted.setdefault('reasoning_effort', 'low')
    elif ('qwen3' in lowered or 'daisyrose' in lowered) and 'qwen4' not in lowered:
        # Qwen3 / Qwen3.8 (DaisyRose) 结构化提取默认关闭 <think> 避免长思考拖慢与 temperature=0 复读截断，
        # 同时移除 Qwen4 专属 reasoning_effort 防止模板报 400/422。
        adapted.pop('reasoning_effort', None)
        kwargs = dict(adapted.get('chat_template_kwargs') or {})
        kwargs.setdefault('enable_thinking', False)
        adapted['chat_template_kwargs'] = kwargs
    elif 'qwen4' in lowered:
        effort = str(adapted.get('reasoning_effort') or 'low').strip().lower()
        if effort not in VALID_QWEN4_EFFORTS:
            effort = 'low'
        adapted['reasoning_effort'] = effort
    return adapted


class ModelCallError(ValueError):
    """模型调用失败。

    显式携带 ``retryable``、受控错误码 ``code``、阶段 ``stage`` 与 ``correlation_id``，
    对外只暴露稳定安全文案，避免将子进程堆栈、本机路径或正文片段透传给调用方。
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        code: str = 'model_call_failed',
        stage: str = 'provider',
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.code = code
        self.stage = stage
        self.correlation_id = correlation_id or f'mc-{uuid.uuid4().hex[:8]}'


# 值得重试的 HTTP 状态：限流、上游暂时不可用、网关/超时类。
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_ALLOWED_STAGES = frozenset({'config', 'validation', 'provider', 'execution', 'parse', 'runtime'})
_HTTP_CODE_RE = re.compile(r'^http_([1-5][0-9]{2})$')
_POSIX_NODE_CODES = ('ENOENT', 'EACCES', 'EPERM', 'ERR_MODULE_NOT_FOUND', 'MODULE_NOT_FOUND')

_PI_CODE_MESSAGES: dict[str, str] = {
    'timeout': '模型请求超时，请稍后重试',
    'network_error': '模型请求失败：网络错误，请检查网络与模型配置',
    'provider_not_configured': '未配置模型端点或密钥，请在「模型设置」中配置',
    'output_truncated': '模型输出被长度截断，请缩短输入或重试',
    'invalid_json': '模型返回了非 JSON 输出，请检查模型配置',
    'input_too_large': '输入内容超过单次模型请求上限',
    'unsupported_task': '当前运行时不支持该模型任务类型',
    'invalid_messages': '模型请求消息格式不合法',
    'turn_budget_exceeded': '单次模型调用超出轮次预算',
    'unexpected_tool_call': '模型返回了未授权的工具调用',
    'provider_failed_or_incomplete': '模型请求未正常完成，请稍后重试',
}
# 仅允许对外输出已登记的稳定错误码；任何未知/未登记字符串一律归一化为 pi_runtime_error。
_REGISTERED_PI_CODES = frozenset(_PI_CODE_MESSAGES) | frozenset(_POSIX_NODE_CODES) | frozenset({
    'pi_runtime_error',
    'http_error',
    'node_not_found',
})


def _parse_pi_stderr(stderr: str) -> tuple[str, str, bool, int | None]:
    """从 Pi 子进程 stderr 中仅提取白名单错误码、阶段与可重试标记；绝不透传原始堆栈、路径或未知错误码。"""
    text = (stderr or '').strip()
    if text:
        for line in reversed(text.splitlines()):
            raw = line.strip()
            if not (raw.startswith('{') and raw.endswith('}')):
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            raw_code = str(parsed.get('code') or '').strip()
            raw_stage = str(parsed.get('stage') or 'runtime').strip()
            stage = raw_stage if raw_stage in _ALLOWED_STAGES else 'runtime'
            raw_status = parsed.get('http_status')
            http_status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None

            http_match = _HTTP_CODE_RE.fullmatch(raw_code)
            if raw_code in _REGISTERED_PI_CODES:
                code = raw_code
            elif http_match is not None:
                code = raw_code
                if http_status is None:
                    http_status = int(http_match.group(1))
            elif http_status is not None:
                code = f'http_{http_status}'
            else:
                # 未登记的未知 code 绝不原样透传到对外文案或日志
                code = 'pi_runtime_error'

            if code == 'pi_runtime_error' and http_status is None:
                retryable = False
            elif isinstance(parsed.get('retryable'), bool):
                retryable = parsed['retryable']
            elif http_status is not None:
                retryable = http_status in _RETRYABLE_STATUS
            else:
                retryable = False
            return code, stage, retryable, http_status
        for token in _POSIX_NODE_CODES:
            if re.search(rf'\b{re.escape(token)}\b', text):
                return token, 'runtime', False, None
    return 'pi_runtime_error', 'runtime', False, None


def _log_model_call_failure(
    *,
    correlation_id: str,
    runtime: str,
    kind: str,
    code: str,
    stage: str,
    retryable: bool,
    http_status: int | None = None,
    returncode: int | None = None,
) -> None:
    logger.warning(
        'model_call_failed correlation_id=%s runtime=%s kind=%s code=%s stage=%s retryable=%s http_status=%s returncode=%s',
        correlation_id,
        runtime,
        kind,
        code,
        stage,
        retryable,
        http_status,
        returncode,
    )


def complete(
    payload: dict[str, Any],
    base_url: str,
    api_key: str,
    *,
    kind: str,
    timeout: float,
    post_fn: Callable[..., Any] | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    runtime = os.environ.get('PENSIEVE_AGENT_RUNTIME', 'pi')
    if runtime == 'direct':
        import httpx
        direct_payload = adapt_extract_payload(payload)
        cid = f'mc-{uuid.uuid4().hex[:8]}'
        try:
            response = post_json_respecting_offline(
                base_url.rstrip('/') + '/chat/completions',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json_body=direct_payload,
                timeout=timeout,
                httpx_mod=httpx,
                post_fn=post_fn,
                transport=transport,
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code='timeout', stage='provider', retryable=True,
            )
            raise ModelCallError(
                f'模型请求超时，请稍后重试（ref={cid}）',
                retryable=True, code='timeout', stage='provider', correlation_id=cid,
            ) from exc
        except httpx.TransportError as exc:
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code='network_error', stage='provider', retryable=True,
            )
            raise ModelCallError(
                f'模型请求失败：网络错误，请检查网络与模型配置（ref={cid}）',
                retryable=True, code='network_error', stage='provider', correlation_id=cid,
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            retryable = status in _RETRYABLE_STATUS
            code = f'http_{status}'
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code=code, stage='provider', retryable=retryable, http_status=status,
            )
            raise ModelCallError(
                f'模型请求失败：HTTP {status}（ref={cid}）',
                retryable=retryable, code=code, stage='provider', correlation_id=cid,
            ) from exc
        except httpx.HTTPError as exc:
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code='http_error', stage='provider', retryable=True,
            )
            raise ModelCallError(
                f'模型请求失败：{type(exc).__name__}（ref={cid}）',
                retryable=True, code='http_error', stage='provider', correlation_id=cid,
            ) from exc
        try:
            parsed = response.json()
        except (TypeError, ValueError) as exc:
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code='invalid_json', stage='parse', retryable=False,
            )
            raise ModelCallError(
                f'模型返回了非 JSON 输出（ref={cid}）',
                retryable=False, code='invalid_json', stage='parse', correlation_id=cid,
            ) from exc
        if not isinstance(parsed, dict):
            _log_model_call_failure(
                correlation_id=cid, runtime='direct', kind=kind,
                code='invalid_json', stage='parse', retryable=False,
            )
            raise ModelCallError(
                f'模型返回的 JSON 不是对象（ref={cid}）',
                retryable=False, code='invalid_json', stage='parse', correlation_id=cid,
            )
        choices = parsed.get('choices')
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            if choices[0].get('finish_reason') == 'length':
                _log_model_call_failure(
                    correlation_id=cid, runtime='direct', kind=kind,
                    code='output_truncated', stage='provider', retryable=False,
                )
                raise ModelCallError(
                    f'模型输出被长度截断，请缩短输入或重试（ref={cid}）',
                    retryable=False, code='output_truncated', stage='provider', correlation_id=cid,
                )
        return parsed
    if runtime != 'pi':
        raise ValueError('PENSIEVE_AGENT_RUNTIME 只能为 pi 或 direct')
    node_bin = resolve_node_bin()
    raw_path = os.environ.get('PATH', '')
    if os.path.sep in node_bin:
        node_dir = str(Path(node_bin).parent)
        path_parts = [p for p in raw_path.split(os.pathsep) if p]
        if node_dir not in path_parts:
            raw_path = os.pathsep.join([node_dir, *path_parts]) if path_parts else node_dir
    env = {'PATH': raw_path, 'PENSIEVE_LLM_BASE_URL': base_url, 'PENSIEVE_LLM_API_KEY': api_key}
    # Node 依赖 HOME 查配置/缓存，Windows 还必需 SystemRoot/TEMP 才能起进程；
    # 缺了它们子进程直接失败，调用方只能看到通用报错，根因无从排查。
    for name in ('HOME', 'SystemRoot', 'TEMP', 'TMP', 'ELECTRON_RUN_AS_NODE', 'PENSIEVE_OFFLINE'):
        value = os.environ.get(name)
        if value:
            env[name] = value
    runtime_dir = Path(os.environ.get('PENSIEVE_AGENT_RUNTIME_DIR') or ROOT / 'agent-runtime')
    pi_input = {**payload, 'kind': kind, 'timeout_ms': max(1000, int(float(timeout) * 1000))}
    cid = f'mc-{uuid.uuid4().hex[:8]}'
    try:
        result = subprocess.run([node_bin, str(runtime_dir / 'runtime.mjs')],
            input=json.dumps(pi_input, ensure_ascii=False), text=True, encoding='utf-8', capture_output=True,
            timeout=timeout + 5, env=env, cwd=runtime_dir)
    except subprocess.TimeoutExpired as exc:
        _log_model_call_failure(
            correlation_id=cid, runtime='pi', kind=kind,
            code='timeout', stage='provider', retryable=True,
        )
        raise ModelCallError(
            f'模型整理超时，请重试（ref={cid}）',
            retryable=True, code='timeout', stage='provider', correlation_id=cid,
        ) from exc
    except FileNotFoundError as exc:
        _log_model_call_failure(
            correlation_id=cid, runtime='pi', kind=kind,
            code='node_not_found', stage='runtime', retryable=False,
        )
        raise ModelCallError(
            f'Pi 运行环境未安装，请检查 Node 和 agent-runtime 依赖（ref={cid}）',
            retryable=False, code='node_not_found', stage='runtime', correlation_id=cid,
        ) from exc
    if result.returncode:
        code, stage, retryable, http_status = _parse_pi_stderr(result.stderr or '')
        _log_model_call_failure(
            correlation_id=cid, runtime='pi', kind=kind,
            code=code, stage=stage, retryable=retryable,
            http_status=http_status, returncode=result.returncode,
        )
        if http_status is not None:
            msg = f'模型请求失败：HTTP {http_status}（ref={cid}）'
        elif code in _PI_CODE_MESSAGES:
            msg = f'{_PI_CODE_MESSAGES[code]}（ref={cid}）'
        elif code in _POSIX_NODE_CODES:
            msg = f'Pi 调用失败（{code}，ref={cid}），请检查模型配置和 agent-runtime 依赖后重试'
        else:
            msg = f'Pi 调用失败（{code}，ref={cid}），请检查模型配置和 agent-runtime 依赖后重试'
        raise ModelCallError(
            msg,
            retryable=retryable,
            code=code,
            stage=stage,
            correlation_id=cid,
        )
    # 子进程可能以 0 退出但 stdout 为空或被污染（依赖往 stdout 写东西、部分写入）。
    try:
        parsed = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:  # ValueError 覆盖 JSONDecodeError
        _log_model_call_failure(
            correlation_id=cid, runtime='pi', kind=kind,
            code='invalid_json', stage='parse', retryable=False,
        )
        raise ModelCallError(
            f'Pi 运行时返回了非 JSON 输出，请检查 agent-runtime 依赖（ref={cid}）',
            retryable=False, code='invalid_json', stage='parse', correlation_id=cid,
        ) from exc
    if not isinstance(parsed, dict):
        _log_model_call_failure(
            correlation_id=cid, runtime='pi', kind=kind,
            code='invalid_json', stage='parse', retryable=False,
        )
        raise ModelCallError(
            f'Pi 运行时返回的 JSON 不是对象（ref={cid}）',
            retryable=False, code='invalid_json', stage='parse', correlation_id=cid,
        )
    return parsed
