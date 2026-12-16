"""题目生成：确认/澄清/决策回顾/冲突（E01）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.question_gen import (
    Q_CONFLICT,
    Q_DECISION,
    Q_PREFERENCE,
    Q_VERIFY,
    generate_confirmation_group,
    generate_conflict_clarify,
    generate_decision_review,
    prioritize,
    to_question_row,
)

SAMPLE = """【开头】
日期：2026-09-28
一句话：先写周报，偏好安静环境。

【状态】
精力：偏低
心情：平静

【内容】
最后先写了周报。我说更想在安静的地方工作。
我平时也更喜欢安静的工作环境。
"""


def _cand(id: str, kind: str = "event", statement: str = "observed_action", **kw):
    return {
        "id": id,
        "kind": kind,
        "statement_type": statement,
        "display_text": kw.get("display_text", f"内容{id}"),
        "review_status": kw.get("review_status", "proposed"),
        "quality": kw.get("quality", {}),
        "payload": kw.get("payload", {"title": "x"}),
        "evidence": [{"block": "内容", "quote": "…"}],
    }


# —— 单元 ————————————————————————————————————————————

def test_confirmation_group_for_clear_candidates():
    cands = [_cand("a"), _cand("b")]
    qs = generate_confirmation_group(cands, diary_date="2026-09-28")
    assert len(qs) == 1
    assert qs[0]["type"] == Q_VERIFY
    assert set(qs[0]["candidate_refs"]) == {"a", "b"}
    assert "2026-09-28" in qs[0]["prompt"]


def test_unclear_candidates_get_separate_questions():
    cands = [
        _cand("clear"),
        _cand("unclear", review_status="needs_clarification"),
        _cand("inferred", statement="inferred_reason"),
    ]
    qs = generate_confirmation_group(cands)
    # 1 确认组 + 1-2 澄清题（上限 3）
    assert 2 <= len(qs) <= 3
    types = {q["type"] for q in qs}
    assert Q_VERIFY in types


def test_preference_question_for_observed_action():
    cands = [_cand("act", kind="preference", statement="observed_action", display_text="去了咖啡店")]
    qs = generate_confirmation_group(cands)
    # observed_action 会被分到 unclear → 偏好确认题
    pref_qs = [q for q in qs if q["type"] == Q_PREFERENCE]
    assert pref_qs
    assert "仅限当时" in pref_qs[0]["prompt"] or "平时" in pref_qs[0]["prompt"]


def test_decision_review_separates_action_and_endorsement():
    cand = _cand(
        "dec",
        kind="decision",
        statement="observed_action",
        payload={"situation": "二选一", "options": ["A", "B"], "chosen": "A"},
        display_text="选了 A",
    )
    qs = generate_decision_review(cand)
    assert len(qs) == 2
    phases = [q["metadata"].get("phase") for q in qs]
    assert "observed_action" in phases
    assert "endorsed_preference" in phases
    # 认可题不预选答案
    endorse = next(q for q in qs if q["metadata"].get("phase") == "endorsed_preference")
    assert "认可" in endorse["prompt"]


def test_conflict_clarify_when_preference_differs():
    new = _cand("new", kind="preference", statement="explicit_statement",
                payload={"topic": "工作环境", "preferred": "安静"})
    old_items = [
        {
            "id": "old-1",
            "kind": "preference",
            "payload": {"topic": "工作环境", "preferred": "热闹"},
        }
    ]
    q = generate_conflict_clarify(new, old_items)
    assert q is not None
    assert q["type"] == Q_CONFLICT
    assert "安静" in q["prompt"] and "热闹" in q["prompt"]


def test_conflict_none_when_no_conflict():
    new = _cand("new", kind="preference", payload={"topic": "X", "preferred": "A"})
    assert generate_conflict_clarify(new, []) is None


def test_prioritize_caps_at_three():
    qs = [_cand(f"c{i}") for i in range(10)]
    generated = generate_confirmation_group(qs)
    assert len(generated) <= 3


def test_to_question_row_shape():
    q = generate_confirmation_group([_cand("a")])[0]
    row = to_question_row(q)
    assert row["id"].startswith("q-")
    assert row["type"] == Q_VERIFY
    assert row["status"] == "open"


# —— API ————————————————————————————————————————————

@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "q.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


def test_generate_questions_api(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    db.insert_candidates(
        submit["revision_id"],
        [
            {
                "id": "c1",
                "kind": "preference",
                "payload": {"topic": "工作环境", "preferred": "安静"},
                "display_text": "偏好安静环境",
                "statement_type": "explicit_statement",
                "evidence": [{"block": "内容", "quote": "我平时也更喜欢安静的工作环境。"}],
                "review_status": "proposed",
                "quality": {"evidence_ok": True},
            }
        ],
    )
    res = client.post("/api/questions/generate")
    data = res.json()
    assert data["created"] >= 1
    assert data["questions"]

    # next
    nxt = client.get("/api/questions/next").json()
    assert nxt["question"] is not None
    qid = nxt["question"]["id"]

    # answer（携带服务端同步版本：缺版本会被明确拒绝）
    question = nxt["question"]
    ans = client.post(
        f"/api/questions/{qid}/answers",
        json={
            "response": "全部准确",
            "action": "answer",
            "expected_entity_version": question["entity_version"],
        },
    ).json()
    assert ans["status"] == "answered"

    # skip（与 answers 同一版本围栏：缺版本 400、陈旧 409）
    nxt2 = client.get("/api/questions/next").json()
    if nxt2["question"]:
        target = nxt2["question"]
        assert client.post(f"/api/questions/{target['id']}/skip").status_code == 400
        assert client.post(f"/api/questions/{target['id']}/skip",
                           json={"expected_entity_version": target["entity_version"] + 7}).status_code == 409
        skip = client.post(f"/api/questions/{target['id']}/skip",
                           json={"expected_entity_version": target["entity_version"]}).json()
        assert skip["status"] == "deferred"


def test_generate_idempotent(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    db.insert_candidates(
        submit["revision_id"],
        [
            {
                "id": "c1",
                "kind": "event",
                "payload": {"title": "写周报"},
                "display_text": "先写周报",
                "statement_type": "observed_action",
                "evidence": [{"block": "内容", "quote": "最后先写了周报"}],
                "review_status": "proposed",
                "quality": {"evidence_ok": True},
            }
        ],
    )
    first = client.post("/api/questions/generate").json()
    second = client.post("/api/questions/generate").json()
    assert second["created"] == 0  # 已有 open 题时不重复建
    assert len(second["questions"]) == len(first["questions"])
