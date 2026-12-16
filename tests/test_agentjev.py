"""AgentJev 导出转换测试。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.agentjev import to_agentjev_case
from server.schema import SchemaError, gold_for


@pytest.fixture()
def client(tmp_path):
    from server.main import create_app

    app = create_app(db_path=tmp_path / "pensieve.db", auth_password="test-password")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def auth_client(client: TestClient):
    response = client.post("/api/login", json={"password": "test-password"})
    assert response.status_code == 200
    return client


def make_multi_row(**overrides):
    """一条带 choice / score / noul 三种题型的完整标注行。"""
    row = {
        "schema_version": 2,
        "id": "t-agentjev-001",
        "group_id": "g-agentjev-001",
        "observed_at": "2026-09-25T10:00:00+08:00",
        "source": "real",
        "reviewed": True,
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
            },
            "quality": {
                "type": "score",
                "instructions": "给这个安排的合理程度打分。",
                "criteria": ["很差", "一般", "很好"],
            },
            "need_break": {
                "type": "noul",
                "instructions": "现在是否需要先休息？",
            },
        },
        "gold": {},
    }
    row.update(overrides)
    return row


def fill_gold(row):
    for qid, question in row["questions"].items():
        key = {"next_action": "A", "quality": "1", "need_break": "true"}[qid]
        row["gold"][qid] = gold_for(question, key)
    return row


def test_case_row_shape_matches_upstream_parquet_row():
    row = fill_gold(make_multi_row())
    case = to_agentjev_case(row)
    assert set(case) == {"id", "group_id", "workflow", "state", "questions", "gold"}
    assert case["id"] == "t-agentjev-001"
    assert case["workflow"] == "morning_plan"
    state = json.loads(case["state"])
    questions = json.loads(case["questions"])
    gold = json.loads(case["gold"])
    assert state["available_minutes"] == 40
    assert set(questions) == {"next_action", "quality", "need_break"}
    assert gold["next_action"]["probabilities"]["A"] == 1.0


def test_noul_criteria_is_dropped():
    row = fill_gold(make_multi_row())
    case = to_agentjev_case(row)
    questions = json.loads(case["questions"])
    assert "criteria" not in questions["need_break"]
    assert questions["next_action"]["criteria"] == {"A": "写摘要", "B": "休息"}


def test_score_level_limit():
    row = make_multi_row()
    row["questions"]["quality"]["criteria"] = [f"档位{index}" for index in range(11)]
    with pytest.raises(SchemaError, match="t-agentjev-001"):
        to_agentjev_case(row)


def test_duplicate_choice_labels_rejected():
    row = make_multi_row()
    row["questions"]["next_action"]["criteria"] = {"A": "写摘要", "B": "写摘要"}
    with pytest.raises(SchemaError, match="重复"):
        to_agentjev_case(row)


def test_export_endpoint_agentjev_format(auth_client: TestClient):
    row = fill_gold(make_multi_row())
    created = auth_client.post("/api/records", json={"row": row})
    assert created.status_code == 200

    export = auth_client.get("/api/export?label_version=v1&format=agentjev")
    assert export.status_code == 200
    assert 'filename="agentjev_cases.jsonl"' in export.headers["Content-Disposition"]
    lines = [line for line in export.text.splitlines() if line.strip()]
    assert len(lines) == 1
    case = json.loads(lines[0])
    assert set(case) == {"id", "group_id", "workflow", "state", "questions", "gold"}
    assert "criteria" not in json.loads(case["questions"])["need_break"]

    # 默认导出保持原样
    default = auth_client.get("/api/export?label_version=v1")
    assert 'filename="dataset.jsonl"' in default.headers["Content-Disposition"]
    assert json.loads(default.text.splitlines()[0])["source"] == "real"


def test_export_endpoint_rejects_unknown_format(auth_client: TestClient):
    response = auth_client.get("/api/export?label_version=v1&format=parquet")
    assert response.status_code == 400
