"""p2-server-core-b 分区审查修复的回归测试。

只覆盖本次修复引入的行为变化，编号对应发现清单。
"""

from __future__ import annotations

import json
import random
import sqlite3

import httpx
import pytest

from server import agent_runtime
from server.agentjev import to_agentjev_case
from server.datasets.export import build_export, split_by_source_group
from server.jobs import _is_retryable
from server.migrations import applied_versions, run_migrations
from server.personal import (  # noqa: F401
    PersonalSchemaError,
    to_dataset_item,
    validate_candidate,
    validate_dataset_item,
)
from server.questions import (
    build_template_case,
    describe_row,
    generate_cases,
    generate_llm_cases,
)
from server.schema import SchemaError, validate_time
from server.template import parse_template, repair_structure

TEXT = "【开头】\n日期：2026-09-28\n一句话：工作环境。\n\n【状态】\n精力：好\n\n【内容】\n我平时喜欢安静的工作环境。"
QUOTE = "我平时喜欢安静的工作环境。"

CANDIDATE = {
    "kind": "preference",
    "payload": {"topic": "工作环境", "preferred": "安静", "scope": "工作时"},
    "statement_type": "explicit_statement",
    "evidence": [{"block": "内容", "quote": "我平时也更喜欢安静的工作环境。"}],
    "source": {"diary_id": "dia-1", "revision_id": "rev-1"},
    "display_text": "偏好工作环境：安静",
}


def _item(id: str, kind: str, diary_id: str, **kw):
    return {
        "id": id,
        "logical_id": f"l-{id}",
        "item_version": 1,
        "kind": kind,
        "payload": kw.get("payload", {"statement": f"x-{id}"}),
        "display_text": kw.get("display_text", id),
        "status": "approved",
        "source": {"diary_id": diary_id, "revision_id": f"rev-{diary_id}"},
        "quality": {},
        "evidence": kw.get("evidence", [{"block": "内容", "quote": "…"}]),
        "created_at": "2026-09-28T00:00:00Z",
    }


# —— datasets/export.py ————————————————————————————————————————

def test_split_keeps_degenerate_items_in_separate_groups():
    """无 kind/payload 的条目签名同为 [null,null]，不得并进同一来源组。"""
    items = [
        {"id": f"i{n}", "logical_id": f"l{n}", "item_version": 1, "status": "approved"}
        for n in range(12)
    ]
    splits = split_by_source_group(items, seed="s")
    assert splits["val"] and splits["test"]


def test_split_dominant_group_does_not_empty_val_and_test():
    items = [_item(f"b{n}", "fact", "d0") for n in range(19)]
    items.append(_item("c0", "fact", "d1"))
    items.append(_item("c1", "fact", "d2"))
    splits = split_by_source_group(items, seed="s")
    assert splits["val"] and splits["test"]


def test_build_export_manifest_tolerates_items_without_id():
    item = _item("x", "fact", "d1")
    del item["id"]
    result = build_export([item], fmt="personal-jsonl")
    assert result["status"] == "succeeded"
    assert result["manifest"]["items"][0]["id"] is None


def test_decision_v2_manifest_describes_actual_output():
    items = [
        _item("a", "decision", "d1", payload={"situation": "缺字段"}),
        _item("b", "decision", "d1", payload={"situation": "也缺"}),
    ]
    result = build_export(items, fmt="decision-v2")
    assert set(result["manifest"]["splits"]) == {"train"}
    assert set(result["manifest"]["split_item_refs"]) == {"train"}


def test_manifest_source_groups_reflect_merged_groups():
    quote = "今天上午我在图书馆阅读了一整本关于机器学习基础知识以及实际工程应用的专业教材。"
    items = [_item(f"i{n}", "fact", f"d{n}") for n in range(12)]
    items[0]["evidence"] = [{"quote": quote}]
    items[1]["evidence"] = [{"quote": quote.replace("今天", "昨天")}]
    exported = build_export(items, fmt="personal-jsonl", seed="s1")
    groups = exported["manifest"]["source_groups"]
    assert "diary:d1" not in groups
    assert "diary:d0" in groups
    assert len(groups) == 11


# —— extract_personal.py ————————————————————————————————————————

