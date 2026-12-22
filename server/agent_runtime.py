"""Pi execution boundary; direct HTTP is an explicit rollback switch."""
from __future__ import annotations
import ipaddress
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent

VALID_QWEN4_EFFORTS = frozenset({'off', 'low', 'high', 'xhigh'})

try:
    import httpx as _httpx_mod
    _ORIG_HTTPX_POST: Any = _httpx_mod.post
except Exception:  # pragma: no cover
    _ORIG_HTTPX_POST = None


def post_json_respecting_offline(
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any],
    timeout: float,
    httpx_mod: Any = None,
) -> Any:
    """发 JSON POST：生产态按内网/离线规则绕过代理，同时完整兼容单测对 httpx.post 的 monkeypatch。"""
    import httpx

    mod = httpx if httpx_mod is None else httpx_mod
    current_post = getattr(mod, 'post', None)
    if current_post is not None and _ORIG_HTTPX_POST is not None and current_post is not _ORIG_HTTPX_POST:
        return current_post(url, headers=headers, json=json_body, timeout=timeout)
    with mod.Client(timeout=timeout, trust_env=should_trust_env(url)) as client:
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

    可重试性用显式属性携带，不能只靠文案：原实现把 httpx 的网络/状态码异常
    一律压成 ValueError + 消息文本，上层 jobs._is_retryable 再去猜字符串，
    结果是"真·瞬时故障被判永久失败不重试"，而含 connection 字样的永久故障
    反而被反复重试。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# 值得重试的 HTTP 状态：限流、上游暂时不可用、网关/超时类。
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


def complete(payload: dict[str, Any], base_url: str, api_key: str, *, kind: str, timeout: float) -> dict[str, Any]:
    runtime = os.environ.get('PENSIEVE_AGENT_RUNTIME', 'pi')
    if runtime == 'direct':
        import httpx
        direct_payload = adapt_extract_payload(payload)
        # 与 Pi 路径对齐：归一化为 ValueError 并保留原因，不向调用方泄漏 httpx 异常
        try:
            response = post_json_respecting_offline(
                base_url.rstrip('/') + '/chat/completions',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json_body=direct_payload,
                timeout=timeout,
                httpx_mod=httpx,
            )
            response.raise_for_status()
        except httpx.TransportError as exc:
            # 连接失败/DNS/读超时都是瞬时故障，必须可重试
            raise ModelCallError('模型请求失败：网络错误，请检查网络与模型配置', retryable=True) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ModelCallError(f'模型请求失败：HTTP {status}',
                                 retryable=status in _RETRYABLE_STATUS) from exc
        except httpx.HTTPError as exc:
            raise ModelCallError(f'模型请求失败：{type(exc).__name__}', retryable=True) from exc
        return response.json()
    if runtime != 'pi':
        raise ValueError('PENSIEVE_AGENT_RUNTIME 只能为 pi 或 direct')
    env = {'PATH': os.environ.get('PATH', ''), 'PENSIEVE_LLM_BASE_URL': base_url, 'PENSIEVE_LLM_API_KEY': api_key}
    # Node 依赖 HOME 查配置/缓存，Windows 还必需 SystemRoot/TEMP 才能起进程；
    # 缺了它们子进程直接失败，调用方只能看到通用报错，根因无从排查。
    for name in ('HOME', 'SystemRoot', 'TEMP', 'TMP', 'ELECTRON_RUN_AS_NODE', 'PENSIEVE_OFFLINE'):
        value = os.environ.get(name)
        if value:
            env[name] = value
    runtime_dir = Path(os.environ.get('PENSIEVE_AGENT_RUNTIME_DIR') or ROOT / 'agent-runtime')
    pi_input = {**payload, 'kind': kind, 'timeout_ms': max(1000, int(float(timeout) * 1000))}
    try:
        result = subprocess.run([os.environ.get('PENSIEVE_NODE_BIN', 'node'), str(runtime_dir / 'runtime.mjs')],
            input=json.dumps(pi_input, ensure_ascii=False), text=True, encoding='utf-8', capture_output=True,
            timeout=timeout + 5, env=env, cwd=runtime_dir)
    except subprocess.TimeoutExpired as exc:
        raise ModelCallError('模型整理超时，请重试', retryable=True) from exc
    except FileNotFoundError as exc:
        raise ModelCallError('Pi 运行环境未安装，请检查 Node 和 agent-runtime 依赖') from exc
    if result.returncode:
        # runtime.mjs 会把真实原因写进 stderr（原实现的 catch 把错误吞了、只写
        # 一句固定文案），带上它调用方才有可诊断信息。
        detail = (result.stderr or '').strip()
        raise ModelCallError('Pi 调用失败，请检查模型配置和 agent-runtime 依赖后重试'
                             + (f'：{detail}' if detail else ''))
    # 子进程可能以 0 退出但 stdout 为空或被污染（依赖往 stdout 写东西、部分写入）。
    try:
        parsed = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:  # ValueError 覆盖 JSONDecodeError
        raise ValueError('Pi 运行时返回了非 JSON 输出，请检查 agent-runtime 依赖') from exc
    if not isinstance(parsed, dict):
        raise ValueError('Pi 运行时返回的 JSON 不是对象')
    return parsed
