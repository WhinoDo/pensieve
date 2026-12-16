"""personal-dataset/1 契约校验。"""

from __future__ import annotations

import pytest

from server.personal import (
    PersonalSchemaError,
    content_hash,
    to_dataset_item,
    validate_candidate,
    validate_dataset_item,
)

CANDIDATE = {
    "kind": "preference",
    "payload": {"topic": "工作环境", "preferred": "安静", "scope": "工作时"},
    "statement_type": "explicit_statement",
    "evidence": [{"block": "内容", "quote": "我平时也更喜欢安静的工作环境。"}],
    "source": {"diary_id": "dia-1", "revision_id": "rev-1"},
    "display_text": "偏好工作环境：安静",
}


def test_validate_candidate_ok():
    cand = validate_candidate(CANDIDATE)
    assert cand["schema_version"] == "personal-dataset/1"
    assert cand["kind"] == "preference"
    assert cand["review_status"] == "proposed"
    assert cand["evidence"][0]["quote"].startswith("我平时")


def test_candidate_requires_evidence():
    bad = {**CANDIDATE, "evidence": []}
    with pytest.raises(PersonalSchemaError, match="证据"):
        validate_candidate(bad)


def test_candidate_rejects_unknown_kind():
    bad = {**CANDIDATE, "kind": "habit"}
    with pytest.raises(PersonalSchemaError):
        validate_candidate(bad)


def test_candidate_rejects_inferred_as_fact_label():
    # inferred_reason 合法存在，但不能当 endorsed_preference 用 —— 只校验枚举本身
    cand = validate_candidate(
        {**CANDIDATE, "statement_type": "inferred_reason"}
    )
    assert cand["statement_type"] == "inferred_reason"


def test_evidence_span_must_be_ordered():
    bad = {
        **CANDIDATE,
        "evidence": [{"block": "内容", "quote": "x", "span": [10, 5]}],
    }
    with pytest.raises(PersonalSchemaError):
        validate_candidate(bad)


def test_to_dataset_item_rejects_non_promotable_status():
    """已否决/撤销/被取代的候选不得被提升为正式条目（原实现是空守卫 pass）。"""
    for status in ("rejected", "revoked", "superseded", "source_stale", "needs_clarification"):
        cand = validate_candidate({**CANDIDATE, "review_status": status})
        with pytest.raises(PersonalSchemaError):
            to_dataset_item(cand, logical_id="pref_quiet", item_version=1)


def test_to_dataset_item_allows_promotable_status():
    for status in ("proposed", "ready_for_review", "approved"):
        cand = validate_candidate({**CANDIDATE, "review_status": status})
        assert to_dataset_item(cand, logical_id="x", item_version=1)["review_status"] == "approved"


def test_to_dataset_item_approves():
    cand = validate_candidate(CANDIDATE)
    item = to_dataset_item(cand, logical_id="pref_quiet", item_version=1)
    assert item["review_status"] == "approved"
    assert item["logical_id"] == "pref_quiet"
    assert item["item_version"] == 1
    validate_dataset_item(item)


def test_content_hash_stable():
    a = content_hash({"b": 1, "a": 2})
    b = content_hash({"a": 2, "b": 1})
    assert a == b


def test_dataset_item_requires_logical_id():
    item = to_dataset_item(validate_candidate(CANDIDATE), logical_id="x", item_version=1)
    item["logical_id"] = ""
    with pytest.raises(PersonalSchemaError):
        validate_dataset_item(item)
