"""不可信输入必须转成领域错误（SchemaError/ValueError），不能抛裸 TypeError/KeyError。

覆盖 ocr 报告里 backup.py / schema.py / agent_runtime.py 的解析缺口。
"""
from __future__ import annotations

import json

import pytest

from server.backup import _validate_envelope
from server.schema import SchemaError, parse_import, validate_gold, validate_row

BASE_ROW = {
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
            {"id": "A", "action": "写摘要", "duration_minutes": 20,
             "deadline": "今天", "delay_cost": "影响提交"},
            {"id": "B", "action": "休息", "duration_minutes": None,
             "deadline": None, "delay_cost": "未知"},
        ],
    },
    "questions": {
        "next_action": {
            "type": "choice",
            "instructions": "选择下一步行动。",
            "criteria": {"A": "写摘要", "B": "休息"},
        }
    },
    "gold": {
        "next_action": {
            "answer": "A",
            "probabilities": {"A": 1.0, "B": 0.0},
        }
    },
}


def _row(**over):
    row = json.loads(json.dumps(BASE_ROW))
    row.update(over)
    return row


# —— schema.py：类型 / 有限性 ————————————————————————


@pytest.mark.parametrize("bad_source", [["real"], {"a": 1}, 5, None, True])
def test_unhashable_or_wrongtype_source_raises_schema_error(bad_source):
    """source 未做类型校验就做集合成员判断，会抛 TypeError: unhashable。"""
    with pytest.raises(SchemaError):
        validate_row(_row(source=bad_source), allow_unanswered=True)


@pytest.mark.parametrize("minutes", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_available_minutes_rejected(minutes):
    """NaN/Infinity 是 float 且 < 0 为假，原来会静默通过。"""
    row = _row()
    row["state"]["available_minutes"] = minutes
    with pytest.raises(SchemaError):
        validate_row(row, allow_unanswered=True)


def test_finite_available_minutes_still_accepted():
    validate_row(_row(), allow_unanswered=True)
    row = _row()
    row["state"]["available_minutes"] = 0
    validate_row(row, allow_unanswered=True)


# —— schema.py：gold.answer 的逐题型类型 ——————————————


def _gold(qtype, answer, probs):
    """按题型构造合法的 question 定义（noul 无 criteria，score 用有序档位列表）。"""
    if qtype == "choice":
        question = {"type": "choice", "instructions": "x",
                    "criteria": {k: k for k in probs}}
    elif qtype == "score":
        question = {"type": "score", "instructions": "x",
                    "criteria": [str(i) for i in range(len(probs))]}
    else:
        question = {"type": "noul", "instructions": "x"}
    return question, {"answer": answer, "probabilities": probs}


def test_noul_answer_rejects_int_bools():
    """True == 1，不校验类型时 1/0 会被当成布尔接受。"""
    question, gold = _gold("noul", 1, {"false": 0.0, "true": 1.0})
    with pytest.raises(SchemaError):
        validate_gold(question, gold, "q1")
    question, gold = _gold("noul", True, {"false": 0.0, "true": 1.0})
    validate_gold(question, gold, "q1")


def test_score_answer_rejects_bool():
    """score 题里 True 会与 int(best) 相等而被接受。"""
    question, gold = _gold("score", True, {"0": 0.0, "1": 1.0})
    with pytest.raises(SchemaError):
        validate_gold(question, gold, "q1")
    question, gold = _gold("score", 1, {"0": 0.0, "1": 1.0})
    validate_gold(question, gold, "q1")


def test_choice_answer_rejects_non_string():
    question, gold = _gold("choice", 1, {"A": 0.0, "B": 1.0})
    with pytest.raises(SchemaError):
        validate_gold(question, gold, "q1")
    question, gold = _gold("choice", "B", {"A": 0.0, "B": 1.0})
    validate_gold(question, gold, "q1")


# —— schema.py：parse_import 备份信封 ——————————————————

@pytest.mark.parametrize("bad_records", [None, "x", 5, {"a": 1}])
def test_backup_records_non_list_raises_schema_error(bad_records):
    payload = json.dumps({"format": "pensieve-backup", "records": bad_records})
    with pytest.raises(SchemaError):
        parse_import(payload)


def test_backup_records_missing_key_treated_as_empty():
    result = parse_import(json.dumps({"format": "pensieve-backup"}))
    assert result["records"] == []


# —— backup.py：校验和与不可序列化值 ——————————————————


def _envelope(**over):
    env = {
        "format": "pensieve-personal-backup",
        "version": 2,
        "created_at": "2026-09-28T00:00:00+00:00",
        "editorDraft": None,
        "diaries": [],
        "diary_drafts": [],
        "diary_revisions": [],
        "revision_spans": [],
        "candidates": [],
        "dataset_items": [],
        "questions_v2": [],
        "answers_v2": [],
        "review_events": [],
        "jobs": [],
        "memory_links": [],
        "memory_index": [],
        "dataset_exports": [],
        "generation_runs": [],
        "records": [],
    }
    env.update(over)
    return env


def test_checksum_mismatch_rejected():
    env = _envelope(checksum="0" * 64)
    with pytest.raises(SchemaError):
        _validate_envelope(env)


def test_nan_in_backup_raises_schema_error_not_valueerror():
    """json.loads 接受 NaN，但 checksum 用 allow_nan=False 序列化会抛 ValueError。"""
    from server.backup import checksum

    env = _envelope()
    env["diaries"] = [{"content": float("nan")}]
    env["checksum"] = "0" * 64
    with pytest.raises(SchemaError):
        _validate_envelope(env)
    # 顺带确认根因确实是序列化失败，而不是校验和不符
    with pytest.raises(ValueError):
        checksum({k: v for k, v in env.items() if k != "checksum"})


# —— agent_runtime.py：子进程输出的解析 ————————————————


def test_agent_runtime_empty_stdout_raises_valueerror(monkeypatch):
    from server import agent_runtime

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    monkeypatch.setattr(agent_runtime.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(ValueError):
        agent_runtime.complete({"model": "m"}, "http://x/v1", "k", kind="assist", timeout=1.0)


def test_agent_runtime_failure_includes_stderr(monkeypatch):
    from server import agent_runtime

    class Result:
        returncode = 1
        stdout = ""
        stderr = "ENOENT: cannot find module 'x'"

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    monkeypatch.setattr(agent_runtime.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(ValueError) as exc:
        agent_runtime.complete({"model": "m"}, "http://x/v1", "k", kind="assist", timeout=1.0)
    assert "ENOENT" in str(exc.value), "stderr 里的真实原因必须透出"
