"""API and schema tests for the sustainable labeler."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app
from server.questions import coverage_report, generate_template_cases, describe_row
from server.schema import SchemaError, gold_for, parse_import, validate_row

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "seed"


@pytest.fixture()
def client(tmp_path: Path):
    frontend_dist = tmp_path / "dist"
    (frontend_dist / "assets").mkdir(parents=True)
    (frontend_dist / "index.html").write_text(
        "<!doctype html><html><body>spa-shell"
        '<script type="module" src="./assets/app.js"></script></body></html>',
        encoding="utf-8",
    )
    (frontend_dist / "assets" / "app.js").write_text("console.log('spa');", encoding="utf-8")
    (frontend_dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    app = create_app(
        db_path=tmp_path / "pensieve.db",
        auth_password="test-password",
        frontend_dist=frontend_dist,
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def auth_client(client: TestClient):
    response = client.post("/api/login", json={"password": "test-password"})
    assert response.status_code == 200
    return client


def make_row(**overrides):
    row = {
        "schema_version": 2,
        "id": "t-001",
        "group_id": "g-001",
        "observed_at": "2026-09-25T10:00:00+08:00",
        "source": "real",
        "reviewed": False,
        "label_version": "v1",
        "workflow": "morning_plan",
        "state": {
            "datetime": "2026-09-25T10:00:00+08:00",
            "available_minutes": 40,
            "energy": "正常",
            "current_goal": "按时提交测试报告",
            "constraints": ["10:00 开会"],
            "tasks": [
                {
                    "id": "A",
                    "action": "写摘要",
                    "duration_minutes": 20,
                    "deadline": "今天",
                    "delay_cost": "影响提交",
                },
                {
                    "id": "B",
                    "action": "休息",
                    "duration_minutes": None,
                    "deadline": None,
                    "delay_cost": "未知",
                },
            ],
        },
        "questions": {
            "next_action": {
                "type": "choice",
                "instructions": "结合当前目标和约束，选择我认可的下一步行动。",
                "criteria": {"A": "写摘要", "B": "休息"},
            }
        },
        "gold": {},
    }
    row.update(overrides)
    return row


def test_validate_requires_answer_for_reviewed():
    row = make_row()
    validate_row(row, allow_unanswered=True)
    with pytest.raises(SchemaError):
        validate_row(row)
    row["gold"]["next_action"] = gold_for(row["questions"]["next_action"], "A")
    row["reviewed"] = True
    validate_row(row)


def test_gold_probabilities_must_sum_to_one():
    row = make_row()
    row["gold"]["next_action"] = {
        "answer": "A",
        "probabilities": {"A": 0.2, "B": 0.2},
    }
    with pytest.raises(SchemaError):
        validate_row(row, allow_unanswered=False)


def test_parse_import_jsonl_and_backup():
    row = make_row()
    row["gold"]["next_action"] = gold_for(row["questions"]["next_action"], "A")
    line = json.dumps(row, ensure_ascii=False)
    parsed = parse_import(line + "\n")
    assert len(parsed["records"]) == 1
    backup = json.dumps(
        {
            "format": "pensieve-backup",
            "version": 1,
            "records": [{"row": make_row(), "skipped": True}],
            "editorDraft": None,
        },
        ensure_ascii=False,
    )
    restored = parse_import(backup)
    assert restored["records"][0]["skipped"] is True


def test_login_required(client: TestClient):
    assert client.get("/api/records").status_code == 401
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
    response = client.post("/api/login", json={"password": "test-password"})
    assert response.status_code == 200
    assert client.get("/api/me").status_code == 200


def test_login_rate_limit(client: TestClient):
    for _ in range(10):
        client.post("/api/login", json={"password": "wrong"})
    response = client.post("/api/login", json={"password": "wrong"})
    assert response.status_code == 429


def test_record_lifecycle_and_export(auth_client: TestClient):
    row = make_row()
    created = auth_client.post("/api/records", json={"row": row})
    assert created.status_code == 200

    version = auth_client.get(f"/api/records/{row['id']}").json()["version"]
    skipped = auth_client.post(
        f"/api/records/{row['id']}/skip",
        json={"skipped": True, "expected_version": version},
    )
    assert skipped.status_code == 200
    assert skipped.json()["skipped"] is True
    version = auth_client.get(f"/api/records/{row['id']}").json()["version"]
    assert auth_client.post(
        f"/api/records/{row['id']}/unskip", params={"expected_version": version}
    ).status_code == 200

    answered = make_row()
    answered["gold"]["next_action"] = gold_for(row["questions"]["next_action"], "A")
    answered["reviewed"] = True
    version = auth_client.get(f"/api/records/{row['id']}").json()["version"]
    updated = auth_client.put(
        f"/api/records/{row['id']}",
        json={"row": answered, "expected_version": version},
    )
    assert updated.status_code == 200

    export = auth_client.get("/api/export?label_version=v1")
    assert export.status_code == 200
    lines = [line for line in export.text.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["source"] == "real"
    assert payload["gold"]["next_action"]["probabilities"]["A"] == 1

    # reviewed rows cannot be deleted
    assert auth_client.delete(f"/api/records/{row['id']}").status_code == 400


def test_import_conflict_rejected(auth_client: TestClient):
    row = make_row()
    auth_client.post("/api/records", json={"row": row})
    conflict = make_row()
    conflict["label_version"] = "v2"
    response = auth_client.post(
        "/api/import", json={"content": json.dumps(conflict, ensure_ascii=False)}
    )
    assert response.status_code == 400


def test_import_accepts_new_row(auth_client: TestClient):
    """旧 /api/import 的成功路径：真实 HTTP 落库，不只是冲突负控。"""
    row = make_row()
    row["id"] = "import-ok-1"
    content = json.dumps(row, ensure_ascii=False)
    response = auth_client.post("/api/import", json={"content": content})
    assert response.status_code == 200, response.text
    assert response.json()["added"] == 1
    stored = auth_client.get("/api/records/import-ok-1")
    assert stored.status_code == 200
    assert stored.json()["row"]["label_version"] == row["label_version"]
    # 再次导入相同行是幂等的 skip，不重复落库。
    again = auth_client.post("/api/import", json={"content": content})
    assert again.status_code == 200, again.text
    assert again.json() == {"added": 0, "skipped": 1}


def test_template_generation_and_coverage(auth_client: TestClient):
    result = auth_client.post(
        "/api/generate",
        json={"count": 6, "method": "template", "workflows": ["morning_plan", "conflict"]},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["method"] == "template"
    assert body["accepted"] == 6
    coverage = auth_client.get("/api/coverage").json()
    assert "dimensions" in coverage
    assert coverage["dimensions"]["workflow"]["morning_plan"] >= 1


def test_seed_life_and_demo(auth_client: TestClient):
    life = auth_client.post("/api/seed/life")
    assert life.status_code == 200
    assert life.json()["added"] == 30
    again = auth_client.post("/api/seed/life")
    assert again.json()["added"] == 0
    demo = auth_client.post("/api/seed/demo")
    assert demo.json()["added"] == 6
    stats = auth_client.get("/api/stats").json()
    assert stats["total"] == 36


def test_generate_accepts_scene_prompt(auth_client: TestClient):
    result = auth_client.post(
        "/api/generate",
        json={
            "count": 2,
            "method": "template",
            "prompt": "周末在家收拾厨房，但朋友约下午看电影",
            "workflows": ["conflict"],
        },
    )
    assert result.status_code == 200
    body = result.json()
    assert body["prompt_used"] is True
    assert body["accepted"] == 2
    goals = [row["state"]["current_goal"] for row in body["rows"]]
    assert any("收拾厨房" in g or "场景提示" in g for g in goals)


def test_template_rows_are_valid():
    rows = generate_template_cases(count=5, seed=7)
    assert len(rows) == 5
    for row in rows:
        validate_row(row, allow_unanswered=True)
        assert row["source"] == "synthetic"
        tags = describe_row(row)
        assert tags["workflow"] in {"morning_plan", "conflict", "rest_vs_work"}
    report = coverage_report([row for row in rows])
    assert report["dimensions"]["workflow"]


def test_demo_seed_excluded_from_export(auth_client: TestClient):
    auth_client.post("/api/seed/demo")
    export = auth_client.get("/api/export?label_version=demo-v1")
    assert export.text.strip() == ""


def test_create_does_not_overwrite_existing(auth_client: TestClient):
    row = make_row()
    row["gold"]["next_action"] = gold_for(row["questions"]["next_action"], "A")
    row["reviewed"] = True
    assert auth_client.post("/api/records", json={"row": row}).status_code == 200
    shadow = make_row()
    shadow["reviewed"] = False
    response = auth_client.post("/api/records", json={"row": shadow})
    assert response.status_code == 400
    kept = auth_client.get(f"/api/records/{row['id']}").json()
    assert kept["row"]["reviewed"] is True


def test_import_conflict_is_atomic(auth_client: TestClient):
    ok = make_row()
    ok["id"] = "atomic-ok"
    conflict = make_row()
    conflict["id"] = "atomic-conflict"
    conflict["label_version"] = "v2"
    auth_client.post("/api/records", json={"row": conflict})
    incoming = {
        "content": json.dumps(
            [
                {
                    **ok,
                    "id": "atomic-new",
                    "group_id": "g-new",
                    "observed_at": "2026-09-25T11:00:00+08:00",
                    "state": {
                        **ok["state"],
                        "datetime": "2026-09-25T11:00:00+08:00",
                    },
                },
                {**conflict, "label_version": "v3"},
            ],
            ensure_ascii=False,
        )
    }
    response = auth_client.post("/api/import", json=incoming)
    assert response.status_code == 400
    assert auth_client.get("/api/records/atomic-new").status_code == 404


def test_login_rate_limit_ignores_spoofed_headers_without_trusted_proxy(
    client: TestClient, monkeypatch
):
    """未配置可信代理时，X-Real-IP 完全不可信——轮换它不能绕过限流。

    TestClient 的直连 peer 是 "testclient"；这里显式把它加进白名单后再验证
    采信行为，回归测试则确认默认（空白名单）下伪造头无效。
    """
    monkeypatch.delenv("PENSIEVE_TRUSTED_PROXIES", raising=False)
    for i in range(10):
        client.post(
            "/api/login",
            json={"password": "wrong"},
            headers={"X-Real-IP": f"203.0.113.{i}"},  # 每次都换桶
        )
    blocked = client.post(
        "/api/login",
        json={"password": "wrong"},
        headers={"X-Real-IP": "198.51.100.7"},  # 又换了一个，仍应被限流
    )
    assert blocked.status_code == 429


def test_login_rate_limit_uses_real_ip_from_trusted_proxy(
    client: TestClient, monkeypatch
):
    """白名单内的直连 peer 提供的 X-Real-IP 才是真实客户端标识。"""
    monkeypatch.setenv("PENSIEVE_TRUSTED_PROXIES", "testclient")
    for _ in range(10):
        client.post(
            "/api/login",
            json={"password": "wrong"},
            headers={"X-Real-IP": "203.0.113.9", "X-Forwarded-For": "1.2.3.4"},
        )
    blocked = client.post(
        "/api/login",
        json={"password": "wrong"},
        headers={"X-Real-IP": "203.0.113.9", "X-Forwarded-For": "9.9.9.9"},
    )
    assert blocked.status_code == 429
    other = client.post(
        "/api/login",
        json={"password": "wrong"},
        headers={"X-Real-IP": "203.0.113.10", "X-Forwarded-For": "1.2.3.4"},
    )
    assert other.status_code == 401


def test_forwarded_proto_cannot_downgrade_secure_cookie(client: TestClient, monkeypatch):
    """伪造 X-Forwarded-Proto 不能影响 Secure 判定（只能被可信代理决定）。"""
    monkeypatch.setenv("PENSIEVE_COOKIE_SECURE", "1")
    untrusted = client.post(
        "/api/login",
        json={"password": "test-password"},
        headers={"X-Forwarded-Proto": "http"},
    )
    assert untrusted.status_code == 200
    # 显式 PENSIEVE_COOKIE_SECURE=1 时，即使请求头声称 http 也不能被降级
    assert "Secure" in untrusted.headers.get("set-cookie", "")

    monkeypatch.delenv("PENSIEVE_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("PENSIEVE_COOKIE_SECURE", raising=False)
    default = client.post(
        "/api/login",
        json={"password": "test-password"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert default.status_code == 200
    # 未经信任的对端声称 https 也不能凭空把 cookie 升为 Secure
    assert "Secure" not in default.headers.get("set-cookie", "")


def test_trusted_proxy_sets_secure_cookie_via_forwarded_proto(
    client: TestClient, monkeypatch
):
    """白名单内的代理确实传 https 时，cookie 应当带 Secure。"""
    monkeypatch.setenv("PENSIEVE_TRUSTED_PROXIES", "testclient")
    monkeypatch.delenv("PENSIEVE_COOKIE_SECURE", raising=False)
    response = client.post(
        "/api/login",
        json={"password": "test-password"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 200
    assert "Secure" in response.headers.get("set-cookie", "")


def test_spa_shell_served(client: TestClient):
    # 根路径与 SPA 深链都回退到构建产物 index.html
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "spa-shell" in page.text

    deep = client.get("/label")
    assert deep.status_code == 200
    assert deep.headers["content-type"].startswith("text/html")
    assert "spa-shell" in deep.text

    # 产物文件按相对路径直出，assets 长缓存
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert asset.headers["content-type"].startswith("text/javascript")
    assert asset.headers["cache-control"] == "max-age=31536000, immutable"

    icon = client.get("/favicon.svg")
    assert icon.status_code == 200
    assert icon.headers["cache-control"] == "max-age=3600"


def test_spa_fallback_never_shadows_api(client: TestClient):
    unknown_api = client.get("/api/unknown")
    assert unknown_api.status_code == 404
    assert unknown_api.json()["detail"] == "接口不存在"

    known_api = client.get("/api/health")
    assert known_api.status_code == 200
    assert known_api.json()["ok"] is True

    missing_dist = client.request("GET", "/assets/nope.js")
    assert missing_dist.status_code == 200  # 回退到 SPA 外壳
    assert "spa-shell" in missing_dist.text


def test_frontend_missing_reports_build_hint(tmp_path: Path):
    app = create_app(
        db_path=tmp_path / "pensieve.db",
        auth_password="test-password",
        frontend_dist=tmp_path / "nope-dist",
    )
    with TestClient(app) as test_client:
        response = test_client.get("/")
        assert response.status_code == 503
        assert "npm run build" in response.text


def test_health_allows_cross_origin_probe(client: TestClient):
    response = client.get("/api/health", headers={"Origin": "capacitor://localhost"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