def test_extract_prompt_has_no_doubled_braces():
    from server.extract_personal import PERSONAL_EXTRACT_PROMPT

    assert "{{" not in PERSONAL_EXTRACT_PROMPT
    assert "}}" not in PERSONAL_EXTRACT_PROMPT
    assert '"kind": "fact|preference|event|state|decision"' in PERSONAL_EXTRACT_PROMPT


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"content": None}}]},
    ],
)
def test_extract_rejects_malformed_model_payload(monkeypatch, body):
    from server.extract_personal import extract_personal_candidates

    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
    monkeypatch.setattr(
        "server.extract_personal.complete", lambda *a, _b=body, **kw: _b
    )
    with pytest.raises(ValueError, match="模型返回"):
        extract_personal_candidates("正文", "2026-09-28", "rev-bad")


def test_duplicate_quote_is_flagged_not_pinned(monkeypatch):
    from server.extract_personal import extract_personal_candidates

    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
    text = "我选择了A。中午吃饭。晚上回想，我选择了A。"
    raw = {
        "kind": "fact",
        "payload": {"statement": "我选择了A"},
        "statement_type": "explicit_statement",
        "evidence": [{"block": "内容", "quote": "我选择了A"}],
    }
    monkeypatch.setattr(
        "server.extract_personal.complete",
        lambda *a, **kw: {"choices": [{"message": {"content": json.dumps([raw])}}]},
    )
    candidates, rejected = extract_personal_candidates(text, "2026-09-28", "dup-quote")
    assert rejected == 0
    assert candidates[0]["review_status"] == "needs_clarification"


def test_extract_question_generation_scoped_to_revision(tmp_path, monkeypatch):
    from server.db import Database
    from server.extract_personal import extract_personal_handler

    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
    raw = {
        "kind": "preference",
        "payload": {"topic": "工作环境", "preferred": "安静"},
        "statement_type": "explicit_statement",
        "evidence": [{"block": "内容", "quote": QUOTE}],
    }
    monkeypatch.setattr(
        "server.extract_personal.complete",
        lambda *a, **kw: {"choices": [{"message": {"content": json.dumps([raw])}}]},
    )
    db = Database(tmp_path / "scoped.db")
    try:
        diary = db.insert_diary("2026-09-28", TEXT)
        revision = db.create_revision(
            diary["id"], TEXT, template_version="diary-template/1", template_date="2026-09-28"
        )
        # 别的 revision 留着 open 题：不应抑制本篇出题
        db.insert_question(
            {
                "id": "q-unrelated",
                "type": "extraction_verify",
                "prompt": "别的日记的问题",
                "source_refs": '["rev-other"]',
                "candidate_refs": '["cand-other"]',
            }
        )
        job = db.create_job("extract", f"{revision['id']}:extract-v2", input_ref=revision["id"])
        result = extract_personal_handler(db)(db.lease_job(job["id"], "test"))
        assert result["accepted"] == 1
        open_questions = db.list_questions(status="open")
        assert any(revision["id"] in q["source_refs"] for q in open_questions)
    finally:
        db.close()


# —— db.py ————————————————————————————————————————————————

def test_insert_candidates_deterministic_replay_not_reported_as_inserted(tmp_path):
    from server.db import Database

    db = Database(tmp_path / "cand.db")
    try:
        diary = db.insert_diary("2026-09-28", TEXT)
        revision = db.create_revision(
            diary["id"], TEXT, template_version="diary-template/1", template_date="2026-09-28"
        )
        cand = {
            "id": "cand-fixed",
            "kind": "fact",
            "payload": {"statement": "x"},
            "statement_type": "explicit_statement",
            "evidence": [{"block": "内容", "quote": QUOTE}],
            "review_status": "proposed",
        }
        assert len(db.insert_candidates(revision["id"], [cand])) == 1
        assert db.insert_candidates(revision["id"], [cand]) == []
        assert len(db.list_candidates(revision["id"])) == 1
    finally:
        db.close()


# —— migrations.py ————————————————————————————————————————————————

def test_run_migrations_on_bare_connection_is_self_contained(tmp_path):
    conn = sqlite3.connect(tmp_path / "bare.db")
    try:
        assert run_migrations(conn) == list(range(1, 31))
        assert run_migrations(conn) == []
    finally:
        conn.close()


