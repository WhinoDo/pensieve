"""迭代十六（Iteration 16）：双通道合流导出批量预载（消除 3J+4 写锁查询风暴）、
网关状态标量水位缓存、summary_only 挂载快路径、来源溯源路由与已确认样本批量训练授权治理测试。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.dataset_service import withdraw_diary
from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.judgments.review import answer_case, review_case
from server.judgments.schema import AnswerRequest, ReviewRequest
from server.main import create_app
from server.routing_dataset import (
    build_ibis_option_weighing_record,
    build_sidecar_pin_records,
    build_wheel_diverge_escalation_record,
    export_merged_agentjev_cases,
    summarize_authorized_merged_cases,
    update_routing_case,
    upsert_routing_case,
)
from server.thinking_graph import create_thinking_board


@pytest.fixture()
def auth_client(tmp_path):
    app = create_app(db_path=tmp_path / "iter16.db", auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        yield client


def _seed_approved_judgment_case(
    db: Database,
    diary_id: str,
    *,
    case_suffix: str,
    training: bool = True,
) -> dict[str, Any]:
    raw = f"日记 {case_suffix}：今晚在写架构方案和散步恢复精力之间权衡，最后决定先收口核心草案。"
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
            "energy": "专注",
            "goal": f"完成迭代 {case_suffix}",
            "constraints": ["22:30 前收工"],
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


def test_merged_export_eliminates_n_plus_one_queries_and_watermark_cache_invalidates_accurately(
    auth_client: TestClient,
):
    db: Database = auth_client.app.state.db
    diaries = [
        db.insert_diary(f"2026-11-{day:02d}", f"第 {day} 天思考：对比本地 0.6B 网关与远程大模型推理成本。")
        for day in range(1, 26)
    ]
    for idx, diary in enumerate(diaries):
        _seed_approved_judgment_case(db, diary["id"], case_suffix=f"j{idx:03d}", training=True)
        rec = build_ibis_option_weighing_record(
            diary_id=diary["id"],
            issue_node_id=f"issue_{idx}",
            selected_option_id="opt_local",
            options=[
                {"option_id": "opt_local", "text": f"本地 0.6B 网关 #{idx}", "pros_summary": ["亚毫秒预判"]},
                {"option_id": "opt_cloud", "text": f"远程大模型网关 #{idx}", "cons_summary": ["外网依赖"]},
            ],
            goal=f"选定第 {idx} 组决策架构",
            constraints=["离线可用"],
            confidence_tier="clear",
        )
        saved = upsert_routing_case(db, rec)
        update_routing_case(
            db,
            saved["case_id"],
            expected_case_version=saved["case_version"],
            action="approve",
            training_authorized=(idx % 2 == 0),
        )

    # 统计完整合流导出的 SQLite 语句数：25 条 JudgmentCase + 25 条 RoutingCase 仅触发固定常数条查询（<= 8 条，远低于旧版 3*25+4=79 条）
    sql_statements: list[str] = []
    db._conn.set_trace_callback(sql_statements.append)
    try:
        exported = export_merged_agentjev_cases(db)
    finally:
        db._conn.set_trace_callback(None)

    select_queries = [s for s in sql_statements if s.lstrip().upper().startswith(("SELECT", "WITH"))]
    assert len(select_queries) <= 6, f"Expected constant bulk queries, got {len(select_queries)}: {select_queries}"
    assert exported["case_count"] == 25 + 13
    assert exported["manifest"]["sources"] == {"judgment_cases": 25, "routing_cases": 13}

    # 首次预热 summarize_authorized_merged_cases，二次调用应仅触发 1 条标量水位查询
    first_sum = summarize_authorized_merged_cases(db)
    assert first_sum["total_cases"] == 38

    warm_statements: list[str] = []
    db._conn.set_trace_callback(warm_statements.append)
    try:
        second_sum = summarize_authorized_merged_cases(db)
    finally:
        db._conn.set_trace_callback(None)
    warm_selects = [s for s in warm_statements if s.lstrip().upper().startswith("SELECT")]
    assert len(warm_selects) == 1
    assert second_sum == first_sum

    # 撤回一篇来源日记后，标量水位自动变化并立即剔除该日记名下的原生判断与图谱路由样本
    latest_d0 = db.get_diary(diaries[0]["id"])
    assert latest_d0 is not None
    withdraw_diary(db, diaries[0]["id"], expected_version=int(latest_d0["version"]))
    after_withdraw = summarize_authorized_merged_cases(db)
    assert after_withdraw["total_cases"] == 36
    assert after_withdraw["sources"] == {"judgment_cases": 24, "routing_cases": 12}


def test_summary_only_source_provenance_and_batch_training_authorization(auth_client: TestClient):
    db: Database = auth_client.app.state.db
    board = create_thinking_board(
        db,
        title="SGLang 认知网关调优复盘",
        body="评估前缀树缓存命中率与旁路 RAG 关系纠偏。",
    )
    diary = db.insert_diary("2026-12-20", "日记正文：记录一次多方案权衡。")

    esc_rec = build_wheel_diverge_escalation_record(
        diary_id=board["board_id"],
        node={"id": "node_radix_1", "kind": "issue", "label": "前缀对齐边界", "origin": "body", "stage": "committed"},
        diverge_mode="diverge_challenge",
        raw_body=board["body"],
        gate_complexity=2,
    )
    assert esc_rec is not None
    c_board = upsert_routing_case(db, esc_rec)

    pin_recs = build_sidecar_pin_records(
        diary_id=diary["id"],
        node_id="node_d_1",
        ref_id="item:hist-9",
        ref_title="历史网关笔记",
        ref_snippet="坚持离线回退优先。",
        relation="view_shift",
        predicted_relation="similar_case",
        query=diary["content"],
        raw_body=diary["content"],
    )
    c_pin_list = [upsert_routing_case(db, r) for r in pin_recs]

    # 1) summary_only=true 仅返回聚合统计，cases 为空列表
    res_light = auth_client.get("/api/thinking/routing-cases", params={"summary_only": "true"})
    assert res_light.status_code == 200
    body_light = res_light.json()
    assert body_light["cases"] == []
    assert body_light["summary"]["total"] == 1 + len(c_pin_list)

    # 2) 完整列表返回精确的 source_title 与 source_route
    res_full = auth_client.get("/api/thinking/routing-cases")
    assert res_full.status_code == 200
    by_id = {c["case_id"]: c for c in res_full.json()["cases"]}
    assert by_id[c_board["case_id"]]["source_title"] == "画板《SGLang 认知网关调优复盘》"
    assert by_id[c_board["case_id"]]["source_route"] == f"/write?board={board['board_id']}&focus_node=node_radix_1"
    assert by_id[c_pin_list[0]["case_id"]]["source_title"] == "日记 2026-12-20"
    assert by_id[c_pin_list[0]["case_id"]]["source_route"] == "/write?date=2026-12-20&focus_node=node_d_1"

    # 3) 未批准样本直接调 authorize_training 必须返回 409 needs_approval
    unapproved_auth = auth_client.post(
        "/api/thinking/routing-cases/batch-review",
        json={"case_ids": [c_board["case_id"]], "action": "authorize_training"},
    )
    assert unapproved_auth.status_code == 409
    assert unapproved_auth.json()["detail"]["code"] == "needs_approval"

    # 额外补充 20 条样本以证明批量操作 SELECT 查询数为 O(1) 常数条（不随样本数线性增长）
    extra_ids: list[str] = []
    for k in range(20):
        extra_rec = build_wheel_diverge_escalation_record(
            diary_id=board["board_id"],
            node={"id": f"node_extra_{k}", "kind": "issue", "label": f"扩展议题 #{k}", "origin": "body", "stage": "committed"},
            diverge_mode="diverge_drill",
            raw_body=board["body"],
            gate_complexity=2,
        )
        assert extra_rec is not None
        extra_ids.append(upsert_routing_case(db, extra_rec)["case_id"])

    # 4) 先批量批准（不开启训练授权），再一键批量 authorize_training，最后批量 revoke_training（保留 approved 状态）
    all_ids = [c_board["case_id"], *(c["case_id"] for c in c_pin_list), *extra_ids]
    r_approve = auth_client.post(
        "/api/thinking/routing-cases/batch-review",
        json={"case_ids": all_ids, "action": "approve", "training_authorized": False},
    )
    assert r_approve.status_code == 200
    assert all(c["status"] == "approved" and not c["training_authorized"] for c in r_approve.json()["cases"])

    sql_batch: list[str] = []
    db._conn.set_trace_callback(sql_batch.append)
    try:
        r_auth = auth_client.post(
            "/api/thinking/routing-cases/batch-review",
            json={"case_ids": all_ids, "action": "authorize_training"},
        )
    finally:
        db._conn.set_trace_callback(None)
    assert r_auth.status_code == 200
    assert all(c["status"] == "approved" and c["training_authorized"] for c in r_auth.json()["cases"])
    # 23 条样本批量更新仅执行 <= 3 条 SELECT（会话校验 + 单次批量预载 + 单次批量回读，消除旧版 3*23=69 条逐行 SELECT）
    select_cnt = sum(1 for s in sql_batch if s.lstrip().upper().startswith("SELECT"))
    assert select_cnt <= 3, f"Expected <= 3 SELECTs for 23-case batch, got {select_cnt}: {sql_batch}"

    r_unauth = auth_client.post(
        "/api/thinking/routing-cases/batch-review",
        json={"case_ids": all_ids, "action": "revoke_training"},
    )
    assert r_unauth.status_code == 200
    assert all(c["status"] == "approved" and not c["training_authorized"] for c in r_unauth.json()["cases"])
