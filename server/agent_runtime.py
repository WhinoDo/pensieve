"""Pi execution boundary; direct HTTP is an explicit rollback switch."""
from __future__ import annotations
import json
import os
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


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
        if str(payload.get('model', '')).startswith('glm-5.3'):
            payload = {**payload, 'reasoning_effort': 'low'}
        # 与 Pi 路径对齐：归一化为 ValueError 并保留原因，不向调用方泄漏 httpx 异常
        try:
            response = httpx.post(base_url.rstrip('/') + '/chat/completions',
                                  headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                                  json=payload, timeout=timeout)
            response.raise_for_status()
        except httpx.TransportError as exc:
            # 连接失败/DNS/读超时都是瞬时故障，必须可重试
            raise ModelCallError('模型请求失败：网络错误，请检查网络与模型配置', retryable=True) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ModelCallError(f'模型请求失败：HTTP {status}',
                                 retryable=status in _RETRYABLE_STATUS) from exc
        return response.json()
    if runtime != 'pi':
        raise ValueError('PENSIEVE_AGENT_RUNTIME 只能为 pi 或 direct')
    env = {'PATH': os.environ.get('PATH', ''), 'PENSIEVE_LLM_BASE_URL': base_url, 'PENSIEVE_LLM_API_KEY': api_key}
    # Node 依赖 HOME 查配置/缓存，Windows 还必需 SystemRoot/TEMP 才能起进程；
    # 缺了它们子进程直接失败，调用方只能看到通用报错，根因无从排查。
    for name in ('HOME', 'SystemRoot', 'TEMP', 'TMP', 'ELECTRON_RUN_AS_NODE'):
        value = os.environ.get(name)
        if value:
            env[name] = value
    runtime_dir = Path(os.environ.get('PENSIEVE_AGENT_RUNTIME_DIR') or ROOT / 'agent-runtime')
    try:
        result = subprocess.run([os.environ.get('PENSIEVE_NODE_BIN', 'node'), str(runtime_dir / 'runtime.mjs')],
            input=json.dumps({**payload, 'kind': kind}, ensure_ascii=False), text=True, encoding='utf-8', capture_output=True,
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