def test_applied_versions_does_not_commit_pending_transaction(tmp_path):
    conn = sqlite3.connect(tmp_path / "pending.db")
    try:
        conn.execute("CREATE TABLE t(x)")
        conn.execute("INSERT INTO t VALUES (1)")
        applied_versions(conn)
        assert conn.in_transaction
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_duplicate_columns_skip_via_pragma_not_error_text(tmp_path):
    # 与旧库结构对齐：已存在的列要被跳过，且不再依赖错误文案
    from server.db import Database

    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE diaries (id TEXT PRIMARY KEY, diary_date TEXT NOT NULL UNIQUE,"
        " content TEXT NOT NULL, last_extracted_at TEXT, created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, owner_id TEXT NOT NULL DEFAULT 'pensieve')"
    )
    conn.commit()
    conn.close()
    db = Database(path)
    try:
        assert db.migrations_applied == list(range(1, 31))
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(diaries)")}
        assert {"owner_id", "latest_revision_id", "legacy_flag", "withdrawn"} <= columns
    finally:
        db.close()


# —— personal.py ————————————————————————————————————————————————

def test_candidate_rejects_bad_time_precision():
    with pytest.raises(PersonalSchemaError, match="time_precision"):
        validate_candidate({**CANDIDATE, "time_precision": "someday"})


def test_evidence_span_rejects_bools():
    bad = {**CANDIDATE, "evidence": [{"block": "内容", "quote": "x", "span": [True, True]}]}
    with pytest.raises(PersonalSchemaError, match="span"):
        validate_candidate(bad)


def test_dataset_item_requires_evidence():
    item = to_dataset_item(validate_candidate(CANDIDATE), logical_id="x", item_version=1)
    with pytest.raises(PersonalSchemaError, match="证据"):
        validate_dataset_item({**item, "evidence": []})


def test_dataset_item_validates_enums_when_present():
    item = to_dataset_item(validate_candidate(CANDIDATE), logical_id="x", item_version=1)
    with pytest.raises(PersonalSchemaError, match="time_precision"):
        validate_dataset_item({**item, "time_precision": "whenever"})
    with pytest.raises(PersonalSchemaError, match="statement_type"):
        validate_dataset_item({**item, "statement_type": "made_up"})


def test_dataset_item_fills_content_hash_from_payload():
    item = to_dataset_item(validate_candidate(CANDIDATE), logical_id="x", item_version=1)
    exported = {k: v for k, v in item.items() if k != "content_hash"}
    validated = validate_dataset_item(exported)
    assert validated["content_hash"] == item["content_hash"]


# —— question_gen.py ————————————————————————————————————————————————

def test_question_id_covers_prompt_and_options():
    from server.question_gen import Q_MISSING, _q

    a = _q(Q_MISSING, "问题一", ["c1"], options=["是", "否"])
    b = _q(Q_MISSING, "问题二", ["c1"], options=["是", "否"])
    c = _q(Q_MISSING, "问题一", ["c1"], options=["是", "否"])
    assert a["id"] != b["id"]
    assert a["id"] == c["id"]


def test_q_metadata_merges_extra_keywords():
    from server.question_gen import Q_VERIFY, _q

    q = _q(Q_VERIFY, "p", ["c1"], group_size=2, metadata={"topic": "x"})
    assert q["metadata"] == {"group_size": 2, "topic": "x"}


def test_group_size_reflects_listed_candidates():
    from server.question_gen import Q_VERIFY, generate_confirmation_group

    cands = [
        {"id": f"c{i}", "kind": "event", "statement_type": "explicit_statement",
         "display_text": f"内容{i}", "payload": {"title": "x"},
         "evidence": [{"block": "内容", "quote": "…"}]}
        for i in range(10)
    ]
    qs = generate_confirmation_group(cands)
    verify = next(q for q in qs if q["type"] == Q_VERIFY)
    assert verify["metadata"]["group_size"] == 8


def test_decision_observed_action_gets_decision_question():
    from server.question_gen import Q_DECISION, generate_confirmation_group

    cand = {
        "id": "d1",
        "kind": "decision",
        "statement_type": "observed_action",
        "display_text": "选了A",
        "payload": {"situation": "二选一", "chosen": "A"},
        "evidence": [{"block": "内容", "quote": "…"}],
    }
    qs = generate_confirmation_group([cand])
    assert qs[0]["type"] == Q_DECISION
    assert qs[0]["metadata"]["phase"] == "observed_action"


# —— questions.py ————————————————————————————————————————————————

