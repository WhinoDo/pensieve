"""科目 1A：离线本地 Qwen 模型提取链路、JSON 容错与代理隔离回归测试。"""

from __future__ import annotations

import json

import pytest

from server.agent_runtime import adapt_extract_payload, is_local_or_private_url, should_trust_env
from server.db import Database
from server.extract_personal import resolve_extract_timeout
from server.jobs import JobWorker
from server.judgments.compiler import RECIPE
from server.judgments.processing import register_processing
from server.judgments.repository import JudgmentRepository
from server.questions import extract_json_array, extract_json_object, strip_thinking_tags
from server.schema import SchemaError
from server.thinking_graph import _should_trust_env as tg_should_trust_env, build_deep_stream_client


def test_adapt_extract_payload_handles_qwen3_qwen4_and_glm():
    q3 = adapt_extract_payload({"model": "Qwen/Qwen3-4B-FP8", "reasoning_effort": "low", "messages": []})
    assert q3["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in q3

    daisy = adapt_extract_payload({"model": "RadixArk/DaisyRose-27B", "reasoning_effort": "high", "messages": []})
    assert daisy["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in daisy

    q4 = adapt_extract_payload({"model": "Qwen4-35B-A3B", "reasoning_effort": "medium", "messages": []})
    assert q4["reasoning_effort"] == "low"
    assert "chat_template_kwargs" not in q4

    q4_xhigh = adapt_extract_payload({"model": "Qwen4-35B-A3B", "reasoning_effort": "xhigh", "messages": []})
    assert q4_xhigh["reasoning_effort"] == "xhigh"

    glm = adapt_extract_payload({"model": "glm-5.3-flash", "messages": []})
    assert glm["reasoning_effort"] == "low"


def test_should_trust_env_bypasses_proxy_for_local_tailscale_and_offline(monkeypatch):
    monkeypatch.delenv("PENSIEVE_OFFLINE", raising=False)
    assert should_trust_env("http://127.0.0.1:30000/v1") is False
    assert should_trust_env("http://localhost:30001") is False
    assert should_trust_env("http://100.64.10.20:30000/v1") is False
    assert should_trust_env("http://192.168.1.50:30000/v1") is False
    assert should_trust_env("https://api.example.com/v1") is True

    monkeypatch.setenv("PENSIEVE_OFFLINE", "1")
    assert should_trust_env("https://api.example.com/v1") is False


def test_offline_mode_disables_public_deep_stream_client(monkeypatch):
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_MODEL", "deep-model")
    monkeypatch.setenv("PENSIEVE_OFFLINE", "1")
    assert build_deep_stream_client() is None

    # 内网深推端点在离线模式下仍允许直连
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_BASE_URL", "http://127.0.0.1:30002/v1")
    client = build_deep_stream_client()
    assert client is not None and client.model == "deep-model"


def test_json_extractors_strip_think_blocks_and_fences():
    raw_obj = (
        "<think>先检查原文中[1]和{草稿}，再输出 JSON。</think>\n"
        "```json\n"
        '{"episodes":[{"quote":"A还是B","options":["A","B"],"observed":null,"observed_quote":null}]}\n'
        "```\n说明完毕。"
    )
    assert strip_thinking_tags(raw_obj).startswith("{")
    parsed = extract_json_object(raw_obj)
    assert parsed["episodes"][0]["quote"] == "A还是B"

    raw_arr = (
        "<think>草稿列表 [1, 2] 不算数</think>\n"
        "好的，结果如下：\n```json\n"
        '[{"kind":"fact","display_text":"喜欢安静"}]\n```\n'
    )
    arr = extract_json_array(raw_arr)
    assert len(arr) == 1 and arr[0]["kind"] == "fact"

    with pytest.raises(SchemaError):
        extract_json_object("<think>只有思考没有JSON</think>")
    with pytest.raises(SchemaError):
        extract_json_array("not valid json")


def test_judgment_processing_tolerates_fenced_and_think_wrapped_json(tmp_path, monkeypatch):
    db = Database(tmp_path / "proc-1a.db")
    try:
        raw = "改方案和散步之间，我选了散步。"
        diary = db.insert_diary("2026-12-16", raw)
        rev = db.create_revision(diary["id"], raw, template_version="test")
        repo = JudgmentRepository(db)
        run = repo.start_run(
            owner_id="pensieve",
            revision_id=rev["id"],
            capture_mode="freeform",
            recipe_version=RECIPE,
        )
        worker = JobWorker(db)
        register_processing(worker, db)
        monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "http://127.0.0.1:30000/v1")
        monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "EMPTY")
        monkeypatch.setenv("PENSIEVE_LLM_MODEL", "Qwen/Qwen3-4B-FP8")

        fenced = (
            "<think>先核对原文</think>\n```json\n"
            + json.dumps(
                {
                    "episodes": [
                        {
                            "quote": "改方案和散步之间",
                            "options": ["改方案", "散步"],
                            "observed": "散步",
                            "observed_quote": "我选了散步。",
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        monkeypatch.setattr(
            "server.judgments.processing.complete",
            lambda *a, **kw: {"choices": [{"message": {"content": fenced}}]},
        )
        assert worker.run_once()
        assert worker.run_once()
        assert repo.get_run(run["id"], owner_id="pensieve")["status"] == "preview_ready"
    finally:
        db.close()


def test_resolve_extract_timeout_clamps_bounds(monkeypatch):
    monkeypatch.delenv("PENSIEVE_EXTRACT_TIMEOUT", raising=False)
    monkeypatch.delenv("PENSIEVE_JOB_LEASE_TTL", raising=False)
    monkeypatch.delenv("PENSIEVE_LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert resolve_extract_timeout() == 120.0
    # 即使未显式设置 PENSIEVE_EXTRACT_TIMEOUT，短租约下默认超时也必须严格受 lease_ttl - 15s 夹紧
    monkeypatch.setenv("PENSIEVE_JOB_LEASE_TTL", "90")
    assert resolve_extract_timeout() == 75.0
    monkeypatch.delenv("PENSIEVE_JOB_LEASE_TTL", raising=False)

    # Qwen4 35B 主模型（离线提取强制 reasoning_effort=low，实测单篇耗时 ~96s）默认提升至 240s（仍严格 < 300s 租约 - 15s）
    monkeypatch.setenv("PENSIEVE_LLM_MODEL", "Qwen4-35B-A3B")
    assert resolve_extract_timeout() == 240.0
    monkeypatch.setenv("PENSIEVE_JOB_LEASE_TTL", "180")
    assert resolve_extract_timeout() == 165.0
    monkeypatch.delenv("PENSIEVE_JOB_LEASE_TTL", raising=False)
    monkeypatch.delenv("PENSIEVE_LLM_MODEL", raising=False)

    monkeypatch.setenv("PENSIEVE_EXTRACT_TIMEOUT", "45")
    assert resolve_extract_timeout() == 45.0
    monkeypatch.setenv("PENSIEVE_EXTRACT_TIMEOUT", "1")
    assert resolve_extract_timeout() == 5.0
    # L1 回归：默认 300s 租约下上限被夹紧至 <= 285s，不越界超租约
    monkeypatch.setenv("PENSIEVE_EXTRACT_TIMEOUT", "9999")
    assert resolve_extract_timeout() == 285.0
    monkeypatch.setenv("PENSIEVE_JOB_LEASE_TTL", "120")
    assert resolve_extract_timeout() == 105.0
    for bad in ("invalid", "nan", "inf", "-inf"):
        monkeypatch.setenv("PENSIEVE_EXTRACT_TIMEOUT", bad)
        monkeypatch.delenv("PENSIEVE_JOB_LEASE_TTL", raising=False)
        assert resolve_extract_timeout() == 120.0


def test_json_extractors_preserve_think_inside_valid_json_and_handle_orphan_closing_tag():
    """H5 回归：合法 JSON 内含字面 <think> 不被破坏，孤立 </think> 与前置 [1] 引用被正确处理。"""
    # 1) 合法 JSON 内含字面 <think> 标签：直接完整解析，不误删
    literal_obj = json.dumps({"quote": "今天研究了 <think> 标签和 <think>思考块</think> 的解析"}, ensure_ascii=False)
    parsed = extract_json_object(literal_obj)
    assert "<think>" in parsed["quote"]
    assert "<think>思考块</think>" in parsed["quote"]

    literal_arr = json.dumps([{"kind": "fact", "display_text": "记录了 <think> 用法"}], ensure_ascii=False)
    parsed_arr = extract_json_array(literal_arr)
    assert len(parsed_arr) == 1 and "<think>" in parsed_arr[0]["display_text"]

    # 2) Qwen3 模板预填开标签时只输出孤立 </think>
    orphan = '先分析一遍\n</think>\n{"ok": true, "items": [1, 2]}'
    assert extract_json_object(orphan) == {"ok": True, "items": [1, 2]}

    # 3) 前置解释包含引用 [1]，后续才是真实对象数组
    stray_ref = '依据引用 [1] 提取如下结果：[{"kind": "fact", "display_text": "偏好简洁"}]'
    extracted = extract_json_array(stray_ref)
    assert len(extracted) == 1 and extracted[0]["kind"] == "fact"


def test_thinking_graph_proxy_and_offline_deep_client_alignment(monkeypatch):
    """M6 回归：thinking_graph 代理判断复用 agent_runtime；离线态屏蔽公网深推但允许私有内网地址。"""
    monkeypatch.setenv("PENSIEVE_OFFLINE", "1")
    assert is_local_or_private_url("http://127.0.0.1:30000/v1") is True
    assert is_local_or_private_url("http://100.64.10.20:30000/v1") is True
    assert is_local_or_private_url("https://api.example.com/v1") is False

    # 离线模式下无后缀局域网主机名同样绕过代理，不因缺少 .local 而误走 SOCKS
    assert tg_should_trust_env("http://gpu-box:30000/v1") is False
    # 但公网深推仍会被 build_deep_stream_client 阻断
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_MODEL", "deep-model")
    assert build_deep_stream_client() is None
    # Tailscale 私有内网深推允许直连
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_BASE_URL", "http://100.64.10.20:30002/v1")
    deep_client = build_deep_stream_client()
    assert deep_client is not None and deep_client.model == "deep-model"


def test_agent_service_extract_json_object_strips_think_braces_and_orphan_close_tag():
    """回归验证（35B 推理模型 <think> 内含花括号导致总结 JSON 提取失败与标签泄漏修复）：
    当 <think> 或预置孤立 </think> 前的推理草稿包含 {"draft": ...} 花括号时，
    _extract_json_object 必须先剥离思考块再提取真实 JSON，且不得破坏原本合法的含 <think> 引文 JSON。
    """
    from server.agent_service import _extract_json_object

    with_think_braces = (
        '<think>先草拟字段结构 {"title": "草稿", "bad": true} 再正式输出</think>\n'
        '{"title": "正式总结", "executive_summary": "核心结论", "key_points": ["要点1"], "action_items": []}'
    )
    parsed1 = _extract_json_object(with_think_braces)
    assert parsed1 is not None
    assert parsed1["title"] == "正式总结"

    orphan_close_braces = (
        '推演 schema {"tmp": 1} 完毕</think>\n'
        '```json\n{"title": "孤立闭标签总结", "executive_summary": "正常", "key_points": [], "action_items": []}\n```'
    )
    parsed2 = _extract_json_object(orphan_close_braces)
    assert parsed2 is not None
    assert parsed2["title"] == "孤立闭标签总结"

    # 原文已是合法 JSON 且字符串内引用了 <think> 字样时，必须原样保留不误删
    literal_json = '{"title": "剥离 <think> 标签实验", "executive_summary": "保留 </think> 字面量", "key_points": [], "action_items": []}'
    parsed3 = _extract_json_object(literal_json)
    assert parsed3 is not None
    assert "<think>" in parsed3["title"]
    assert "</think>" in parsed3["executive_summary"]

