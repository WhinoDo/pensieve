"""Spec S1 完整测试：训推共享常量、迁移 22、备份 v14、通道 A/B 软概率、防污染围栏、撤回清除联动与双通道防泄漏合流导出。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import sqlite3
import zipfile
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from server import migrations
from server.agentjev import to_agentjev_case
from server.backup import (
    ROUTING_DATASET_TABLES,
    V13_TABLES,
    VERSION,
    checksum,
)
from server.dataset_service import purge_diary, withdraw_diary
from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.judgments.review import answer_case, review_case
from server.judgments.schema import AnswerRequest, ReviewRequest
from server.main import create_app
from server.memory.sidecar_rag import SidecarCandidate
from server.routing_dataset import (
    GRAPH_CHOICE_QUESTION_ID,
    RoutingCaseError,
    build_ibis_option_weighing_record,
    classify_generator_tier,
    compute_disagreement_score,
    compute_ibis_soft_probabilities,
    export_merged_agentjev_cases,
    retract_recent_noise_prune_cases,
    routing_case_input_fits,
    sanitize_generator_model,
    validate_routing_question_and_gold,
)
from server.schema import SchemaError
from server.thinking_graph import (
    GATE_COMPLEXITY_LEVELS,
    GATE_QUESTION_ORDER,
    GATE_THINKING_MOVE_OPTIONS,
    GATE_TOPOLOGY_OPTIONS,
    SIDECAR_TAG_OPTIONS,
    DecisionGateClient,
    build_agentjev_gate_question,
    build_agentjev_sidecar_rel_question,
    build_agentjev_sidecar_tag_question,
    build_sglang_gate_questions,
    build_sglang_sidecar_questions,
)
from tools.prepare_pensieve_data import convert as prepare_convert


def _sign(pkg: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in pkg.items() if k != "checksum"}
    pkg["checksum"] = checksum(body)
    return pkg


@pytest.fixture()
def auth_client(tmp_path):
    app = create_app(db_path=tmp_path / "routing.db", auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        yield client


def _fake_jev_prepare(request: dict[str, Any]) -> list[dict[str, Any]]:
    """与上游 jev_service.contract.prepare 同构的三题型归一化替身（choice / score / boolean）。"""
    out = dict(request)
    normalized_questions = []
    for q in request["questions"]:
        q_copy = dict(q)
        qtype = q_copy["type"]
        if qtype == "choice":
            q_copy["keys"] = list(q_copy["options"].keys())
        elif qtype == "score":
            q_copy["keys"] = [str(i) for i in range(len(q_copy["levels"]))]
        elif qtype == "boolean":
            q_copy["keys"] = ["false", "true"]
        else:
            raise AssertionError(f"unsupported question type: {qtype}")
        normalized_questions.append(q_copy)
    out["questions"] = normalized_questions
    return [out]


def _seed_approved_judgment_case(
    db: Database,
    diary_id: str,
    *,
    case_suffix: str,
    training: bool = True,
) -> dict[str, Any]:
    raw = f"日记 {case_suffix}：今晚在写架构方案和散步恢复精力之间纠结，最后决定先写完核心草案。"
    revision = db.create_revision(diary_id, raw, template_version="test/1")
    repo = JudgmentRepository(db)
    seg = repo.map_segment(owner_id="pensieve", revision_id=revision["id"], start=0, end=len(raw))
    run = repo.create_run(
        owner_id="pensieve",
        revision_id=revision["id"],
        capture_mode="freeform",
        recipe_version="test/1",
    )
    opt_a = f"opt_a_{case_suffix}"
    opt_b = f"opt_b_{case_suffix}"
    quote_a = "写架构方案"
    quote_b = "散步恢复精力"
    idx_a = raw.index(quote_a)
    idx_b = raw.index(quote_b)
    case_payload = {
        "schema_version": "pensieve-judgment/1",
        "case_id": f"case-{case_suffix}",
        "case_version": 1,
        "owner_id": "pensieve",
        "episode_id": f"episode-{case_suffix}",
        "lineage_group_id": f"diary-{diary_id}",
        "recorded_at": revision["submitted_at"],
        "occurred_at": None,
        "information_cutoff": None,
        "time_precision": "unknown",
        "context": {
            "time_of_day": "evening",
            "available_minutes": 45,
            "energy": "中等",
            "goal": f"推进任务 {case_suffix}",
            "constraints": ["22:30 前结束"],
        },
        "options": [
            {
                "option_id": opt_a,
                "text": f"写架构方案（{case_suffix}）",
                "duration_minutes": 40,
                "origin": "source",
                "confirmed": False,
            },
            {
                "option_id": opt_b,
                "text": f"散步恢复精力（{case_suffix}）",
                "duration_minutes": 25,
                "origin": "source",
                "confirmed": False,
            },
        ],
        "question": {
            "question_id": f"q-{case_suffix}",
            "question_version": 1,
            "options_version": 1,
            "type": "choice",
            "task": "predict_endorsed_action",
            "prompt": "现在回看，你更认可哪个选择？",
        },
        "observed_option_id": None,
        "outcome": None,
        "label": None,
        "field_evidence": {
            "episode": [
                {
                    "revision_id": revision["id"],
                    "segment_id": seg,
                    "content_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    "start": 0,
                    "end": len(raw),
                    "quote": raw,
                    "origin": "user",
                }
            ],
            f"options.{opt_a}": [
                {
                    "revision_id": revision["id"],
                    "segment_id": seg,
                    "content_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    "start": idx_a,
                    "end": idx_a + len(quote_a),
                    "quote": quote_a,
                    "origin": "user",
                }
            ],
            f"options.{opt_b}": [
                {
                    "revision_id": revision["id"],
                    "segment_id": seg,
                    "content_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    "start": idx_b,
                    "end": idx_b + len(quote_b),
                    "quote": quote_b,
                    "origin": "user",
                }
            ],
        },
        "status": "needs_clarification",
        "usage": {"assistance": False, "training": False},
        "blocking_reasons": ["needs_user_label"],
        "memory_context": "none",
    }
    repo.save_case(case_payload, owner_id="pensieve", run_id=run["id"], expected_version=0)
    answered = answer_case(
        db,
        f"case-{case_suffix}",
        "pensieve",
        AnswerRequest.model_validate(
            {
                "answer": {
                    "action": "select",
                    "expected_case_version": 1,
                    "question_id": f"q-{case_suffix}",
                    "question_version": 1,
                    "options_version": 1,
                    "option_id": opt_a,
                }
            }
        ),
    )
    reviewed = review_case(
        db,
        f"case-{case_suffix}",
        "pensieve",
        ReviewRequest.model_validate(
            {
                "expected_version": answered.case_version,
                "action": "approve",
                "usage": {"assistance": True, "training": training},
            }
        ),
    )
    return reviewed.model_dump(mode="json")


# ———————————————————— 1. 训推共享常量逐字同构 ————————————————————


def test_shared_gate_and_sidecar_constants_are_identical_between_online_and_offline():
    sglang_gate = build_sglang_gate_questions()
    assert [q["id"] for q in sglang_gate] == list(GATE_QUESTION_ORDER)

    by_id = {q["id"]: q for q in sglang_gate}
    for qid in GATE_QUESTION_ORDER:
        online = by_id[qid]
        offline = build_agentjev_gate_question(qid)
        assert offline["instructions"] == online["question"]
        if online["type"] == "yes_no":
            assert offline["type"] == "noul"
            assert "criteria" not in offline
        elif online["type"] == "choice":
            assert offline["type"] == "choice"
            assert list(offline["criteria"].items()) == [
                (opt["name"], opt["description"]) for opt in online["options"]
            ]
        elif online["type"] == "score":
            assert offline["type"] == "score"
            assert offline["criteria"] == online["levels"]

    assert tuple(by_id["complexity"]["levels"]) == GATE_COMPLEXITY_LEVELS
    assert tuple((o["name"], o["description"]) for o in by_id["thinking_move"]["options"]) == GATE_THINKING_MOVE_OPTIONS
    assert tuple((o["name"], o["description"]) for o in by_id["topology"]["options"]) == GATE_TOPOLOGY_OPTIONS

    cand = SidecarCandidate(
        ref_id="item:1",
        source_type="dataset_item",
        source_id="1",
        title="SGLang RadixAttention 复盘",
        snippet="前缀树复用需要历史检查点字节永不改写，旁路 RAG 不得混入主 Prompt。",
        full_text="前缀树复用需要历史检查点字节永不改写，旁路 RAG 不得混入主 Prompt。",
        score=0.88,
        created_at="2026-12-10T10:00:00Z",
    )
    sglang_sidecar = build_sglang_sidecar_questions([cand])
    offline_rel = build_agentjev_sidecar_rel_question(cand.title, cand.snippet)
    offline_tag = build_agentjev_sidecar_tag_question(cand.title)
    assert sglang_sidecar[0]["question"] == offline_rel["instructions"]
    assert sglang_sidecar[1]["question"] == offline_tag["instructions"]
    assert list(offline_tag["criteria"].items()) == list(SIDECAR_TAG_OPTIONS)

    # 线上 DecisionGateClient 发出的真实请求体也与共享常量逐字一致
    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "should_update": {"value": "yes", "confidence": 0.91},
                    "thinking_move": {"choice": "weighing"},
                    "complexity": {"score": 3.0, "label_mass": 0.86, "type": "score"},
                    "need_rag": {"value": "yes", "confidence": 0.85},
                    "topology": {"choice": "tradeoff_decision"},
                    "rel_0": {"value": "yes", "confidence": 0.90},
                    "tag_0": {"choice": "view_shift"},
                }
            },
        )

    client = DecisionGateClient(base_url="http://127.0.0.1:30001", transport=httpx.MockTransport(handler))

    async def _exercise() -> None:
        await client.evaluate_turn(body="对比方案 A 和方案 B 的显存代价。", prev_body="", graph_summary="{}")
        await client.filter_sidecar_candidates(query="对比方案 A 和方案 B", candidates=[cand])

    asyncio.run(_exercise())
    assert captured_payloads[0]["questions"] == sglang_gate
    assert captured_payloads[1]["questions"] == sglang_sidecar


# ———————————————————— 2. 迁移 22、备份 v14 与 v13 兼容恢复 ————————————————————


def test_migration_22_backup_v14_roundtrip_v13_compat_and_tamper_rejection(tmp_path, monkeypatch):
    v13_path = tmp_path / "v13-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:21])
        v13_db = Database(v13_path)
        try:
            d13 = v13_db.insert_diary("2026-12-16", "v13 既有日记正文。")
            v13_pkg = _sign(
                {
                    "format": "pensieve-personal-backup",
                    "version": 13,
                    "schema_version": 13,
                    "created_at": "2026-12-16T08:00:00Z",
                    "editorDraft": None,
                    **{
                        table: [dict(r) for r in v13_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                        for table in V13_TABLES
                    },
                }
            )
        finally:
            v13_db.close()

    # 迁移 22 中途失败必须原子回滚
    with monkeypatch.context() as patch:
        v22, name22, stmts22 = migrations.MIGRATIONS[21]
        assert v22 == 22
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:21], (v22, name22, [*stmts22, "INSERT INTO missing_v22_probe VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(v13_path)

    upgraded = Database(v13_path)
    try:
        assert upgraded.migrations_applied == [22, 23, 24, 25, 26, 27, 28, 29, 30]
        rec = build_ibis_option_weighing_record(
            diary_id=d13["id"],
            issue_node_id="n_issue_1",
            selected_option_id="opt_a",
            options=[
                {"option_id": "opt_a", "text": "微调 0.6B 决策网关", "pros_summary": ["快"]},
                {"option_id": "opt_b", "text": "全量微调 35B 主模型", "cons_summary": ["显存高"]},
            ],
            goal="选定赛期微调路径",
            constraints=["单卡 48GB"],
            confidence_tier="clear",
        )
        from server.routing_dataset import update_routing_case, upsert_routing_case

        stored = upsert_routing_case(upgraded, rec)
        approved = update_routing_case(
            upgraded,
            stored["case_id"],
            expected_case_version=stored["case_version"],
            action="approve",
            training_authorized=True,
        )
        assert approved["status"] == "approved"
        assert approved["training_authorized"] is True

        backup_v14 = upgraded.full_backup()
        assert backup_v14["version"] == VERSION == 19
        assert backup_v14["schema_version"] == 19
        assert len(backup_v14["thinking_routing_cases"]) == 1
    finally:
        upgraded.close()

    # v14 往返空库恢复
    restored_v14 = Database(tmp_path / "v14-restored.db")
    try:
        counts = restored_v14.restore_backup(backup_v14)
        assert counts["thinking_routing_cases"] == 1
        assert restored_v14.full_backup()["thinking_routing_cases"] == backup_v14["thinking_routing_cases"]
    finally:
        restored_v14.close()

    # v13 旧包恢复到 v14 空库（thinking_routing_cases 自动为空表）
    restored_v13 = Database(tmp_path / "v13-to-v14.db")
    try:
        counts_v13 = restored_v13.restore_backup(v13_pkg)
        assert all(counts_v13[t] == 0 for t in ROUTING_DATASET_TABLES)
        after_v13 = restored_v13.full_backup()
        assert after_v13["version"] == 19
        assert after_v13["thinking_routing_cases"] == []
    finally:
        restored_v13.close()

    # 篡改 v14 路由案例行的各类异常必须被校验拒绝
    for idx, mutate in enumerate(
        (
            lambda b: b["thinking_routing_cases"][0].update(group_id="wrong-group"),
            lambda b: b["thinking_routing_cases"][0].update(status="needs_review", training_authorized=1),
            lambda b: b["thinking_routing_cases"][0].update(workflow="bad_workflow"),
            lambda b: b["thinking_routing_cases"][0].update(signal_kind="bad_signal"),
            lambda b: b["thinking_routing_cases"][0].update(disagreement_score=1.5),
            lambda b: b["thinking_routing_cases"][0].update(state_json="not-json"),
            lambda b: b["thinking_routing_cases"][0].update(
                gold_json=json.dumps({GRAPH_CHOICE_QUESTION_ID: {"answer": "opt_a", "probabilities": {"opt_a": 0.4, "opt_b": 0.6}}})
            ),
            lambda b: b["thinking_routing_cases"][0].update(
                evidence_json=json.dumps([{"start": 0, "end": 5, "quote": "短"}])
            ),
            lambda b: b["thinking_routing_cases"][0].update(generator_model="/Users/private/models/Qwen3-4B"),
            lambda b: b["thinking_routing_cases"][0].update(context_meta_json="not-json"),
        )
    ):
        bad = copy.deepcopy(backup_v14)
        mutate(bad)
        _sign(bad)
        bad_db = Database(tmp_path / f"bad-v14-{idx}.db")
        try:
            with pytest.raises((SchemaError, sqlite3.IntegrityError)):
                bad_db.restore_backup(bad)
        finally:
            bad_db.close()


# ———————————————————— 3. 通道 A 软概率公式、截断重归一化与 2048 字节预算 ————————————————————


def test_ibis_soft_probabilities_presets_archived_penalty_and_water_filling_cap():
    opts3 = [
        {"option_id": "opt_1", "pro_count": 2, "con_count": 0, "archived": False},
        {"option_id": "opt_2", "pro_count": 3, "con_count": 0, "archived": False},
        {"option_id": "opt_3", "pro_count": 0, "con_count": 2, "archived": True},
    ]
    for tier, expected_alpha in (
        ("close_call", max(0.52, 1.0 / 3.0 + 0.04)),
        ("slight", 0.70),
        ("clear", 0.85),
        ("decisive", 0.95),
    ):
        probs = compute_ibis_soft_probabilities(opts3, "opt_1", confidence_tier=tier)
        assert sum(probs.values()) == pytest.approx(1.0, abs=1e-6)
        assert probs["opt_1"] == pytest.approx(expected_alpha, abs=1e-5)
        assert probs["opt_1"] > probs["opt_2"] > probs["opt_3"] > 0

    # K=2 close_call => max(0.52, 0.5 + 0.04) == 0.54
    opts2 = [
        {"option_id": "a", "pro_count": 1, "con_count": 0, "archived": False},
        {"option_id": "b", "pro_count": 0, "con_count": 0, "archived": False},
    ]
    probs2 = compute_ibis_soft_probabilities(opts2, "a", confidence_tier="close_call")
    assert probs2["a"] == pytest.approx(0.54, abs=1e-6)
    assert probs2["b"] == pytest.approx(0.46, abs=1e-6)

    # K>=3 极端不对称次优项触发上限截断 (cap = alpha - 0.01) 并重归一化，确保唯一最大值恒为主选
    extreme_opts = [
        {"option_id": "star", "pro_count": 0, "con_count": 0, "archived": False},
        {"option_id": "heavy_pro", "pro_count": 25, "con_count": 0, "archived": False},
        {"option_id": "heavy_con", "pro_count": 0, "con_count": 25, "archived": True},
    ]
    capped = compute_ibis_soft_probabilities(extreme_opts, "star", primary_prob=0.42)
    assert sum(capped.values()) == pytest.approx(1.0, abs=1e-6)
    assert capped["star"] == pytest.approx(0.42, abs=1e-5)
    assert capped["heavy_pro"] <= 0.41 + 1e-6
    assert capped["star"] > capped["heavy_pro"] > capped["heavy_con"]
    questions = {
        GRAPH_CHOICE_QUESTION_ID: {
            "type": "choice",
            "instructions": "选择方案",
            "criteria": {"star": "主选", "heavy_pro": "次优1", "heavy_con": "次优2"},
        }
    }
    validate_routing_question_and_gold(
        questions,
        {GRAPH_CHOICE_QUESTION_ID: {"answer": "star", "probabilities": capped}},
    )


def test_ibis_record_enforces_2048_byte_budget_and_caps_options():
    long_goal = "这是一个极长的架构决策目标说明，" * 80
    long_constraints = [f"约束条件{i}：" + ("显存与延迟边界要求" * 20) for i in range(6)]
    many_options = [
        {
            "option_id": f"opt_{i}",
            "text": f"方案 {i} 的简洁描述",
            "pros_summary": ["优势一" * 20, "优势二" * 20, "优势三" * 20],
            "cons_summary": ["风险一" * 20, "风险二" * 20],
            "pro_count": 6 - i,
            "con_count": i,
        }
        for i in range(8)
    ]
    rec = build_ibis_option_weighing_record(
        diary_id="d-long",
        issue_node_id="n_issue",
        selected_option_id="opt_7",
        options=many_options,
        goal=long_goal,
        constraints=long_constraints,
        confidence_tier="slight",
    )
    assert len(rec["state"]["options"]) == 6
    assert any(o["option_id"] == "opt_7" for o in rec["state"]["options"])
    assert len(rec["state"]["context"]["constraints"]) <= 4
    assert routing_case_input_fits(rec["state"], rec["questions"], max_bytes=2048)
    to_agentjev_case(
        {
            "id": rec["dedup_key"],
            "group_id": rec["group_id"],
            "workflow": rec["workflow"],
            "state": rec["state"],
            "questions": rec["questions"],
            "gold": rec["gold"],
        }
    )


# ———————————————————— 4. 通道 B 采集、防污染围栏、幂等去重与纠偏排序 ————————————————————


def test_channel_b_signals_anti_contamination_and_disagreement_sorting(auth_client: TestClient):
    db: Database = auth_client.app.state.db
    diary = db.insert_diary("2026-12-16", "今天先测试 SGLang 双端口 🚀 路由采集，讨论方案 A 与方案 B。")
    body = diary["content"]
    quote = "测试 SGLang 双端口 🚀 路由采集"
    start = body.index(quote)
    end = start + len(quote)

    # 1) 防外部文献/候选节点污染：source / 未授权 reference / candidate 一律拒绝
    for bad_node in (
        {"id": "src_1", "kind": "source", "label": "外部论文摘录", "origin": "reference", "stage": "committed"},
        {"id": "ref_1", "kind": "fact", "label": "文献派生未确认卡", "origin": "reference", "stage": "committed"},
        {"id": "cand_1", "kind": "option", "label": "未采纳候选卡", "origin": "ai_diverged", "stage": "candidate"},
    ):
        r = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "wheel_diverge_escalation",
                "diary_id": diary["id"],
                "node": bad_node,
                "diverge_mode": "diverge_challenge",
                "raw_body": body,
                "gate_complexity": 2,
            },
        )
        assert r.status_code == 422, r.text

    # 显式提升为 personal_eligible=True 且 committed 的 reference 节点允许采样
    promoted = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": diary["id"],
            "node": {
                "id": "ref_ok",
                "kind": "issue",
                "label": "内化后的技术取舍",
                "origin": "reference",
                "stage": "committed",
                "personal_eligible": True,
            },
            "diverge_mode": "diverge_challenge",
            "raw_body": body,
            "gate_complexity": 2,
            "gate_prediction": {"complexity": 2, "label_mass": 0.90, "thinking_move": "framing"},
        },
    )
    assert promoted.status_code == 200, promoted.text
    esc_case = promoted.json()["cases"][0]
    assert esc_case["workflow"] == "thinking_gate"
    assert esc_case["dedup_key"] == f"esc:{diary['id']}:ref_ok:challenge"
    assert esc_case["gold"]["complexity"]["answer"] == 4
    assert esc_case["gold"]["complexity"]["probabilities"] == {
        "0": 0.02,
        "1": 0.05,
        "2": 0.13,
        "3": 0.32,
        "4": 0.48,
    }
    assert esc_case["gold"]["thinking_move"]["answer"] == "weighing"
    assert esc_case["gold"]["thinking_move"]["probabilities"]["weighing"] == pytest.approx(0.82)
    assert esc_case["training_authorized"] is False
    assert esc_case["disagreement_score"] > 0.70

    # 当网关已判高复杂度 (>3) 时跳过升级采集
    skipped_high = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": diary["id"],
            "node": {"id": "n_hi", "kind": "issue", "label": "高复杂度节点", "origin": "body", "stage": "committed"},
            "diverge_mode": "diverge_drill",
            "raw_body": body,
            "gate_complexity": 4,
        },
    )
    assert skipped_high.status_code == 200
    assert skipped_high.json()["captured"] is False
    assert skipped_high.json()["skipped_reason"] == "already_high_complexity"

    # 2) wheel_noise_prune：校验 Unicode code point 半开区间 raw[start:end] == quote，错位必拒
    bad_slice = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": {
                "id": "n_body_1",
                "kind": "fact",
                "label": "测试双端口",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": start + 1, "end": end + 1, "quote": quote},
            },
            "raw_body": body,
            "body_retained": True,
        },
    )
    assert bad_slice.status_code == 422

    # 仅 origin == 'body' 可触发删废卡
    non_body_prune = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": {
                "id": "n_ai_1",
                "kind": "fact",
                "label": "发散卡片",
                "origin": "ai_diverged",
                "stage": "committed",
                "evidence": {"start": start, "end": end, "quote": quote},
            },
            "raw_body": body,
            "body_retained": True,
        },
    )
    assert non_body_prune.status_code == 422

    # 合法删废卡：正文 3 秒后仍保留
    good_prune = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": {
                "id": "n_body_1",
                "kind": "fact",
                "label": "测试双端口",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": start, "end": end, "quote": quote},
            },
            "raw_body": body,
            "body_retained": True,
            "gate_prediction": {"should_update": {"false": 0.10, "true": 0.90}},
        },
    )
    assert good_prune.status_code == 200, good_prune.text
    prune_case = good_prune.json()["cases"][0]
    assert prune_case["gold"]["should_update"] == {"answer": False, "probabilities": {"false": 0.90, "true": 0.10}}
    assert prune_case["disagreement_score"] == pytest.approx(0.80, abs=1e-4)

    # 3) sidecar_pin：产生 sidecar_rag (rel+tag) 与 thinking_gate (need_rag) 两条；重复同 dedup_key 幂等更新
    pin1 = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "sidecar_pin",
            "diary_id": diary["id"],
            "node_id": "n_issue_1",
            "ref_id": "item:hist-1",
            "ref_title": "三个月前本地模型选型笔记",
            "ref_snippet": "当时倾向于直接微调大参数主模型。",
            "relation": "similar_case",
            "predicted_relation": "similar_case",
            "query": body,
            "raw_body": body,
            "gate_prediction": {
                "rel": {"false": 0.08, "true": 0.92},
                "tag": {"similar_case": 0.85, "view_shift": 0.10, "archived_attempt": 0.05},
                "need_rag": {"false": 0.10, "true": 0.90},
            },
        },
    )
    assert pin1.status_code == 200, pin1.text
    assert pin1.json()["captured_count"] == 2
    by_wf = {c["workflow"]: c for c in pin1.json()["cases"]}
    assert by_wf["sidecar_rag"]["gold"]["tag"]["probabilities"]["similar_case"] == pytest.approx(0.88)
    assert by_wf["sidecar_rag"]["disagreement_score"] < 0.10  # 已对齐低纠偏
    assert by_wf["thinking_gate"]["gold"]["need_rag"] == {"answer": True, "probabilities": {"false": 0.06, "true": 0.94}}

    # 用户顺手把关系胶囊改选为 view_shift → 幂等更新同一 case_id，权重升至 0.92 且纠偏分飙升
    pin2 = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "sidecar_pin",
            "diary_id": diary["id"],
            "node_id": "n_issue_1",
            "ref_id": "item:hist-1",
            "ref_title": "三个月前本地模型选型笔记",
            "ref_snippet": "当时倾向于直接微调大参数主模型。",
            "relation": "view_shift",
            "predicted_relation": "similar_case",
            "query": body,
            "raw_body": body,
            "gate_prediction": {
                "rel": {"false": 0.08, "true": 0.92},
                "tag": {"similar_case": 0.85, "view_shift": 0.10, "archived_attempt": 0.05},
                "need_rag": {"false": 0.10, "true": 0.90},
            },
        },
    )
    assert pin2.status_code == 200
    by_wf2 = {c["workflow"]: c for c in pin2.json()["cases"]}
    assert by_wf2["sidecar_rag"]["case_id"] == by_wf["sidecar_rag"]["case_id"]
    assert by_wf2["sidecar_rag"]["case_version"] == 2
    assert by_wf2["sidecar_rag"]["gold"]["tag"] == {
        "answer": "view_shift",
        "probabilities": {"similar_case": 0.04, "view_shift": 0.92, "archived_attempt": 0.04},
    }
    assert by_wf2["sidecar_rag"]["disagreement_score"] == pytest.approx(0.82, abs=1e-4)

    # 4) sidecar_dismiss：仅生成 rel=false，不含伪 tag 题
    dismiss = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "sidecar_dismiss",
            "diary_id": diary["id"],
            "node_id": "n_issue_1",
            "ref_id": "item:noise-9",
            "ref_title": "无关历史条目",
            "ref_snippet": "只是字面碰巧都提到了双端口。",
            "query": body,
        },
    )
    assert dismiss.status_code == 200
    dismiss_case = dismiss.json()["cases"][0]
    assert list(dismiss_case["questions"].keys()) == ["rel"]
    assert dismiss_case["gold"]["rel"] == {"answer": False, "probabilities": {"false": 0.92, "true": 0.08}}
    assert dismiss_case["disagreement_score"] == pytest.approx(0.50)

    # 5) GET 列表严格按 disagreement_score DESC 排序并带三题型统计
    listed = auth_client.get("/api/thinking/routing-cases", params={"diary_id": diary["id"]})
    assert listed.status_code == 200
    data = listed.json()
    scores = [c["disagreement_score"] for c in data["cases"]]
    assert scores == sorted(scores, reverse=True)
    assert data["summary"]["question_types"]["choice"] >= 2
    assert data["summary"]["question_types"]["score"] >= 1
    assert data["summary"]["question_types"]["noul"] >= 4
    assert data["summary"]["authorized_count"] == 0


# ———————————————————— 5. 审核/授权分离、乐观锁、pin/rollback 钩子与撤回清除联动 ————————————————————


def test_review_auth_separation_cas_hooks_and_diary_withdraw_purge(auth_client: TestClient):
    db: Database = auth_client.app.state.db
    d1 = db.insert_diary("2026-12-16", "思考架构取舍：方案 A 增量卡片 vs 方案 B Mermaid 重绘。")
    d2 = db.insert_diary("2026-12-17", "准备永久清除测试日记。")

    # A) rollback 钩子：活跃与归档分支在同一 issue 下存在不同 option 且带 archive_note → 自动生成待审草案且不泄露 archive_note
    c1 = auth_client.post(
        "/api/thinking/checkpoints",
        json={
            "diary_id": d1["id"],
            "diary_body_snapshot": d1["content"],
            "graph": {
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "前端思考图谱渲染方案", "origin": "body", "stage": "committed"},
                    {"id": "n2", "kind": "option", "label": "流式增量卡片", "parent_id": "n1", "origin": "body", "stage": "committed"},
                    {"id": "n3", "kind": "pro", "label": "60fps 不闪烁", "parent_id": "n2", "origin": "body", "stage": "committed"},
                ],
                "edges": [],
            },
        },
    ).json()
    c2 = auth_client.post(
        "/api/thinking/checkpoints",
        json={
            "diary_id": d1["id"],
            "parent_ckpt_id": c1["ckpt_id"],
            "diary_body_snapshot": d1["content"] + " 尝试 Mermaid。",
            "graph": {
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "前端思考图谱渲染方案", "origin": "body", "stage": "committed"},
                    {"id": "n4", "kind": "option", "label": "全量 Mermaid 重绘", "parent_id": "n1", "origin": "body", "stage": "committed"},
                    {"id": "n5", "kind": "con", "label": "每次重绘闪屏", "parent_id": "n4", "origin": "body", "stage": "committed"},
                ],
                "edges": [],
            },
        },
    ).json()
    secret_archive_note = "SECRET_ARCHIVE_REASON_Mermaid太闪烁被我放弃"
    rb = auth_client.post(
        "/api/thinking/rollback",
        json={"diary_id": d1["id"], "target_ckpt_id": c1["ckpt_id"], "archive_note": secret_archive_note},
    )
    assert rb.status_code == 200

    # B) pin-reference 钩子自动暂存 sidecar_rag + thinking_gate 待审样本
    pin_res = auth_client.post(
        "/api/thinking/pin-reference",
        json={
            "ckpt_id": c1["ckpt_id"],
            "node_id": "n1",
            "predicted_relation": "similar_case",
            "reference": {
                "ref_id": "item:ui-1",
                "source_type": "dataset_item",
                "title": "画布动效经验",
                "snippet": "之前用 Mermaid 出现过明显闪烁。",
                "relation": "view_shift",
            },
        },
    )
    assert pin_res.status_code == 200

    listed = auth_client.get("/api/thinking/routing-cases", params={"diary_id": d1["id"]}).json()["cases"]
    ibis_case = next(c for c in listed if c["signal_kind"] == "ibis_option_weighing")
    pin_rag_case = next(c for c in listed if c["signal_kind"] == "sidecar_pin" and c["workflow"] == "sidecar_rag")
    assert secret_archive_note not in json.dumps(ibis_case["state"], ensure_ascii=False)
    assert ibis_case["training_authorized"] is False
    assert pin_rag_case["gold"]["tag"]["answer"] == "view_shift"
    assert pin_rag_case["gold"]["tag"]["probabilities"]["view_shift"] == pytest.approx(0.92)

    # C) 审核与训练授权物理分离 + 乐观锁
    # 未批准直接开训练授权 → 409
    r_unapproved_auth = auth_client.patch(
        f"/api/thinking/routing-cases/{ibis_case['case_id']}",
        json={"expected_case_version": ibis_case["case_version"], "training_authorized": True},
    )
    assert r_unapproved_auth.status_code == 409
    assert r_unapproved_auth.json()["detail"]["code"] == "needs_approval"

    # 批准但未开训练授权 → approved + training_authorized=False → 绝不进入导出
    r_approve_only = auth_client.patch(
        f"/api/thinking/routing-cases/{ibis_case['case_id']}",
        json={
            "expected_case_version": ibis_case["case_version"],
            "confidence_tier": "slight",
            "action": "approve",
        },
    )
    assert r_approve_only.status_code == 200
    approved_only = r_approve_only.json()
    assert approved_only["status"] == "approved"
    assert approved_only["training_authorized"] is False
    assert approved_only["gold"][GRAPH_CHOICE_QUESTION_ID]["probabilities"]["opt_n2"] == pytest.approx(0.70)

    exp_empty = auth_client.post("/api/thinking/routing-cases/export", json={}).json()
    assert exp_empty["case_count"] == 0

    # 过期版本号 → 409 case_version_conflict
    r_stale_ver = auth_client.patch(
        f"/api/thinking/routing-cases/{ibis_case['case_id']}",
        json={"expected_case_version": 1, "training_authorized": True},
    )
    assert r_stale_ver.status_code == 409
    assert r_stale_ver.json()["detail"]["code"] == "case_version_conflict"

    # 一键批量批准 + 独立训练授权开关
    all_ids = [c["case_id"] for c in listed]
    batch_res = auth_client.post(
        "/api/thinking/routing-cases/batch-review",
        json={"case_ids": all_ids, "action": "approve", "training_authorized": True},
    )
    assert batch_res.status_code == 200
    assert batch_res.json()["updated_count"] == len(all_ids)
    assert all(c["status"] == "approved" and c["training_authorized"] is True for c in batch_res.json()["cases"])

    exp_ready = auth_client.post("/api/thinking/routing-cases/export", json={}).json()
    assert exp_ready["case_count"] == len(all_ids)

    # D) 来源撤回（withdraw_diary）→ 所有关联路由案例自动变为 source_stale 且 training_authorized=False，退出导出且禁止再次批准
    diary_ver = auth_client.get(f"/api/diaries/{d1['id']}").json()["version"]
    withdraw_diary(db, d1["id"], expected_version=diary_ver, reason="隐私撤回")
    after_withdraw = auth_client.get("/api/thinking/routing-cases", params={"diary_id": d1["id"]}).json()["cases"]
    assert all(c["status"] == "source_stale" and c["training_authorized"] is False for c in after_withdraw)
    assert auth_client.post("/api/thinking/routing-cases/export", json={}).json()["case_count"] == 0

    re_approve = auth_client.patch(
        f"/api/thinking/routing-cases/{after_withdraw[0]['case_id']}",
        json={"expected_case_version": after_withdraw[0]["case_version"], "action": "approve", "training_authorized": True},
    )
    assert re_approve.status_code == 409
    assert re_approve.json()["detail"]["code"] == "source_changed"

    # E) 永久清除（purge_diary）→ 关联 thinking_routing_cases 级联彻底删除
    cap_d2 = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "sidecar_dismiss",
            "diary_id": d2["id"],
            "node_id": "n_tmp",
            "ref_id": "item:tmp",
            "ref_title": "临时参考",
            "ref_snippet": "仅用于清除测试",
            "query": d2["content"],
        },
    )
    assert cap_d2.status_code == 200
    assert len(auth_client.get("/api/thinking/routing-cases", params={"diary_id": d2["id"]}).json()["cases"]) == 1

    d2_ver = auth_client.get(f"/api/diaries/{d2['id']}").json()["version"]
    purge_diary(db, d2["id"], expected_version=d2_ver, confirm=True, content_only=False)
    assert auth_client.get("/api/thinking/routing-cases", params={"diary_id": d2["id"]}).json()["cases"] == []


# ———————————————————— 6. 双通道防泄漏合流导出 + prepare_pensieve_data::convert + 零跨区泄漏 ————————————————————


def test_merged_export_all_three_question_types_convert_and_group_split_zero_leakage(auth_client: TestClient):
    db: Database = auth_client.app.state.db
    created_diary_ids: list[str] = []

    for i in range(12):
        date_str = f"2026-11-{i + 1:02d}"
        body = f"第 {i + 1} 篇真实思考日记：评估组件 {i + 1} 在 12GB 显存下采用缓存方案还是流式分块方案。"
        diary = db.insert_diary(date_str, body)
        did = diary["id"]
        created_diary_ids.append(did)

        # 原生 JudgmentCase（personal_choice）
        _seed_approved_judgment_case(db, did, case_suffix=f"d{i + 1}", training=(i < 11))

        # 通道 A：graph_choice (choice)
        r_a = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "ibis_option_weighing",
                "diary_id": did,
                "issue_node_id": f"iss_{i}",
                "selected_option_id": f"opt_cache_{i}",
                "options": [
                    {"option_id": f"opt_cache_{i}", "text": f"缓存方案 {i + 1}", "pros_summary": ["快"]},
                    {"option_id": f"opt_chunk_{i}", "text": f"分块方案 {i + 1}", "cons_summary": ["复杂"]},
                ],
                "goal": f"组件 {i + 1} 显存优化",
                "constraints": ["12GB 显存"],
                "confidence_tier": "clear",
            },
        )
        assert r_a.status_code == 200

        # 通道 B：wheel_diverge_escalation (score + choice)
        r_b1 = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "wheel_diverge_escalation",
                "diary_id": did,
                "node": {"id": f"iss_{i}", "kind": "issue", "label": f"组件 {i + 1} 显存优化", "origin": "body", "stage": "committed"},
                "diverge_mode": "diverge_challenge" if i % 2 == 0 else "diverge_drill",
                "raw_body": body,
                "gate_complexity": 2,
            },
        )
        assert r_b1.status_code == 200

        # 通道 B：sidecar_pin (sidecar_rag: noul + choice; thinking_gate: noul)
        r_b2 = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "sidecar_pin",
                "diary_id": did,
                "node_id": f"iss_{i}",
                "ref_id": f"item:r{i}",
                "ref_title": f"历史笔记 {i + 1}",
                "ref_snippet": f"历史关于组件 {i + 1} 的延迟优化记录。",
                "relation": "view_shift" if i % 3 == 0 else "similar_case",
                "predicted_relation": "similar_case",
                "query": body,
                "raw_body": body,
            },
        )
        assert r_b2.status_code == 200

        # 仅前 11 篇批准并授权训练；第 12 篇保持未授权作为负控
        if i < 11:
            ids = [
                c["case_id"]
                for c in auth_client.get("/api/thinking/routing-cases", params={"diary_id": did}).json()["cases"]
            ]
            assert (
                auth_client.post(
                    "/api/thinking/routing-cases/batch-review",
                    json={"case_ids": ids, "action": "approve", "training_authorized": True},
                ).status_code
                == 200
            )

    # 额外插入一条跨组重复 state 的已授权路由案例，验证合流导出自动去重不泄漏
    dup_diary = db.insert_diary("2026-11-28", "跨组重复状态去重测试日记。")
    dup_body = "完全一致的旁路检索查询文本用于去重测试。"
    for target_did in (created_diary_ids[0], dup_diary["id"]):
        cap_dup = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "sidecar_dismiss",
                "diary_id": target_did,
                "node_id": "n_dup",
                "ref_id": "item:same-ref",
                "ref_title": "相同参考",
                "ref_snippet": "相同摘要",
                "query": dup_body,
            },
        )
        assert cap_dup.status_code == 200
        cid = cap_dup.json()["cases"][0]["case_id"]
        assert (
            auth_client.post(
                "/api/thinking/routing-cases/batch-review",
                json={"case_ids": [cid], "action": "approve", "training_authorized": True},
            ).status_code
            == 200
        )

    # 1) JSON 格式合流导出校验
    res_json = auth_client.post("/api/thinking/routing-cases/export", json={"response_format": "json"})
    assert res_json.status_code == 200, res_json.text
    payload = res_json.json()
    manifest = payload["manifest"]
    assert manifest["recipe_version"] == "routing-merged-export/1"
    assert manifest["small_sample_mode"] is False  # 11 个独立日记组 >= 10
    assert manifest["sources"]["judgment_cases"] == 11
    assert manifest["sources"]["routing_cases"] == 11 * 4 + 1  # 第 2 条跨组重复 state 被去重
    assert set(manifest["workflows"].keys()) == {"personal_choice", "graph_choice", "thinking_gate", "sidecar_rag"}
    assert manifest["question_types"]["choice"] > 0
    assert manifest["question_types"]["score"] > 0
    assert manifest["question_types"]["noul"] > 0
    assert any("duplicate_state_across_groups" in e["reasons"] for e in manifest["exclusions"])
    assert f"diary-{created_diary_ids[11]}" not in manifest["groups"]

    # 2) ZIP 格式与 JSONL 格式导出校验
    res_zip = auth_client.post("/api/thinking/routing-cases/export", json={"response_format": "zip"})
    assert res_zip.status_code == 200
    assert res_zip.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(res_zip.content)) as zf:
        assert set(zf.namelist()) == {"agentjev_cases.jsonl", "manifest.json"}
        zip_jsonl = zf.read("agentjev_cases.jsonl").decode("utf-8")
        zip_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert zip_jsonl == payload["cases_jsonl"]
        assert hashlib.sha256(zip_jsonl.encode("utf-8")).hexdigest() == zip_manifest["cases_sha256"]

    res_jsonl = auth_client.post("/api/thinking/routing-cases/export", json={"response_format": "jsonl"})
    assert res_jsonl.status_code == 200
    assert res_jsonl.text == payload["cases_jsonl"]

    # 3) 每一行 100% 通过 tools/prepare_pensieve_data.py::convert() 与按组切分零跨区泄漏
    rows = [json.loads(line) for line in payload["cases_jsonl"].splitlines() if line.strip()]
    assert len(rows) == payload["case_count"]

    # 同源验证：同一 diary_id 的 personal_choice 与 graph_choice/thinking_gate/sidecar_rag 共享同一 group_id
    for did in created_diary_ids[:11]:
        gid = f"diary-{did}"
        workflows_for_diary = {r["workflow"] for r in rows if r["group_id"] == gid}
        assert workflows_for_diary == {"personal_choice", "graph_choice", "thinking_gate", "sidecar_rag"}

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        req, items = prepare_convert(row, _fake_jev_prepare)
        assert req["id"] == row["id"]
        assert len(items) >= 1
        for item in items:
            assert sum(item["target"]) == pytest.approx(1.0, abs=1e-6)
            assert min(item["target"]) >= 0.0
        groups.setdefault(row["group_id"], []).append(row)

    # 与 tools/prepare_pensieve_data.py 完全一致的按组切分防泄漏验证
    seed = "20260921"
    group_keys = sorted(groups, key=lambda g: hashlib.sha256((seed + ":" + g).encode()).hexdigest())
    total = len(rows)
    side_target = max(1, round(0.10 * total))
    splits: dict[str, list[dict[str, Any]]] = {"train": [], "dev": [], "calibration": [], "test": []}
    counts = {k: 0 for k in splits}
    for g in group_keys:
        if counts["train"] < total * 0.70:
            target = "train"
        elif counts["dev"] < side_target:
            target = "dev"
        elif counts["calibration"] < side_target:
            target = "calibration"
        else:
            target = "test"
        splits[target].extend(groups[g])
        counts[target] += len(groups[g])

    seen_ids: set[str] = set()
    seen_groups: set[str] = set()
    seen_states: set[str] = set()
    for split_name, split_rows in splits.items():
        if not split_rows:
            continue
        ids = {r["id"] for r in split_rows}
        grps = {r["group_id"] for r in split_rows}
        states = {
            hashlib.sha256(json.dumps(json.loads(r["state"]), sort_keys=True).encode()).hexdigest()
            for r in split_rows
        }
        assert not (seen_ids & ids), f"{split_name} 存在跨区重复 id"
        assert not (seen_groups & grps), f"{split_name} 存在跨区同源 group_id 泄漏"
        assert not (seen_states & states), f"{split_name} 存在跨区 state 泄漏"
        seen_ids |= ids
        seen_groups |= grps
        seen_states |= states


# ———————————————————— 7. 删废卡防误训机制（30s 自抵消 + 弱模型标记 + 批量防呆二选一） ————————————————————


def test_generator_model_sanitization_and_tier_classification():
    # 严禁将本机路径写入 SQLite/备份：自动剥离只保留模型短名
    assert sanitize_generator_model("/mnt/d/models/Qwen3-4B-FP8") == "Qwen3-4B-FP8"
    assert sanitize_generator_model(r"C:\models\Qwen4-35B-A3B") == "Qwen4-35B-A3B"
    assert sanitize_generator_model("Qwen/Qwen3-4B-FP8") == "Qwen/Qwen3-4B-FP8"
    assert sanitize_generator_model("   ") is None

    # MoE 35B-A3B 按总参 35B 判 strong，不会被 A3B 误判为 weak
    assert classify_generator_tier("Qwen4-35B-A3B") == "strong"
    assert classify_generator_tier("DaisyRose-27B-AWQ") == "strong"
    assert classify_generator_tier("Qwen/Qwen3-4B-FP8") == "weak"
    assert classify_generator_tier("Qwen/Qwen3-0.6B") == "weak"
    assert classify_generator_tier("mock") == "weak"
    assert classify_generator_tier(None) == "unknown"


def test_noise_prune_anti_poisoning_30s_retraction_and_drawer_disambiguation(auth_client: TestClient):
    from datetime import datetime, timedelta, timezone

    db: Database = auth_client.app.state.db
    body = "方案 A 采用本地 4B 试跑，但是模型提炼把关键约束漏掉了；另外还要确认日志留存策略。"
    diary = db.insert_diary("2026-12-16", body)
    quote_1 = "方案 A 采用本地 4B 试跑，但是模型提炼把关键约束漏掉了"
    s1 = body.index(quote_1)
    e1 = s1 + len(quote_1)
    quote_2 = "另外还要确认日志留存策略"
    s2 = body.index(quote_2)
    e2 = s2 + len(quote_2)

    graph_payload = {
        "nodes": [
            {"id": "iss_arch", "kind": "issue", "label": "本地模型联调与约束", "origin": "body", "stage": "committed"},
            {
                "id": "n_bad_4b",
                "kind": "fact",
                "label": "4B 写歪的废卡",
                "parent_id": "iss_arch",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": s1, "end": e1, "quote": quote_1},
            },
            {
                "id": "n_noise_2",
                "kind": "fact",
                "label": "顺嘴一提的过渡句",
                "parent_id": "iss_log",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": s2, "end": e2, "quote": quote_2},
            },
            {"id": "iss_log", "kind": "issue", "label": "日志留存", "origin": "body", "stage": "committed"},
        ],
        "edges": [],
    }

    # 1) 删掉弱模型（4B）写差的卡片：记录脱敏模型名与 weak 档位，且默认不参与一键全选
    cap1 = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": graph_payload["nodes"][1],
            "raw_body": body,
            "body_retained": True,
            "graph": graph_payload,
            "generator_model": "/mnt/d/local-models/Qwen3-4B-FP8",
        },
    )
    assert cap1.status_code == 200, cap1.text
    prune_1 = cap1.json()["cases"][0]
    assert prune_1["generator_model"] == "Qwen3-4B-FP8"
    assert prune_1["generator_tier"] == "weak"
    assert prune_1["default_batch_selected"] is False
    assert prune_1["review_mode"] == "prune_disambiguate"
    assert prune_1["context_meta"]["issue_node_id"] == "iss_arch"

    # 2) 30 秒内对同一议题手动新建/修改同级卡 → 经 retract-prune 自动撤销刚暂存的删废卡草稿
    retract_res = auth_client.post(
        "/api/thinking/routing-cases/retract-prune",
        json={
            "diary_id": diary["id"],
            "trigger_action": "sibling_edit",
            "issue_node_id": "iss_arch",
            "window_seconds": 30,
        },
    )
    assert retract_res.status_code == 200, retract_res.text
    assert retract_res.json()["retracted"] is True
    assert retract_res.json()["retracted_case_ids"] == [prune_1["case_id"]]
    retracted_item = retract_res.json()["cases"][0]
    assert retracted_item["status"] == "revoked"
    assert retracted_item["training_authorized"] is False
    assert retracted_item["retract_reason"] == "auto_retracted_rewrite"

    # 3) 再捕获一条删废卡（35B 生成），验证超过 30 秒窗口不会被误撤销
    cap2 = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": graph_payload["nodes"][2],
            "raw_body": body,
            "body_retained": True,
            "graph": graph_payload,
            "generator_model": "Qwen4-35B-A3B",
        },
    )
    assert cap2.status_code == 200
    prune_2 = cap2.json()["cases"][0]
    assert prune_2["generator_model"] == "Qwen4-35B-A3B"
    assert prune_2["generator_tier"] == "strong"

    future_ts = (datetime.now(timezone.utc) + timedelta(seconds=45)).isoformat()
    out_of_window = retract_recent_noise_prune_cases(
        db,
        diary_id=diary["id"],
        trigger_action="regenerate",
        issue_node_id="iss_log",
        window_seconds=30,
        now_override=future_ts,
    )
    assert out_of_window["retracted"] is False

    # 4) 批量防呆：常规样本与删废卡混在一起走默认一键批量批准 → 409 拦截且整体原子回滚
    normal_cap = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "sidecar_dismiss",
            "diary_id": diary["id"],
            "node_id": "iss_log",
            "ref_id": "item:unrelated",
            "ref_title": "无关记录",
            "ref_snippet": "无关内容",
            "query": body,
        },
    )
    assert normal_cap.status_code == 200
    normal_case = normal_cap.json()["cases"][0]
    assert normal_case["default_batch_selected"] is True
    assert normal_case["review_mode"] == "standard"

    blocked_batch = auth_client.post(
        "/api/thinking/routing-cases/batch-review",
        json={
            "case_ids": [normal_case["case_id"], prune_2["case_id"]],
            "action": "approve",
            "training_authorized": True,
        },
    )
    assert blocked_batch.status_code == 409
    assert blocked_batch.json()["detail"]["code"] == "noise_prune_requires_explicit_confirm"
    # 原子回滚确认：normal_case 未被误改
    still_pending = auth_client.get("/api/thinking/routing-cases", params={"diary_id": diary["id"], "status": "needs_review"}).json()
    assert {c["case_id"] for c in still_pending["cases"]} == {normal_case["case_id"], prune_2["case_id"]}
    assert still_pending["summary"]["noise_prune_pending_count"] == 1

    # 5) 抽屉显式二选一：「只是模型写差了（忽略）」直接驳回并禁止误批准；「确实不用出卡（采纳）」才允许入训
    bad_combo = auth_client.patch(
        f"/api/thinking/routing-cases/{prune_2['case_id']}",
        json={
            "expected_case_version": prune_2["case_version"],
            "prune_resolution": "bad_model_output",
            "action": "approve",
            "training_authorized": True,
        },
    )
    assert bad_combo.status_code == 422

    mark_bad = auth_client.patch(
        f"/api/thinking/routing-cases/{prune_2['case_id']}",
        json={
            "expected_case_version": prune_2["case_version"],
            "prune_resolution": "bad_model_output",
        },
    )
    assert mark_bad.status_code == 200
    assert mark_bad.json()["status"] == "rejected"
    assert mark_bad.json()["training_authorized"] is False
    assert mark_bad.json()["prune_resolution"] == "bad_model_output"
    assert mark_bad.json()["retract_reason"] == "bad_model_output"

    # 若用户另删一条并明确点选「确实不用出卡（采纳）」+ 开启训练授权，才进入导出
    confirm_no_card = auth_client.patch(
        f"/api/thinking/routing-cases/{prune_2['case_id']}",
        json={
            "expected_case_version": mark_bad.json()["case_version"],
            "prune_resolution": "confirm_no_card",
            "training_authorized": True,
        },
    )
    assert confirm_no_card.status_code == 200
    assert confirm_no_card.json()["status"] == "approved"
    assert confirm_no_card.json()["training_authorized"] is True
    assert confirm_no_card.json()["prune_resolution"] == "confirm_no_card"
    assert auth_client.post("/api/thinking/routing-cases/export", json={}).json()["case_count"] == 1

    # 6) 自动后端钩子：再次捕获删废卡后，30s 内对同议题触发轮盘发散 → 自动撤销刚暂存的删废卡
    recap = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": graph_payload["nodes"][1],
            "raw_body": body,
            "body_retained": True,
            "graph": graph_payload,
            "generator_model": "Qwen3-4B-FP8",
        },
    )
    assert recap.status_code == 200
    recap_id = recap.json()["cases"][0]["case_id"]
    diverge_cap = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": diary["id"],
            "node": graph_payload["nodes"][0],
            "diverge_mode": "diverge_challenge",
            "raw_body": body,
            "graph": graph_payload,
            "gate_complexity": 2,
        },
    )
    assert diverge_cap.status_code == 200
    assert recap_id in diverge_cap.json()["retracted_prune_ids"]

    # 7) 采纳候选节点（/api/thinking/nodes/adopt）也会自动抵消 30s 内同议题删废卡草稿
    recap_adopt = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "wheel_noise_prune",
            "diary_id": diary["id"],
            "node": graph_payload["nodes"][1],
            "raw_body": body,
            "body_retained": True,
            "graph": graph_payload,
            "generator_model": "Qwen3-4B-FP8",
        },
    )
    assert recap_adopt.status_code == 200
    recap_adopt_id = recap_adopt.json()["cases"][0]["case_id"]
    adopt_res = auth_client.post(
        "/api/thinking/nodes/adopt",
        json={
            "diary_id": diary["id"],
            "focus_node_id": "iss_arch",
            "diary_body_snapshot": body,
            "graph": {
                "nodes": [
                    *graph_payload["nodes"][:1],
                    {
                        "id": "n_fixed_card",
                        "kind": "fact",
                        "label": "人工修正后的关键约束",
                        "parent_id": "iss_arch",
                        "origin": "ai_diverged",
                        "stage": "candidate",
                    },
                ],
                "edges": [],
            },
            "adopt_node_ids": ["n_fixed_card"],
        },
    )
    assert adopt_res.status_code == 200, adopt_res.text
    after_adopt = auth_client.get("/api/thinking/routing-cases", params={"diary_id": diary["id"], "status": "revoked"}).json()
    assert any(c["case_id"] == recap_adopt_id and c["retract_reason"] == "auto_retracted_rewrite" for c in after_adopt["cases"])


def test_fallback_gate_prediction_uses_default_disagreement_score():
    """纯云端或启发式兜底（fallback=True）产生的常量 gate_prediction 不计算虚假纠偏分，默认回归 0.50。"""
    from server.routing_dataset import DEFAULT_DISAGREEMENT_SCORE, compute_disagreement_score

    questions = {
        "complexity": {
            "type": "score",
            "instructions": "评估复杂度",
            "criteria": ["1", "2", "3", "4", "5"],
        }
    }
    gold = {
        "complexity": {
            "answer": 4,
            "probabilities": {"0": 0.02, "1": 0.05, "2": 0.13, "3": 0.32, "4": 0.48},
        }
    }
    real_score = compute_disagreement_score(
        questions,
        gold,
        {"complexity": 1, "label_mass": 0.96, "fallback": False},
    )
    fallback_score = compute_disagreement_score(
        questions,
        gold,
        {"complexity": 1, "label_mass": 0.96, "fallback": True},
    )
    assert real_score > 0.85
    assert fallback_score == DEFAULT_DISAGREEMENT_SCORE


def test_ibis_capture_probes_30001_mirror_prediction_with_isomorphic_payload_and_offline_fallback(
    auth_client: TestClient,
):
    """拍板锁定后向 :30001/v1/decisions 发送与微调回放逐字同构的 choice 请求，返回镜像对照并重算真实纠偏分；断网时平滑降级。"""
    from server.routing_dataset import DEFAULT_DISAGREEMENT_SCORE, GRAPH_CHOICE_INSTRUCTIONS
    from server.thinking_graph import ThinkingEngineBundle

    db: Database = auth_client.app.state.db
    diary = db.insert_diary("2026-12-25", "评估本地判断模型迭代方案：混训 0.6B 还是直接改 35B 主模型。")

    # 1) 默认本地 :30001 未启动时平滑降级：available=False，disagreement_score 保持 0.50，绝不抛错
    offline_res = auth_client.post(
        "/api/thinking/routing-cases/capture",
        json={
            "signal_kind": "ibis_option_weighing",
            "diary_id": diary["id"],
            "issue_node_id": "iss_offline",
            "selected_option_id": "opt_b",
            "options": [
                {"option_id": "opt_a", "text": "方案 A：仅靠提示词约束", "pros_summary": ["零训练"]},
                {"option_id": "opt_b", "text": "方案 B：微调 0.6B 决策小模型", "pros_summary": ["内化个人习惯"]},
            ],
            "goal": "个人思维判断模型路线",
            "confidence_tier": "decisive",
            "gate_prediction": {"should_update": True, "complexity": 2, "fallback": True},
        },
    )
    assert offline_res.status_code == 200, offline_res.text
    offline_body = offline_res.json()
    assert offline_body["mirror_prediction"]["available"] is False
    assert offline_body["mirror_prediction"]["source"] == "unavailable"
    assert offline_body["cases"][0]["disagreement_score"] == DEFAULT_DISAGREEMENT_SCORE
    assert offline_body["cases"][0]["training_authorized"] is False

    # 2) 注入模拟 :30001 /v1/decisions 传输层：验证请求体与 finetune_decision_gateway 回放逐字同构，且反转选择算出高纠偏分
    captured_requests: list[dict[str, Any]] = []

    async def _mock_decisions_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/decisions"
        payload = json.loads(request.content.decode("utf-8"))
        captured_requests.append(payload)
        return httpx.Response(
            200,
            json={
                "answers": {
                    GRAPH_CHOICE_QUESTION_ID: {
                        "choice": "opt_a",
                        "probabilities": {"opt_a": 0.76, "opt_b": 0.24},
                        "label_mass": 0.94,
                    }
                }
            },
        )

    gate_client = DecisionGateClient(
        base_url="http://127.0.0.1:30001",
        model="Qwen/Qwen3-0.6B",
        transport=httpx.MockTransport(_mock_decisions_handler),
        enabled=True,
    )
    prev_engine = getattr(auth_client.app.state, "thinking_engine", None)
    auth_client.app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=gate_client,
        stream_client=getattr(prev_engine, "stream_client", gate_client),
        deep_stream_client=None,
    )
    try:
        online_res = auth_client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "ibis_option_weighing",
                "diary_id": diary["id"],
                "issue_node_id": "iss_online",
                "selected_option_id": "opt_b",
                "options": [
                    {"option_id": "opt_a", "text": "方案 A：仅靠提示词约束", "pros_summary": ["零训练"]},
                    {"option_id": "opt_b", "text": "方案 B：微调 0.6B 决策小模型", "pros_summary": ["内化个人习惯"]},
                ],
                "goal": "个人思维判断模型路线",
                "constraints": ["离线可运行"],
                "confidence_tier": "decisive",
                "gate_prediction": {"should_update": True, "complexity": 2, "fallback": True},
            },
        )
        assert online_res.status_code == 200, online_res.text
        online_body = online_res.json()
        assert len(captured_requests) == 1
        sent = captured_requests[0]
        saved_case = online_body["cases"][0]
        expected_canonical_state = json.dumps(
            saved_case["state"],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )[:800]
        assert sent["input"] == expected_canonical_state
        assert sent["questions"] == [
            {
                "id": GRAPH_CHOICE_QUESTION_ID,
                "type": "choice",
                "question": GRAPH_CHOICE_INSTRUCTIONS,
                "options": [
                    {"name": "opt_a", "description": "方案 A：仅靠提示词约束"},
                    {"name": "opt_b", "description": "方案 B：微调 0.6B 决策小模型"},
                ],
            }
        ]

        mirror = online_body["mirror_prediction"]
        assert mirror["available"] is True
        assert mirror["source"] == "sglang_decisions"
        assert mirror["predicted_option_id"] == "opt_a"
        assert mirror["predicted_prob"] == pytest.approx(0.76)
        assert mirror["selected_option_id"] == "opt_b"
        assert mirror["aligned"] is False
        # 用户果断选 opt_b (0.95) 而 0.6B 预判 opt_a (0.76) -> L1/2 = |0.05 - 0.76| = 0.71
        assert saved_case["disagreement_score"] == pytest.approx(0.71, abs=1e-3)
        assert mirror["disagreement_score"] == pytest.approx(0.71, abs=1e-3)
        assert saved_case["training_authorized"] is False
    finally:
        if prev_engine is not None:
            auth_client.app.state.thinking_engine = prev_engine
        else:
            delattr(auth_client.app.state, "thinking_engine")