def test_template_medium_pressure_reports_medium(monkeypatch):
    import server.questions as questions_module

    monkeypatch.setattr(
        questions_module, "TIME_BUDGETS", {"low": [90], "medium": [45], "high": [20]}
    )
    row = build_template_case("morning_plan", pressure="medium", rng=random.Random(1))
    assert describe_row(row)["time_pressure"] == "medium"
    row = build_template_case("conflict", pressure="high", rng=random.Random(1))
    assert describe_row(row)["time_pressure"] == "high"


def test_generate_llm_cases_rejects_unknown_workflow_before_call(monkeypatch):
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
    calls = []
    monkeypatch.setattr(
        agent_runtime,
        "DEFAULT_HTTP_TRANSPORT",
        httpx.MockTransport(lambda req: (calls.append(1), httpx.Response(200, json={}, request=req))[1]),
    )
    with pytest.raises(SchemaError, match="workflow"):
        generate_llm_cases(workflows=["nope"])
    assert not calls


def test_generate_llm_cases_malformed_response_raises_schema_error(monkeypatch):
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
    monkeypatch.setattr(
        agent_runtime,
        "DEFAULT_HTTP_TRANSPORT",
        httpx.MockTransport(lambda req: httpx.Response(200, json={"choices": []}, request=req)),
    )
    with pytest.raises(SchemaError, match="结构异常"):
        generate_llm_cases()


def test_generate_cases_surfaces_rejected_model_rows(monkeypatch):
    valid = build_template_case("morning_plan")
    monkeypatch.setattr(
        "server.questions.generate_llm_cases", lambda **kw: ([valid], 3)
    )
    result = generate_cases(count=1, method="llm")
    assert result["method"] == "llm"
    assert result["rejected"] >= 3
    assert len(result["rows"]) == 1


def test_validate_time_rejects_impossible_offsets():
    with pytest.raises(SchemaError):
        validate_time("2026-01-01T10:00:00+99:99")
    with pytest.raises(SchemaError):
        validate_time("2026-01-01T10:00:00+08:70")
    validate_time("2026-01-01T10:00:00+08:00")


# —— template.py ————————————————————————————————————————————————

def test_content_colon_lines_not_treated_as_fields():
    text = (
        "【开头】\n日期：2026-09-28\n一句话：\n\n【状态】\n精力：好\n心情：稳\n\n"
        "【内容】\n注意：明天要早起。\n日期：被写进正文的一行\nhttp://example.com\n"
    )
    parsed = parse_template(text)
    assert parsed.date == "2026-09-28"
    assert "注意" not in parsed.fields
    assert "http" not in parsed.fields
    assert parsed.fields.get("日期") == "2026-09-28"


def test_crlf_blocks_still_recognized():
    text = (
        "【开头】\r\n日期：2026-09-28\r\n一句话：\r\n\r\n【状态】\r\n精力：好\r\n\r\n"
        "【内容】\r\n正文。\r\n"
    )
    parsed = parse_template(text)
    assert parsed.has_required_blocks
    assert parsed.date == "2026-09-28"


def test_repair_adds_date_to_complete_blocks():
    text = (
        "【开头】\n日期：2026-13-99\n一句话：\n\n【状态】\n精力：好\n心情：稳\n\n"
        "【内容】\n今天散步。\n"
    )
    repaired = repair_structure(text, today="2026-09-28")
    assert repaired != text
    parsed = parse_template(repaired)
    assert parsed.has_required_blocks
    assert parsed.date == "2026-09-28"
    assert "今天散步。" in repaired
    assert repaired.count("【开头】") == 1


def test_repair_partial_preserves_existing_blocks():
    text = "【开头】\n日期：2026-09-28\n一句话：测试\n"
    repaired = repair_structure(text, today="2026-09-28")
    assert repaired.count("【开头】") == 1
    assert "【状态】" in repaired and "【内容】" in repaired
    assert "一句话：测试" in repaired
    parsed = parse_template(repaired)
    assert parsed.has_required_blocks


# —— agentjev.py / jobs.py ————————————————————————————————————————

def test_agentjev_missing_required_fields_raise_schema_error():
    row = {"id": "r1", "workflow": "conflict"}
    with pytest.raises(SchemaError, match="state"):
        to_agentjev_case(row)


def test_retryable_status_codes_match_whole_words_only():
    assert _is_retryable(ValueError("Client error 429 Too Many Requests")) is True
    assert _is_retryable(ValueError("第 4290 个场景处理失败")) is False
    assert _is_retryable(ValueError("revision rev-503a 不存在")) is False
    assert _is_retryable(TimeoutError("x")) is True
