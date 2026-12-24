"""p1-server-core-a 分区修复的回归测试。

覆盖：auth 限流与 cookie 生命周期、agent_runtime 环境与错误归一、
backup 补表校验、capture 来源保留、events 历史回发、evidence span 对齐、
paths 环境变量解析。
"""
from __future__ import annotations

import importlib
import os
import subprocess

import pytest


# —— auth.py ————————————————————————————————————————————————


def test_login_rate_limit_success_clears_bucket():
    """成功登录清空尝试桶：合法用户连续登录不应被 429 锁死。"""
    from fastapi import HTTPException
    from server.auth import LoginRateLimit

    limiter = LoginRateLimit(max_attempts=3, window_seconds=60)
    for _ in range(3):
        limiter.check("k")
    with pytest.raises(HTTPException) as excinfo:
        limiter.check("k")
    assert excinfo.value.status_code == 429
    limiter.success("k")
    limiter.check("k")  # 清空后应放行


def _cookie_max_age(expires_at: str) -> int:
    from http.cookies import SimpleCookie

    from fastapi import Response
    from server.auth import set_session_cookie

    response = Response()
    set_session_cookie(response, "tok", expires_at)
    cookie = SimpleCookie(response.headers["set-cookie"])["pensieve_session"]
    return int(cookie["max-age"])


def test_session_cookie_max_age_follows_expires_at():
    from datetime import datetime, timedelta, timezone

    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    max_age = _cookie_max_age(expires.isoformat())
    assert 3500 <= max_age <= 3600


def test_session_cookie_invalid_expires_falls_back_to_30d():
    assert _cookie_max_age("not-a-date") == 30 * 24 * 3600


def test_successful_logins_do_not_hit_rate_limit(tmp_path):
    """连续成功登录超过默认 10 次上限仍应全部放行。"""
    from fastapi.testclient import TestClient
    from server.main import create_app

    app = create_app(db_path=tmp_path / "login-flood.db", auth_password="pw")
    with TestClient(app) as client:
        for _ in range(15):
            response = client.post("/api/login", json={"password": "pw"})
            assert response.status_code == 200, response.status_code


# —— main.py ————————————————————————————————————————————————


def test_update_missing_record_returns_404(tmp_path):
    """与其他记录接口一致：不存在的 id 返回 404 而不是 400。"""
    from fastapi.testclient import TestClient
    from server.main import create_app

    app = create_app(db_path=tmp_path / "update-404.db", auth_password="pw")
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        response = client.put("/api/records/no-such-id", json={"row": {}})
        assert response.status_code == 404


# —— agent_runtime.py ———————————————————————————————————————


def test_direct_mode_wraps_transport_error(monkeypatch):
    import httpx
    from server.agent_runtime import complete

    def boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "direct")
    with pytest.raises(ValueError) as excinfo:
        complete(
            {"model": "test-model"},
            "https://example.invalid",
            "k",
            kind="extract",
            timeout=1,
            transport=httpx.MockTransport(boom),
        )
    assert excinfo.value.__cause__ is not None


def test_direct_mode_wraps_http_status_error(monkeypatch):
    import httpx
    from server.agent_runtime import complete

    def fake_post(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request)

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "direct")
    with pytest.raises(ValueError) as excinfo:
        complete(
            {"model": "test-model"},
            "https://example.invalid",
            "k",
            kind="extract",
            timeout=1,
            transport=httpx.MockTransport(fake_post),
        )
    assert "500" in str(excinfo.value)


def test_pi_runtime_passes_required_env(monkeypatch):
    """子进程环境需带 HOME 等运行必需变量，不能只剩 PATH 与 PENSIEVE_LLM_*。"""
    import server.agent_runtime as agent_runtime

    captured = {}

    def fake_run(cmd, **kw):
        captured["env"] = kw["env"]
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="nope")

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setattr(agent_runtime.subprocess, "run", fake_run)
    with pytest.raises(ValueError):
        agent_runtime.complete({}, "https://u.example", "k", kind="extract", timeout=1)
    env = captured["env"]
    assert env["HOME"] == "/home/tester"
    assert env["PENSIEVE_LLM_BASE_URL"] == "https://u.example"
    assert env["PENSIEVE_LLM_API_KEY"] == "k"
    assert env["PATH"]


# —— events.py ———————————————————————————————————————————————


def test_history_since_unknown_id_returns_empty():
    """Last-Event-ID 已被淘汰时不得把整段旧历史当增量重放。"""
    from server.events import EventBus

    bus = EventBus()
    bus.publish(job_id="j1", kind="extract", status="queued")
    assert bus.history_since(None)
    assert bus.history_since("evt-9999") == []
    event = bus.publish(job_id="j1", kind="extract", status="running")
    assert bus.history_since(event.event_id) == []


def test_subscribe_ids_use_full_uuid():
    from server.events import EventBus

    bus = EventBus()
    sub_a, _ = bus.subscribe()
    sub_b, _ = bus.subscribe()
    try:
        assert sub_a != sub_b
        assert len(sub_a) == 32  # 全长 uuid4().hex，避免 8 位截断碰撞
    finally:
        bus.unsubscribe(sub_a)
        bus.unsubscribe(sub_b)


# —— evidence.py —————————————————————————————————————————————


