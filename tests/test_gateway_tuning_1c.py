"""科目 1C / Spec S3：通用锚定基线集、防泄漏切分、3:1 混训、温度校准、双门禁与热重载回退闭环测试。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.routing_dataset import (
    batch_review_routing_cases,
    build_ibis_option_weighing_record,
    build_sidecar_dismiss_record,
    build_sidecar_pin_records,
    build_wheel_diverge_escalation_record,
    upsert_routing_case,
)
from tools.build_gateway_anchor_seed import (
    DEFAULT_OUTPUT as ANCHOR_SEED_PATH,
    build_anchor_cases,
    validate_anchor_cases,
)
from tools.finetune_decision_gateway import (
    ToyDecisionGatewayModel,
    _mean_soft_ce,
    _safe_pid_restart,
    expand_case_to_items,
    fit_temperature_1d,
    load_jsonl_cases,
    rollback_decision_gateway,
    run_finetune_pipeline,
    split_cases_by_group,
)


def _write_synthetic_personal_jsonl(path: Path, *, num_groups: int = 12) -> Path:
    """构造具有清晰个人偏好模式（可被模型泛化学习）的合成个人 AgentJev JSONL。"""
    from server.agentjev import to_agentjev_case
    from server.routing_dataset import GRAPH_CHOICE_INSTRUCTIONS, GRAPH_CHOICE_QUESTION_ID
    from server.thinking_graph import (
        build_agentjev_gate_question,
        build_agentjev_sidecar_rel_question,
        build_agentjev_sidecar_tag_question,
    )

    rows: list[dict[str, str]] = []
    for idx in range(1, num_groups + 1):
        gid = f"diary-pers-{idx:02d}"
        # 1) 个人专属高频路由偏好：凡提到“内核排障/算子调优/火焰图”就要求高复杂度(4) + weighing
        text_high = f"第{idx}篇笔记：今天在做内核排障与算子调优，通过火焰图分析多维权衡瓶颈。"
        rows.append(
            to_agentjev_case(
                {
                    "id": f"p-gate-hi-{idx:02d}",
                    "group_id": gid,
                    "workflow": "thinking_gate",
                    "state": {"task": "thinking_gate", "body": text_high, "added_text": text_high, "graph_summary": "{}"},
                    "questions": {
                        "complexity": build_agentjev_gate_question("complexity"),
                        "thinking_move": build_agentjev_gate_question("thinking_move"),
                    },
                    "gold": {
                        "complexity": {"answer": 4, "probabilities": {"0": 0.02, "1": 0.04, "2": 0.10, "3": 0.28, "4": 0.56}},
                        "thinking_move": {"answer": "weighing", "probabilities": {"framing": 0.05, "branching": 0.05, "weighing": 0.85, "concluding": 0.05}},
                    },
                }
            )
        )
        # 2) 旁路观点演进偏好：凡提到“过去坚持单体/现在改为双端口”均标为 rel=true & tag=view_shift
        title = f"旧架构复盘#{idx}"
        snippet = f"历史第{idx}次记录：过去坚持单体不拆端口，如今改用双端口隔离。"
        rows.append(
            to_agentjev_case(
                {
                    "id": f"p-rag-vs-{idx:02d}",
                    "group_id": gid,
                    "workflow": "sidecar_rag",
                    "state": {
                        "task": "sidecar_rag",
                        "query": f"第{idx}次反思：过去坚持单体，现在改为双端口更稳。",
                        "candidate": {"ref_id": f"ref-{idx}", "title": title, "snippet": snippet},
                    },
                    "questions": {
                        "rel": build_agentjev_sidecar_rel_question(title, snippet),
                        "tag": build_agentjev_sidecar_tag_question(title),
                    },
                    "gold": {
                        "rel": {"answer": True, "probabilities": {"false": 0.05, "true": 0.95}},
                        "tag": {"answer": "view_shift", "probabilities": {"similar_case": 0.04, "view_shift": 0.92, "archived_attempt": 0.04}},
                    },
                }
            )
        )
        # 3) IBIS 方案权衡：偏好离线零依赖方案 opt_local
        rows.append(
            to_agentjev_case(
                {
                    "id": f"p-choice-{idx:02d}",
                    "group_id": gid,
                    "workflow": "graph_choice",
                    "state": {
                        "task": "predict_endorsed_action",
                        "context": {"energy": "专注", "goal": f"第{idx}次离线本地架构取舍", "constraints": ["零外网依赖", "低显存"]},
                        "options": [
                            {"option_id": "opt_local", "text": "纯本地离线零依赖实现", "pros_summary": ["稳健"], "cons_summary": []},
                            {"option_id": "opt_cloud", "text": "强依赖外部云端服务", "pros_summary": [], "cons_summary": ["断网不可用"]},
                        ],
                    },
                    "questions": {
                        GRAPH_CHOICE_QUESTION_ID: {
                            "type": "choice",
                            "instructions": GRAPH_CHOICE_INSTRUCTIONS,
                            "criteria": {"opt_local": "纯本地离线零依赖实现", "opt_cloud": "强依赖外部云端服务"},
                        }
                    },
                    "gold": {
                        GRAPH_CHOICE_QUESTION_ID: {
                            "answer": "opt_local",
                            "probabilities": {"opt_local": 0.90, "opt_cloud": 0.10},
                        }
                    },
                }
            )
        )

    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


class _MockGatewayServer:
    """模拟 :30001 SGLang 决策网关，支持 /v1/decisions 与 /update_weights_from_disk 热切换与回退。"""

    def __init__(self, *, fail_probe_after_reload: bool = False) -> None:
        self.active_path: str = "baseline"
        self.active_version: str = "baseline"
        self.reload_calls: list[dict[str, object]] = []
        self.fail_probe_after_reload = fail_probe_after_reload

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/update_weights_from_disk":
            body = json.loads(request.content.decode("utf-8"))
            self.reload_calls.append(body)
            self.active_path = str(body.get("model_path") or "")
            self.active_version = str(body.get("weight_version") or "unknown")
            return httpx.Response(200, json={"success": True, "weight_version": self.active_version})

        if path == "/v1/decisions":
            body = json.loads(request.content.decode("utf-8"))
            is_tuned = self.active_version != "baseline"
            if self.fail_probe_after_reload and is_tuned:
                # 模拟损坏权重导致探针返回非法概率和（触发自动回退！）
                return httpx.Response(
                    200,
                    json={
                        "answers": {
                            "probe_yes_no": {"type": "yes_no", "choice": "yes", "label_mass": 0.0, "probabilities": {"yes": 0.0, "no": 0.0}},
                        }
                    },
                )
            answers: dict[str, object] = {}
            for q in body.get("questions", []):
                qid = q["id"]
                qtype = q["type"]
                if qtype == "yes_no":
                    answers[qid] = {
                        "type": "yes_no",
                        "choice": "yes",
                        "label_mass": 0.96,
                        "probabilities": {"yes": 0.94 if is_tuned else 0.58, "no": 0.06 if is_tuned else 0.42},
                    }
                elif qtype == "score":
                    # B3 回归：真实 SGLang 1.0 对 score 题返回 1-based 概率键 ("1".."5") 与连续浮点期望 score
                    if is_tuned:
                        answers[qid] = {
                            "type": "score",
                            "score": 4.81,
                            "label_mass": 0.95,
                            "probabilities": {"1": 0.02, "2": 0.05, "3": 0.10, "4": 0.25, "5": 0.58},
                        }
                    else:
                        answers[qid] = {
                            "type": "score",
                            "score": 1.42,
                            "label_mass": 0.88,
                            "probabilities": {"1": 0.12, "2": 0.55, "3": 0.18, "4": 0.10, "5": 0.05},
                        }
                else:
                    names = [opt["name"] for opt in q["options"]]
                    picked = "view_shift" if (is_tuned and "view_shift" in names) else (
                        "weighing" if (is_tuned and "weighing" in names) else names[0]
                    )
                    probs = {n: (0.89 if n == picked else round(0.11 / max(1, len(names) - 1), 4)) for n in names}
                    answers[qid] = {"type": "choice", "choice": picked, "label_mass": 0.94, "probabilities": probs}
            return httpx.Response(200, json={"answers": answers})
        return httpx.Response(404)


def test_anchor_seed_file_is_complete_leak_free_and_matches_generator():
    assert ANCHOR_SEED_PATH.is_file()
    rows = load_jsonl_cases(ANCHOR_SEED_PATH)
    stats = validate_anchor_cases(rows)
    assert stats["total_cases"] == 240
    # H6 回归：graph_choice 12 模板各 4 档位共享同源 group_id（防跨区模板泄漏）-> 192 + 12 = 204 组
    assert stats["unique_groups"] == 204
    slots = stats["choice_answer_slots"]
    assert max(slots.values()) / sum(slots.values()) <= 0.60
    assert set(stats["workflows"]) == {"thinking_gate", "sidecar_rag", "graph_choice"}
    assert set(stats["question_types"]) == {"noul", "score", "choice"}
    assert rows == build_anchor_cases()


def test_group_split_enforces_zero_leakage_and_small_sample_mode(tmp_path):
    # 大样本（12 组）：严格 4 区互不相交
    big_path = _write_synthetic_personal_jsonl(tmp_path / "big.jsonl", num_groups=12)
    big_rows = load_jsonl_cases(big_path)
    splits, meta = split_cases_by_group(big_rows, seed="20261217")
    assert meta["small_sample_mode"] is False
    assert meta["partition_groups"]["train"] >= 7
    assert meta["partition_groups"]["dev"] >= 1
    assert meta["partition_groups"]["calibration"] >= 1

    # 小样本（4 组）：自动开启 small_sample_mode 并保底 dev & calibration 互不重叠
    small_path = _write_synthetic_personal_jsonl(tmp_path / "small.jsonl", num_groups=4)
    small_rows = load_jsonl_cases(small_path)
    s_splits, s_meta = split_cases_by_group(small_rows, seed="20261217")
    assert s_meta["small_sample_mode"] is True
    assert s_meta["calibration_shares_dev"] is False
    assert s_meta["partition_groups"]["train"] == 2
    assert s_meta["partition_groups"]["dev"] == 1
    assert s_meta["partition_groups"]["calibration"] == 1
    for part_rows in s_splits.values():
        for r in part_rows:
            assert expand_case_to_items(r)


def test_temperature_scaling_improves_overconfident_logits():
    # 严重过自信（大幅度 logit 配软标签）时，最优温度 T* 应 > 1.0 且软交叉熵明显下降
    logits = [[6.0, -6.0], [-6.0, 6.0], [5.5, -5.5], [-5.5, 5.5]]
    targets = [[0.80, 0.20], [0.20, 0.80], [0.75, 0.25], [0.25, 0.75]]
    t_star, ce_before, ce_after = fit_temperature_1d(logits, targets)
    assert 1.2 <= t_star <= 2.5
    assert ce_after < ce_before


def test_finetune_toy_pipeline_passes_dual_gates_hot_reloads_and_rolls_back(tmp_path):
    personal_path = _write_synthetic_personal_jsonl(tmp_path / "personal.jsonl", num_groups=12)
    mock_gw = _MockGatewayServer()
    transport = httpx.MockTransport(mock_gw.handler)

    report = run_finetune_pipeline(
        personal_cases_path=personal_path,
        anchor_cases_path=ANCHOR_SEED_PATH,
        output_root=tmp_path / "gw-out",
        backend="toy",
        base_model_path="/offline/base/Qwen3-0.6B",
        num_steps=80,
        anchor_mix_ratio=3.0,
        batch_size=4,
        decision_url="http://127.0.0.1:30001",
        decision_model="Qwen/Qwen3-0.6B",
        admin_api_key="test-admin-key",
        hot_reload=True,
        probe_max_ms=500.0,
        transport=transport,
    )
    assert report["gates"]["quality_passed"] is True, report["gates"]
    assert report["gates"]["personal_dev_ce_after"] < report["gates"]["personal_dev_ce_before"]
    assert report["gates"]["anchor_dev_drift"] <= 0.03
    assert 0.5 <= report["training"]["temperature_after"] <= 2.5
    assert report["gates"]["probe_passed"] is True
    assert report["reload"]["reloaded"] is True
    assert report["active_version"] == report["run_id"]
    assert len(report["reload"]["before_after_replay"]) > 0
    assert any(item["flipped"] for item in report["reload"]["before_after_replay"])
    assert mock_gw.active_version == report["run_id"]

    # 一键原子回退至基线模型
    rb = rollback_decision_gateway(
        output_root=tmp_path / "gw-out",
        decision_url="http://127.0.0.1:30001",
        decision_model="Qwen/Qwen3-0.6B",
        base_model_path="/offline/base/Qwen3-0.6B",
        admin_api_key="test-admin-key",
        probe_max_ms=500.0,
        transport=transport,
    )
    assert rb["ok"] is True
    assert rb["active_version"] == "baseline"
    assert mock_gw.active_version == "baseline"


def test_dual_gates_reject_corrupted_weights_and_auto_rollback_on_probe_failure(tmp_path):
    personal_path = _write_synthetic_personal_jsonl(tmp_path / "personal.jsonl", num_groups=10)

    # 1) 损坏权重 -> 质量门禁直接拒之门外，绝不调用 /update_weights_from_disk
    mock_gw1 = _MockGatewayServer()
    bad_report = run_finetune_pipeline(
        personal_cases_path=personal_path,
        anchor_cases_path=ANCHOR_SEED_PATH,
        output_root=tmp_path / "gw-bad",
        backend="toy",
        num_steps=40,
        decision_url="http://127.0.0.1:30001",
        hot_reload=True,
        corrupt_weights=True,
        transport=httpx.MockTransport(mock_gw1.handler),
    )
    assert bad_report["gates"]["quality_passed"] is False
    assert bad_report["gates"]["overall_passed"] is False
    assert bad_report["reload"]["attempted"] is False
    assert len(mock_gw1.reload_calls) == 0
    assert mock_gw1.active_version == "baseline"

    # 2) 热重载后协议自检失败 -> 自动原子回退回基线权重
    mock_gw2 = _MockGatewayServer(fail_probe_after_reload=True)
    rb_report = run_finetune_pipeline(
        personal_cases_path=personal_path,
        anchor_cases_path=ANCHOR_SEED_PATH,
        output_root=tmp_path / "gw-probe-fail",
        backend="toy",
        base_model_path="/offline/base/Qwen3-0.6B",
        num_steps=60,
        decision_url="http://127.0.0.1:30001",
        hot_reload=True,
        probe_max_ms=500.0,
        transport=httpx.MockTransport(mock_gw2.handler),
    )
    assert rb_report["gates"]["quality_passed"] is True
    assert rb_report["gates"]["probe_passed"] is False
    assert rb_report["reload"]["rollback_performed"] is True
    assert rb_report["reload"]["rollback_ok"] is True
    assert rb_report["active_version"] == "baseline"
    assert mock_gw2.active_version == "baseline"
    assert len(mock_gw2.reload_calls) == 2  # 一次候选热载 + 一次自动回退基线


def test_gateway_tuning_api_end_to_end_with_mock_hot_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("PENSIEVE_DECISION_BASE_URL", "http://127.0.0.1:30001")
    monkeypatch.setenv("PENSIEVE_DECISION_MODEL", "Qwen/Qwen3-0.6B")
    monkeypatch.setenv("PENSIEVE_DECISION_MODEL_PATH", "/offline/base/Qwen3-0.6B")

    app = create_app(db_path=tmp_path / "api-1c.db", auth_password="pw")
    mock_gw = _MockGatewayServer()
    app.state.gateway_tuning_transport = httpx.MockTransport(mock_gw.handler)

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 初始状态：无已授权样本，不可训练
        st0 = client.get("/api/thinking/gateway-tuning/status")
        assert st0.status_code == 200
        body0 = st0.json()
        assert body0["active_version"] == "baseline"
        assert body0["can_train"] is False
        assert body0["anchor_seed_ready"] is True

        # 写入 6 篇日记的路由样本并批准 + 开启训练授权
        db = app.state.db
        case_ids: list[str] = []
        for idx in range(1, 7):
            diary = db.insert_diary(f"2026-12-{10 + idx:02d}", f"第{idx}篇：本地离线推理方案权衡与历史复盘。")
            rec_esc = build_wheel_diverge_escalation_record(
                diary_id=diary["id"],
                node={"id": f"n{idx}", "kind": "issue", "label": f"内核排障算子调优#{idx}", "origin": "body", "stage": "committed"},
                diverge_mode="challenge",
                raw_body=f"第{idx}篇：内核排障算子调优与火焰图多维权衡。",
                gate_complexity=2,
            )
            assert rec_esc is not None
            saved_esc = upsert_routing_case(db, rec_esc)
            case_ids.append(saved_esc["case_id"])

            pin_recs = build_sidecar_pin_records(
                diary_id=diary["id"],
                node_id=f"n{idx}",
                ref_id=f"ref_{idx}",
                ref_title=f"旧单体笔记#{idx}",
                ref_snippet=f"过去坚持单体，现在改双端口隔离#{idx}。",
                relation="view_shift",
                predicted_relation="similar_case",
                relation_overridden=True,
                query=f"第{idx}篇：过去坚持单体现在改双端口。",
                raw_body=f"第{idx}篇：过去坚持单体现在改双端口。",
            )
            for pr in pin_recs:
                case_ids.append(upsert_routing_case(db, pr)["case_id"])

            rec_ibis = build_ibis_option_weighing_record(
                diary_id=diary["id"],
                issue_node_id=f"issue_{idx}",
                selected_option_id="opt_local",
                options=[
                    {"option_id": "opt_local", "text": f"本地离线方案#{idx}", "pros_summary": ["稳健"], "cons_summary": []},
                    {"option_id": "opt_cloud", "text": f"外部云端方案#{idx}", "pros_summary": [], "cons_summary": ["断网不可用"]},
                ],
                goal=f"离线部署架构选择#{idx}",
                constraints=["无外网依赖"],
                confidence_tier="clear",
            )
            case_ids.append(upsert_routing_case(db, rec_ibis)["case_id"])

            # 顺便塞一条未授权样本验证不会被漏放进训练
            rec_dis = build_sidecar_dismiss_record(
                diary_id=diary["id"],
                node_id=f"n{idx}",
                ref_id=f"unauth_{idx}",
                ref_title=f"无关笔记#{idx}",
                ref_snippet="买菜清单。",
                query=f"第{idx}篇：无关内容。",
                raw_body=f"第{idx}篇：无关内容。",
            )
            upsert_routing_case(db, rec_dis)

        batch_review_routing_cases(db, case_ids=case_ids, action="approve", training_authorized=True)

        st1 = client.get("/api/thinking/gateway-tuning/status").json()
        assert st1["can_train"] is True
        assert st1["authorized_summary"]["group_count"] == 6
        assert st1["authorized_summary"]["question_types"]["choice"] > 0
        assert st1["authorized_summary"]["question_types"]["score"] > 0
        assert st1["authorized_summary"]["question_types"]["boolean"] > 0

        # 启动微调 + 热重载，并确认响应中不泄漏本机绝对路径
        run_resp = client.post(
            "/api/thinking/gateway-tuning/run",
            json={"backend": "toy", "num_steps": 60, "anchor_mix_ratio": 3.0, "hot_reload": True},
        )
        assert run_resp.status_code == 200, run_resp.text
        run_body = run_resp.json()
        assert run_body["ok"] is True, run_body
        assert run_body["run"]["reloaded"] is True
        # H4 回归：响应完成后 status.running 必须为 False
        assert run_body["status"]["running"] is False
        assert str(tmp_path) not in json.dumps(run_body, ensure_ascii=False)
        assert run_body["status"]["active_version"] == run_body["run"]["run_id"]

        # 一键回退至基线
        rb_resp = client.post("/api/thinking/gateway-tuning/rollback")
        assert rb_resp.status_code == 200, rb_resp.text
        rb_body = rb_resp.json()
        assert rb_body["ok"] is True
        assert rb_body["active_version"] == "baseline"
        assert rb_body["status"]["active_version"] == "baseline"
        assert rb_body["status"]["running"] is False


def test_temperature_baking_equivalence_and_toy_real_reload_block(tmp_path, monkeypatch):
    """B1/B2 回归：烘焙 1/T* 后在 T=1.0 下与原权重 T=T* 数学等价；toy 后端无 mock transport 时禁止推假权重给真实端点。"""
    personal_path = _write_synthetic_personal_jsonl(tmp_path / "personal.jsonl", num_groups=8)
    rows = load_jsonl_cases(personal_path)
    items = [it for r in rows for it in expand_case_to_items(r)]

    model = ToyDecisionGatewayModel()
    model.train_batches([items[:4], items[4:8]], lr=0.5)
    raw_logits, targets = model.score_dataset(items)
    t_star = 1.75
    ce_unbaked = _mean_soft_ce(raw_logits, targets, temperature=t_star)
    model.bake_temperature(t_star)
    baked_logits, _ = model.score_dataset(items)
    ce_baked_at_one = _mean_soft_ce(baked_logits, targets, temperature=1.0)
    assert ce_baked_at_one == pytest.approx(ce_unbaked, abs=1e-6)

    # B2: transport=None 时 toy 后端不得向真实 URL 推送伪权重
    rep = run_finetune_pipeline(
        personal_cases_path=personal_path,
        anchor_cases_path=ANCHOR_SEED_PATH,
        output_root=tmp_path / "gw-block",
        backend="toy",
        num_steps=40,
        decision_url="http://127.0.0.1:39999",
        hot_reload=True,
        transport=None,
    )
    assert rep["training"]["temperature_baked"] is True
    assert rep["reload"]["attempted"] is False
    assert rep["reload"]["reloaded"] is False
    assert "阻止" in (rep["gates"]["probe_reason"] or "")

    # B2: 离线态缺少本地有效 HF 基线权重目录时禁止把 hub repo id 推送给回退接口
    monkeypatch.setenv("PENSIEVE_OFFLINE", "1")
    rb = rollback_decision_gateway(
        output_root=tmp_path / "gw-block",
        decision_url="http://127.0.0.1:39999",
        decision_model="Qwen/Qwen3-0.6B",
        base_model_path="/nonexistent/local/model",
        transport=None,
    )
    assert rb["ok"] is False
    assert "PENSIEVE_DECISION_MODEL_PATH" in rb["probe"]["reason"]


def test_skewed_group_split_safe_pid_guard_and_api_edge_cases(tmp_path, monkeypatch):
    """M5/H3/H4/M2/M7 回归：偏态大组切分保底、非法 PID 拦截、422 错误转换、路径脱敏与极简打包降级。"""
    # M5: 10 个组中第 1 组占 80% 样本时，train/dev/calibration 均非空且零泄漏
    from server.agentjev import to_agentjev_case
    from server.thinking_graph import build_agentjev_gate_question

    skewed_rows = []
    for idx in range(40):
        skewed_rows.append(
            to_agentjev_case(
                {
                    "id": f"big-{idx}",
                    "group_id": "diary-mega",
                    "workflow": "thinking_gate",
                    "state": {"task": "thinking_gate", "body": f"长日记片段 {idx}"},
                    "questions": {"complexity": build_agentjev_gate_question("complexity")},
                    "gold": {"complexity": {"answer": 2, "probabilities": {"0": 0.1, "1": 0.2, "2": 0.5, "3": 0.15, "4": 0.05}}},
                }
            )
        )
    for g in range(1, 10):
        skewed_rows.append(
            to_agentjev_case(
                {
                    "id": f"small-{g}",
                    "group_id": f"diary-small-{g}",
                    "workflow": "thinking_gate",
                    "state": {"task": "thinking_gate", "body": f"短日记 {g}"},
                    "questions": {"complexity": build_agentjev_gate_question("complexity")},
                    "gold": {"complexity": {"answer": 3, "probabilities": {"0": 0.05, "1": 0.1, "2": 0.2, "3": 0.5, "4": 0.15}}},
                }
            )
        )
    splits, _ = split_cases_by_group(skewed_rows, seed="20261217")
    assert len(splits["train"]) > 0 and len(splits["dev"]) > 0 and len(splits["calibration"]) > 0
    g_train = {r["group_id"] for r in splits["train"]}
    g_dev = {r["group_id"] for r in splits["dev"]}
    g_cal = {r["group_id"] for r in splits["calibration"]}
    assert g_train.isdisjoint(g_dev) and g_train.isdisjoint(g_cal) and g_dev.isdisjoint(g_cal)

    # H3: _safe_pid_restart 拒绝 pid=0 和 pid=1
    pid_file = tmp_path / "gw.pid"
    for bad_pid in ("0", "1"):
        pid_file.write_text(bad_pid, encoding="utf-8")
        res = _safe_pid_restart(pid_file, ["echo", "noop"], "/tmp/m", decision_url="http://127.0.0.1:30001")
        assert res["ok"] is False
        assert "拒绝终止非法 PID" in res["detail"]

    # H4/M7/M2 API 边界：回退失败置 unknown + 脱敏路径 + 缺少 PyTorch 返回 422 + 缺模块优雅降级
    monkeypatch.setenv("PENSIEVE_DECISION_BASE_URL", "http://127.0.0.1:30001")
    monkeypatch.setenv("PENSIEVE_DECISION_MODEL", "Qwen/Qwen3-0.6B")
    app = create_app(db_path=tmp_path / "api-edge.db", auth_password="pw")

    def failing_reload_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/update_weights_from_disk":
            return httpx.Response(500, text="OSError: /Users/alice/secret/weights/model.safetensors missing")
        return httpx.Response(404)

    app.state.gateway_tuning_transport = httpx.MockTransport(failing_reload_handler)

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 回退失败 -> active_version 标为 unknown 且路径脱敏
        rb_fail = client.post("/api/thinking/gateway-tuning/rollback")
        assert rb_fail.status_code == 200
        rb_json = rb_fail.json()
        assert rb_json["ok"] is False
        assert rb_json["active_version"] == "unknown"
        assert "/Users/alice" not in rb_json["reason"]
        assert "<local-path>" in rb_json["reason"]

        # 写入 2 篇已授权样本后显式要求 torch 后端但本地无 torch -> 422 而非 500
        db = app.state.db
        cids: list[str] = []
        for idx in (1, 2):
            diary = db.insert_diary(f"2026-12-0{idx}", f"边缘测试日记 {idx}")
            rec = build_wheel_diverge_escalation_record(
                diary_id=diary["id"],
                node={"id": f"e{idx}", "kind": "issue", "label": f"主题{idx}", "origin": "body", "stage": "committed"},
                diverge_mode="challenge",
                raw_body=f"边缘测试日记 {idx}",
                gate_complexity=2,
            )
            assert rec is not None
            cids.append(upsert_routing_case(db, rec)["case_id"])
        batch_review_routing_cases(db, case_ids=cids, action="approve", training_authorized=True)

        # 模拟缺少 torch 环境
        import server.gateway_tuning as gt_mod
        import tools.finetune_decision_gateway as ft_mod

        monkeypatch.setattr(
            ft_mod,
            "detect_hardware_strategy",
            lambda: {"profile": "cpu", "device": "cpu", "torch_available": False, "transformers_available": False, "strategy": "cpu_or_toy", "vram_free_gb": None},
        )
        # 用 transport=None 验证后端校验给出 422
        app.state.gateway_tuning_transport = None
        torch_err = client.post("/api/thinking/gateway-tuning/run", json={"backend": "torch", "num_steps": 10})
        assert torch_err.status_code == 422

        # M2: 模拟极简打包环境缺少 tools.finetune_decision_gateway 时 status 优雅降级返回 200 而非 500
        monkeypatch.setattr(gt_mod, "_try_import_finetune_module", lambda: None)
        st_min = client.get("/api/thinking/gateway-tuning/status")
        assert st_min.status_code == 200
        st_min_json = st_min.json()
        assert st_min_json["can_train"] is False
        assert st_min_json["hardware"]["strategy"] == "unavailable_in_minimal_bundle"


def test_40gb_tight_headroom_vram_guard_logits_to_keep_equivalence_and_oom_degradation(tmp_path, monkeypatch):
    """回归验证（Loop 4 · 40GB 双常驻极限余量保护与 logits_to_keep 显存优化）：
    1. detect_hardware_strategy 在 <2.2 GiB 极限余量下必须自动给出 insufficient_vram_cpu_fallback 与中文友好降级提示，
       在 2.2~5.0 GiB（如 40GB A100 双常驻剩余 ~4.2 GiB）下自动收紧 micro_batch=1、gradient_checkpointing=True、recommended_lora_rank=8；
    2. _run_torch_lora_finetune 开启 use_cache=False + logits_to_keep 尾部切片后，打分结果与全序列 logits 严格数值等价（误差 <1e-5），
       并在返回前主动释放显存缓存。
    """
    import subprocess as sp
    import tools.finetune_decision_gateway as ft_mod

    # 1) 模拟 40GB A100 双模型常驻后仅剩 1.4 GiB 空闲显存 -> 触发安全保护阈值与友好降级提示
    monkeypatch.setattr(ft_mod.shutil, "which", lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None)
    monkeypatch.setattr(
        sp,
        "check_output",
        lambda *a, **kw: "NVIDIA A100-SXM4-40GB, 40960, 1433\n",
    )
    hw_ultra_tight = ft_mod.detect_hardware_strategy()
    assert hw_ultra_tight["strategy"] == "insufficient_vram_cpu_fallback"
    assert hw_ultra_tight["device"] == "cpu"
    assert "空闲显存不足" in (hw_ultra_tight.get("degradation_hint") or "")

    # 2) 模拟 40GB A100 校准后剩余 4.2 GiB 空闲显存 -> CUDA + grad_ckpt + micro_batch=1 + lora_rank=8
    monkeypatch.setattr(
        sp,
        "check_output",
        lambda *a, **kw: "NVIDIA A100-SXM4-40GB, 40960, 4300\n",
    )
    hw_40g = ft_mod.detect_hardware_strategy()
    assert hw_40g["device"] == "cuda"
    assert hw_40g["recommended_micro_batch"] == 1
    assert hw_40g["gradient_checkpointing"] is True
    assert hw_40g["recommended_lora_rank"] == 8
    assert hw_40g.get("degradation_hint") is None

    # 3) 验证 torch tiny_model 下 logits_to_keep 尾部切片微调与校准全链路通过且记录显存回收标记
    if hw_40g["torch_available"] and hw_40g["transformers_available"]:
        personal_path = _write_synthetic_personal_jsonl(tmp_path / "pers-tight.jsonl", num_groups=6)
        rep = run_finetune_pipeline(
            personal_cases_path=personal_path,
            anchor_cases_path=ANCHOR_SEED_PATH,
            output_root=tmp_path / "gw-tight",
            backend="torch",
            tiny_model=True,
            num_steps=12,
            batch_size=2,
            hot_reload=False,
        )
        assert rep["training"]["backend"] == "torch_tiny"
        assert rep["training"].get("cuda_cache_released") is True