def test_annotate_candidates_span_alignment():
    """前面证据定位失败时，成功项的 span 不得错位回填到失败项上。"""
    from server.evidence import annotate_candidates

    text = "第一段落。\n第二段落内容。"
    cands = [
        {
            "id": "c1",
            "evidence": [
                {"quote": "这句不存在"},
                {"quote": "第二段落内容"},
            ],
        }
    ]
    result = annotate_candidates(text, cands)
    ev_failed, ev_ok = result[0]["evidence"]
    assert "span" not in ev_failed
    assert ev_ok.get("span")
    start, end = ev_ok["span"]
    assert text[start:end] == "第二段落内容"


def test_locate_quote_block_text_not_in_revision_falls_back():
    """block_text 在原文中找不到时必须回退全文搜索，不能拼出伪 span。"""
    from server.evidence import locate_quote

    text = "完全无关的开头。真正的目标句子在这里。"
    span = locate_quote(text, "真正的目标句子", block="b", block_text="这段块文本不在原文里")
    assert span is not None
    assert text[span.start : span.end] == "真正的目标句子"


def test_validate_evidence_list_catches_locate_errors(monkeypatch):
    """定位抛 ValueError 时按单项证据问题上报，不中断整批校验。"""
    from server import evidence as evidence_module

    def boom(*a, **kw):
        raise ValueError("位置越界：99 / 5")

    monkeypatch.setattr(evidence_module, "locate_quote", boom)
    check = evidence_module.validate_evidence_list("短文本", [{"quote": "任意"}])
    assert not check.ok
    assert check.problems
    assert check.spans_by_index == [None]


def test_support_check_uses_display_text():
    """display_text 按文档约定参与 2-gram 重叠计算。"""
    from server.evidence import check_quote_supports_conclusion

    ok, problems = check_quote_supports_conclusion(
        "我平时也更喜欢安静的工作环境。", "安静的环境更好", {}
    )
    assert ok, problems
    ok, problems = check_quote_supports_conclusion("今天天气很好。", "安静的环境更好", {})
    assert not ok


# —— backup.py ———————————————————————————————————————————————


def test_full_backup_rejects_missing_table(tmp_path):
    """缺表应显式报 SchemaError，而不是抛裸 sqlite3.OperationalError。"""
    from server.backup import full_backup
    from server.db import Database
    from server.schema import SchemaError

    db = Database(tmp_path / "missing-table.db")
    try:
        with db.transaction():
            db._conn.execute("DROP TABLE judgment_answers")
        with pytest.raises(SchemaError, match="缺少备份所需的表"):
            full_backup(db)
    finally:
        db.close()


# —— capture.py ———————————————————————————————————————————————


def test_reconcile_fails_closed_on_missing_revision(tmp_path):
    from server import capture
    from server.db import Database

    db = Database(tmp_path / "reconcile-missing.db")
    try:
        assert capture.reconcile(db, "rev-missing") is None
    finally:
        db.close()


def test_evidence_identity_fails_closed_on_non_dict_entry(tmp_path):
    from server import capture
    from server.db import Database

    db = Database(tmp_path / "evidence-bad-entry.db")
    try:
        diary = db.insert_diary("2026-09-28", "正文内容")
        revision = db.create_revision(diary["id"], "正文内容", template_version="test")
        assert capture.evidence_identity(db, revision["id"], ["不是字典"]) is None
        assert capture.evidence_identity(db, revision["id"], [None]) is None
    finally:
        db.close()


def test_reconcile_preserves_user_origin(tmp_path):
    """覆盖用户原文的段落应保留 user 来源，不得改标为 ai_assisted。"""
    from server.db import Database

    db = Database(tmp_path / "user-origin.db")
    try:
        raw = "甲乙丙丁"
        diary = db.insert_diary("2026-09-28", raw)
        first = db.create_revision(diary["id"], raw, template_version="test")
        # 手工补一条 user 来源的 span，模拟 add_revision_span 的默认值
        db.add_revision_span(first["id"], 0, 2, "甲乙")
        second = db.create_revision(diary["id"], raw + "戊", template_version="test")
        rows = list(
            db._conn.execute(
                "SELECT m.range_start, m.range_end, s.origin FROM revision_segments m"
                " JOIN source_segments s ON s.id=m.segment_id WHERE m.revision_id=?",
                (second["id"],),
            )
        )
        covering = [r for r in rows if r["range_start"] <= 0 and r["range_end"] >= 2]
        assert covering
        assert all(r["origin"] == "user" for r in covering)
    finally:
        db.close()


# —— paths.py ————————————————————————————————————————————————


def test_paths_env_empty_and_relative(monkeypatch):
    """空串视为未设置；相对路径相对项目根解析，而不是随启动目录漂移。"""
    import server.paths as paths

    keys = ("PENSIEVE_DATA_DIR", "PENSIEVE_DB", "PENSIEVE_SEED_DIR")
    original = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["PENSIEVE_DATA_DIR"] = ""
        os.environ["PENSIEVE_DB"] = ""
        os.environ["PENSIEVE_SEED_DIR"] = "seed"
        mod = importlib.reload(paths)
        assert mod.DATA_DIR == mod.ROOT / "data"
        assert mod.DB_PATH == mod.ROOT / "data" / "pensieve.db"
        assert mod.SEED_DIR == mod.ROOT / "seed"
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(paths)
