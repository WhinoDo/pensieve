//! End-to-end HTTP & storage parity tests for `/api/thinking/routing-cases/*`
//! (`capture`, `retract-prune`, `GET`, `PATCH`, `batch-review`, `export`) and companion hooks
//! (`pin-reference`, `rollback`, `nodes/adopt`).

use std::io::{Cursor, Read};
use std::sync::Arc;

use axum::body::{to_bytes, Body};
use axum::http::{header, Request, StatusCode};
use pensieve_server::{build_full_router, ServerConfig, ServerState};
use pensieve_storage::CreateCheckpointParams;
use serde_json::{json, Value};
use tempfile::tempdir;
use tower::ServiceExt;

async fn read_json(resp: axum::response::Response) -> Value {
    let bytes = to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .expect("read body");
    serde_json::from_slice(&bytes).expect("valid json")
}

async fn req_json(
    app: &axum::Router,
    method: &str,
    uri: &str,
    cookie: &str,
    body: Option<Value>,
) -> axum::response::Response {
    let mut builder = Request::builder()
        .method(method)
        .uri(uri)
        .header(header::COOKIE, cookie);
    let req = if let Some(b) = body {
        builder = builder.header(header::CONTENT_TYPE, "application/json");
        builder
            .body(Body::from(serde_json::to_vec(&b).expect("encode json")))
            .expect("req")
    } else {
        builder.body(Body::empty()).expect("req")
    };
    app.clone().oneshot(req).await.expect("oneshot")
}

async fn open_authed_app() -> (tempfile::TempDir, Arc<ServerState>, axum::Router, String) {
    let dir = tempdir().expect("tempdir");
    let cfg = ServerConfig::for_db(dir.path().join("routing.db"), "routing-pass");
    let state = ServerState::open(cfg).expect("open state");
    let mut thinking = state.thinking_snapshot();
    thinking.mock_mode = true;
    thinking.stream_client = None;
    thinking.gate_client = None;
    state.replace_thinking(thinking);
    let app = build_full_router(Arc::clone(&state));

    let login = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/login")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(r#"{"password":"routing-pass"}"#))
                .expect("login req"),
        )
        .await
        .expect("login");
    assert_eq!(login.status(), StatusCode::OK);
    let cookie = login
        .headers()
        .get(header::SET_COOKIE)
        .and_then(|v| v.to_str().ok())
        .expect("set-cookie")
        .split(';')
        .next()
        .expect("cookie pair")
        .to_owned();
    (dir, state, app, cookie)
}

#[tokio::test]
async fn capture_all_five_signals_mirror_prediction_and_anti_pollution_fence() {
    let (_dir, state, app, cookie) = open_authed_app().await;
    let board = state
        .storage
        .create_board(
            Some("SGLang 树状前缀缓存架构决策"),
            Some("🚀 对比本地 0.6B 决策网关预判与全量主模型直推的延迟与显存边界。"),
        )
        .expect("board");
    let board_id = board["board_id"].as_str().expect("board_id").to_owned();
    let body_text = board["body"].as_str().expect("body").to_owned();

    // 1) IBIS option weighing choosing 2nd option -> mock mirror predicts 1st option -> aligned=false
    let cap_ibis = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "ibis_option_weighing",
            "diary_id": board_id,
            "issue_node_id": "iss_1",
            "selected_option_id": "opt_b",
            "options": [
                { "option_id": "opt_a", "text": "沿用过往习惯选默认大模型" },
                { "option_id": "opt_b", "text": "改用克制双小模型防思维带偏" }
            ],
            "goal": "本地思考模型参数选型",
            "confidence_tier": "decisive",
            "generator_model": "Qwen4-35B-A3B"
        })),
    )
    .await;
    assert_eq!(cap_ibis.status(), StatusCode::OK);
    let ibis_json = read_json(cap_ibis).await;
    assert_eq!(ibis_json["captured"], true);
    assert_eq!(ibis_json["captured_count"], 1);
    assert_eq!(ibis_json["mirror_prediction"]["available"], true);
    assert_eq!(ibis_json["mirror_prediction"]["source"], "mock");
    assert_eq!(
        ibis_json["mirror_prediction"]["predicted_option_id"],
        "opt_a"
    );
    assert_eq!(ibis_json["mirror_prediction"]["aligned"], false);
    assert_eq!(ibis_json["cases"][0]["generator_tier"], "strong");
    assert_eq!(ibis_json["cases"][0]["training_authorized"], false);
    assert_eq!(
        ibis_json["cases"][0]["source_title"],
        "画板《SGLang 树状前缀缓存架构决策》"
    );
    assert!(ibis_json["cases"][0]["source_route"]
        .as_str()
        .unwrap()
        .contains(&format!("/write?board={board_id}&focus_node=iss_1")));

    // 2) External source node rejected (422 anti-pollution fence)
    let bad_source = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": board_id,
            "node": { "id": "src_1", "kind": "source", "label": "外部论文", "origin": "reference", "stage": "committed" },
            "diverge_mode": "challenge",
            "gate_complexity": 2
        })),
    )
    .await;
    assert_eq!(bad_source.status(), StatusCode::UNPROCESSABLE_ENTITY);

    // 3) wheel_noise_prune with Unicode code-point offset (after 4-byte emoji 🚀!) + weak mock model
    let quote = "对比本地 0.6B 决策网关预判";
    let start_cp = body_text
        .chars()
        .collect::<Vec<_>>()
        .windows(quote.chars().count())
        .position(|w| w.iter().collect::<String>() == quote)
        .expect("quote in body");
    let end_cp = start_cp + quote.chars().count();

    let cap_prune = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_noise_prune",
            "diary_id": board_id,
            "node": {
                "id": "n_prune_1",
                "kind": "fact",
                "label": "冗余背景复述",
                "origin": "body",
                "stage": "committed",
                "parent_id": "iss_1",
                "evidence": { "start": start_cp, "end": end_cp, "quote": quote }
            },
            "raw_body": body_text,
            "body_retained": true
        })),
    )
    .await;
    assert_eq!(cap_prune.status(), StatusCode::OK);
    let prune_json = read_json(cap_prune).await;
    assert_eq!(prune_json["cases"][0]["generator_model"], "mock");
    assert_eq!(prune_json["cases"][0]["generator_tier"], "weak");
    assert_eq!(prune_json["cases"][0]["review_mode"], "prune_disambiguate");
    assert_eq!(prune_json["cases"][0]["default_batch_selected"], false);

    // 4) wheel_diverge_escalation: complexity=4 skips, complexity=2 captures and auto-retracts prune!
    let skip_esc = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": board_id,
            "node": { "id": "iss_1", "kind": "issue", "label": "核心议题", "origin": "body", "stage": "committed" },
            "diverge_mode": "diverge_challenge",
            "raw_body": body_text,
            "gate_complexity": 4
        })),
    )
    .await;
    assert_eq!(skip_esc.status(), StatusCode::OK);
    let skip_esc_json = read_json(skip_esc).await;
    assert_eq!(skip_esc_json["captured"], false);
    assert_eq!(skip_esc_json["skipped_reason"], "already_high_complexity");

    let cap_esc = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": board_id,
            "node": { "id": "n_esc_1", "kind": "fact", "label": "低复杂度节点", "origin": "body", "stage": "committed" },
            "diverge_mode": "diverge_drill",
            "raw_body": body_text,
            "gate_complexity": 2
        })),
    )
    .await;
    assert_eq!(cap_esc.status(), StatusCode::OK);
    let cap_esc_json = read_json(cap_esc).await;
    assert_eq!(cap_esc_json["captured_count"], 1);
    assert_eq!(cap_esc_json["cases"][0]["workflow"], "thinking_gate");

    // 5) sidecar_pin (produces 2 cases: sidecar_rag + thinking_gate) & sidecar_dismiss (1 case, no tag)
    let cap_pin = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "sidecar_pin",
            "diary_id": board_id,
            "node_id": "iss_1",
            "ref_id": "item:1",
            "ref_title": "历史笔记",
            "ref_snippet": "坚持离线优先。",
            "relation": "view_shift",
            "predicted_relation": "similar_case",
            "query": body_text,
            "raw_body": body_text
        })),
    )
    .await;
    assert_eq!(cap_pin.status(), StatusCode::OK);
    let pin_json = read_json(cap_pin).await;
    assert_eq!(pin_json["captured_count"], 2);
    let tag_prob = pin_json["cases"][0]["gold"]["tag"]["probabilities"]["view_shift"]
        .as_f64()
        .unwrap();
    assert!((tag_prob - 0.92).abs() < 1e-6);

    let cap_dismiss = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "sidecar_dismiss",
            "diary_id": board_id,
            "node_id": "iss_1",
            "ref_id": "item:2",
            "ref_title": "无关噪音",
            "ref_snippet": "风扇转速记录。",
            "query": body_text
        })),
    )
    .await;
    assert_eq!(cap_dismiss.status(), StatusCode::OK);
    let dis_json = read_json(cap_dismiss).await;
    assert_eq!(dis_json["captured_count"], 1);
    assert!(dis_json["cases"][0]["questions"].get("tag").is_none());
    assert_eq!(dis_json["cases"][0]["gold"]["rel"]["answer"], false);
}

#[tokio::test]
async fn patch_optimistic_lock_batch_review_guards_retract_and_merged_export_formats() {
    let (_dir, state, app, cookie) = open_authed_app().await;
    let b1 = state
        .storage
        .create_board(Some("画板一"), Some("第一段核心方案对比内容。"))
        .expect("b1");
    let b1_id = b1["board_id"].as_str().unwrap().to_owned();
    let b1_body = b1["body"].as_str().unwrap().to_owned();

    // Capture ibis + noise_prune
    let c1 = read_json(
        req_json(
            &app,
            "POST",
            "/api/thinking/routing-cases/capture",
            &cookie,
            Some(json!({
                "signal_kind": "ibis_option_weighing",
                "diary_id": b1_id,
                "issue_node_id": "iss_export",
                "selected_option_id": "opt_1",
                "options": [
                    { "option_id": "opt_1", "text": "方案一：纯 Rust 桌面" },
                    { "option_id": "opt_2", "text": "方案二：Electron 壳" }
                ],
                "goal": "桌面端技术选型",
                "confidence_tier": "clear"
            })),
        )
        .await,
    )
    .await;
    let ibis_id = c1["cases"][0]["case_id"].as_str().unwrap().to_owned();
    let ibis_ver = c1["cases"][0]["case_version"].as_i64().unwrap();

    let quote = "第一段核心方案对比内容";
    let c_prune = read_json(
        req_json(
            &app,
            "POST",
            "/api/thinking/routing-cases/capture",
            &cookie,
            Some(json!({
                "signal_kind": "wheel_noise_prune",
                "diary_id": b1_id,
                "node": {
                    "id": "n_p1",
                    "kind": "fact",
                    "label": "待审删废卡",
                    "origin": "body",
                    "stage": "committed",
                    "parent_id": "iss_export",
                    "evidence": { "start": 0, "end": quote.chars().count(), "quote": quote }
                },
                "raw_body": b1_body,
                "body_retained": true
            })),
        )
        .await,
    )
    .await;
    let prune_id = c_prune["cases"][0]["case_id"].as_str().unwrap().to_owned();
    let prune_ver = c_prune["cases"][0]["case_version"].as_i64().unwrap();

    // 1) Optimistic lock mismatch -> 409 case_version_conflict
    let stale_patch = req_json(
        &app,
        "PATCH",
        &format!("/api/thinking/routing-cases/{ibis_id}"),
        &cookie,
        Some(json!({ "expected_case_version": ibis_ver + 99, "action": "approve" })),
    )
    .await;
    assert_eq!(stale_patch.status(), StatusCode::CONFLICT);
    assert_eq!(
        read_json(stale_patch).await["detail"]["code"],
        "case_version_conflict"
    );

    // 2) Batch approve including noise_prune with include_noise_prune=false -> 409 noise_prune_requires_explicit_confirm
    let blocked_batch = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/batch-review",
        &cookie,
        Some(json!({
            "case_ids": [ibis_id, prune_id],
            "action": "approve",
            "include_noise_prune": false
        })),
    )
    .await;
    assert_eq!(blocked_batch.status(), StatusCode::CONFLICT);
    assert_eq!(
        read_json(blocked_batch).await["detail"]["code"],
        "noise_prune_requires_explicit_confirm"
    );

    // 3) Authorizing unapproved case -> 409 needs_approval
    let unapproved_auth = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/batch-review",
        &cookie,
        Some(json!({
            "case_ids": [ibis_id],
            "action": "authorize_training"
        })),
    )
    .await;
    assert_eq!(unapproved_auth.status(), StatusCode::CONFLICT);
    assert_eq!(
        read_json(unapproved_auth).await["detail"]["code"],
        "needs_approval"
    );

    // 4) Approve without training authorization -> export returns 0 cases
    let app_no_auth = req_json(
        &app,
        "PATCH",
        &format!("/api/thinking/routing-cases/{ibis_id}"),
        &cookie,
        Some(json!({
            "expected_case_version": ibis_ver,
            "action": "approve",
            "training_authorized": false
        })),
    )
    .await;
    assert_eq!(app_no_auth.status(), StatusCode::OK);

    let exp0 = read_json(
        req_json(
            &app,
            "POST",
            "/api/thinking/routing-cases/export",
            &cookie,
            Some(json!({
                "include_judgments": false,
                "include_routing": true,
                "response_format": "json"
            })),
        )
        .await,
    )
    .await;
    assert_eq!(exp0["case_count"], 0);
    assert_eq!(exp0["manifest"]["exclusions"].as_array().unwrap().len(), 2);

    // 5) Batch authorize_training -> export JSON, JSONL, and ZIP
    let batch_auth = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/batch-review",
        &cookie,
        Some(json!({
            "case_ids": [ibis_id],
            "action": "authorize_training"
        })),
    )
    .await;
    assert_eq!(batch_auth.status(), StatusCode::OK);
    assert_eq!(
        read_json(batch_auth).await["cases"][0]["training_authorized"],
        true
    );

    let exp_json = read_json(
        req_json(
            &app,
            "POST",
            "/api/thinking/routing-cases/export",
            &cookie,
            Some(json!({ "response_format": "json" })),
        )
        .await,
    )
    .await;
    assert_eq!(exp_json["case_count"], 1);
    assert_eq!(exp_json["cases"][0]["group_id"], format!("diary-{b1_id}"));

    let exp_jsonl = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/export",
        &cookie,
        Some(json!({ "response_format": "jsonl" })),
    )
    .await;
    assert_eq!(exp_jsonl.status(), StatusCode::OK);
    assert_eq!(
        exp_jsonl
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok()),
        Some("application/jsonl; charset=utf-8")
    );

    let exp_zip = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/export",
        &cookie,
        Some(json!({ "response_format": "zip" })),
    )
    .await;
    assert_eq!(exp_zip.status(), StatusCode::OK);
    assert_eq!(
        exp_zip
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok()),
        Some("application/zip")
    );
    let zip_bytes = to_bytes(exp_zip.into_body(), 4 * 1024 * 1024)
        .await
        .expect("zip bytes");
    let mut archive = zip::ZipArchive::new(Cursor::new(zip_bytes)).expect("valid zip");
    let mut names = Vec::new();
    for i in 0..archive.len() {
        let mut f = archive.by_index(i).expect("entry");
        names.push(f.name().to_owned());
        let mut content = String::new();
        f.read_to_string(&mut content).expect("utf8");
        assert!(!content.is_empty());
    }
    assert!(names.contains(&"agentjev_cases.jsonl".to_owned()));
    assert!(names.contains(&"manifest.json".to_owned()));

    // 6) 30s auto-retract via /retract-prune on noise_prune draft
    let retracted = read_json(
        req_json(
            &app,
            "POST",
            "/api/thinking/routing-cases/retract-prune",
            &cookie,
            Some(json!({
                "diary_id": b1_id,
                "trigger_action": "manual_create",
                "issue_node_id": "iss_export"
            })),
        )
        .await,
    )
    .await;
    assert_eq!(retracted["retracted"], true);
    assert_eq!(retracted["retracted_count"], 1);
    assert_eq!(
        retracted["cases"][0]["retract_reason"],
        "auto_retracted_rewrite"
    );
    assert_eq!(retracted["cases"][0]["status"], "revoked");
    assert_eq!(retracted["cases"][0]["case_version"], prune_ver + 1);

    // 7) summary_only fast path
    let summary_res = read_json(
        req_json(
            &app,
            "GET",
            "/api/thinking/routing-cases?summary_only=true",
            &cookie,
            None,
        )
        .await,
    )
    .await;
    assert_eq!(summary_res["cases"].as_array().unwrap().len(), 0);
    assert_eq!(summary_res["summary"]["total"], 2);
    assert_eq!(summary_res["summary"]["authorized_count"], 1);
}

#[tokio::test]
async fn companion_hooks_pin_reference_rollback_and_adopt_capture_and_retract() {
    let (_dir, state, app, cookie) = open_authed_app().await;
    let diary_id = "diary-2026-12-28";

    let c1 = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: diary_id.to_owned(),
            parent_ckpt_id: None,
            diary_body_snapshot: "今天决定先推进纯 Rust 桌面方案，参考过往内存评测。".to_owned(),
            graph: json!({
                "nodes": [
                    { "id": "iss_1", "kind": "issue", "label": "桌面端选型", "origin": "body", "stage": "committed" },
                    { "id": "opt_rust", "kind": "option", "label": "纯 Rust Tauri", "parent_id": "iss_1", "origin": "body", "stage": "committed" }
                ],
                "edges": []
            }),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: Some("iss_1".to_owned()),
        })
        .expect("c1");
    let c1_id = c1["ckpt_id"].as_str().unwrap().to_owned();

    let c2 = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: diary_id.to_owned(),
            parent_ckpt_id: Some(c1_id.clone()),
            diary_body_snapshot: "尝试走 Electron 旧壳方案。".to_owned(),
            graph: json!({
                "nodes": [
                    { "id": "iss_1", "kind": "issue", "label": "桌面端选型", "origin": "body", "stage": "committed" },
                    { "id": "opt_elec", "kind": "option", "label": "保留 Electron 壳", "parent_id": "iss_1", "origin": "body", "stage": "committed" }
                ],
                "edges": []
            }),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: Some("iss_1".to_owned()),
        })
        .expect("c2");
    assert!(c2["ckpt_id"].is_string());

    // 1) POST /api/thinking/pin-reference -> auto-captures sidecar_rag + thinking_gate
    let pin_resp = req_json(
        &app,
        "POST",
        "/api/thinking/pin-reference",
        &cookie,
        Some(json!({
            "ckpt_id": c1_id,
            "node_id": "iss_1",
            "predicted_relation": "similar_case",
            "reference": {
                "ref_id": "doc:mem-bench",
                "source_type": "inbox_doc",
                "title": "过往内存评测",
                "snippet": "纯 Rust 方案内存占用降低 70%。",
                "relation": "view_shift"
            }
        })),
    )
    .await;
    assert_eq!(pin_resp.status(), StatusCode::OK);

    // 2) POST /api/thinking/rollback with archive_note -> auto-captures ibis_option_weighing
    let rb_resp = req_json(
        &app,
        "POST",
        "/api/thinking/rollback",
        &cookie,
        Some(json!({
            "diary_id": diary_id,
            "target_ckpt_id": c1_id,
            "archive_note": "回归纯 Rust 方案"
        })),
    )
    .await;
    assert_eq!(rb_resp.status(), StatusCode::OK);

    let listed = read_json(
        req_json(
            &app,
            "GET",
            &format!("/api/thinking/routing-cases?diary_id={diary_id}"),
            &cookie,
            None,
        )
        .await,
    )
    .await;
    let cases = listed["cases"].as_array().unwrap();
    assert!(cases
        .iter()
        .any(|c| c["workflow"] == "sidecar_rag" && c["signal_kind"] == "sidecar_pin"));
    assert!(cases
        .iter()
        .any(|c| c["workflow"] == "thinking_gate" && c["signal_kind"] == "sidecar_pin"));
    assert!(cases
        .iter()
        .any(|c| c["workflow"] == "graph_choice" && c["signal_kind"] == "ibis_option_weighing"));
    assert!(cases.iter().all(|c| c["training_authorized"] == false));
}

#[tokio::test]
async fn validation_guards_prevent_retract_side_effects_overflow_and_withdrawn_diary_export() {
    let (_dir, state, app, cookie) = open_authed_app().await;

    // Seed a real diary row whose thinking graph uses synthetic `diary-YYYY-MM-DD` ID
    let (diary, _created) = state
        .storage
        .ensure_diary("2026-12-29")
        .expect("ensure diary");
    let real_diary_id = diary["id"].as_str().unwrap().to_owned();
    let date_diary_id = "diary-2026-12-29";
    let body = "关于本地部署架构取舍的记录正文。";

    // Capture a wheel_noise_prune draft on `diary-2026-12-29`
    let quote = "关于本地部署架构取舍";
    let prune_resp = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_noise_prune",
            "diary_id": date_diary_id,
            "node": {
                "id": "n_p_guard",
                "kind": "fact",
                "label": "冗余记录",
                "origin": "body",
                "stage": "committed",
                "parent_id": "iss_guard",
                "evidence": { "start": 0, "end": quote.chars().count(), "quote": quote }
            },
            "raw_body": body,
            "body_retained": true
        })),
    )
    .await;
    assert_eq!(prune_resp.status(), StatusCode::OK);
    let prune_id = read_json(prune_resp).await["cases"][0]["case_id"]
        .as_str()
        .unwrap()
        .to_owned();

    // 1) Invalid `initial_status: "approved"` must fail 422 WITHOUT retracting the noise_prune draft
    let bad_init = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "ibis_option_weighing",
            "diary_id": date_diary_id,
            "issue_node_id": "iss_guard",
            "selected_option_id": "opt_1",
            "options": [
                { "option_id": "opt_1", "text": "选项一" },
                { "option_id": "opt_2", "text": "选项二" }
            ],
            "initial_status": "approved"
        })),
    )
    .await;
    assert_eq!(bad_init.status(), StatusCode::UNPROCESSABLE_ENTITY);
    let still_pending = state
        .storage
        .get_routing_case(&prune_id)
        .expect("get")
        .expect("exists");
    assert_eq!(still_pending["status"], "needs_review");

    // 2) Negative pro_count, out-of-range gate_complexity, invalid predicted_relation, non-string origin, bad limit -> 422
    let neg_pro = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "ibis_option_weighing",
            "diary_id": date_diary_id,
            "issue_node_id": "iss_guard",
            "selected_option_id": "opt_1",
            "options": [
                { "option_id": "opt_1", "text": "选项一", "pro_count": -1 },
                { "option_id": "opt_2", "text": "选项二" }
            ]
        })),
    )
    .await;
    assert_eq!(neg_pro.status(), StatusCode::UNPROCESSABLE_ENTITY);

    let bad_comp = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_diverge_escalation",
            "diary_id": date_diary_id,
            "node": { "id": "iss_guard", "kind": "issue", "label": "议题", "origin": "body", "stage": "committed" },
            "diverge_mode": "challenge",
            "gate_complexity": 0
        })),
    )
    .await;
    assert_eq!(bad_comp.status(), StatusCode::UNPROCESSABLE_ENTITY);

    let bad_pred_rel = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "sidecar_pin",
            "diary_id": date_diary_id,
            "ref_id": "r1",
            "ref_title": "参考",
            "predicted_relation": "bogus_rel",
            "query": body
        })),
    )
    .await;
    assert_eq!(bad_pred_rel.status(), StatusCode::UNPROCESSABLE_ENTITY);

    let bad_origin = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "wheel_noise_prune",
            "diary_id": date_diary_id,
            "node": {
                "id": "n_bad_org",
                "kind": "fact",
                "label": "非法 origin",
                "origin": 123,
                "stage": "committed",
                "evidence": { "start": 0, "end": quote.chars().count(), "quote": quote }
            },
            "raw_body": body
        })),
    )
    .await;
    assert_eq!(bad_origin.status(), StatusCode::UNPROCESSABLE_ENTITY);

    let bad_limit = req_json(
        &app,
        "GET",
        "/api/thinking/routing-cases?limit=5000",
        &cookie,
        None,
    )
    .await;
    assert_eq!(bad_limit.status(), StatusCode::UNPROCESSABLE_ENTITY);

    // 3) Withdraw real diary -> synthetic `diary-YYYY-MM-DD` routing capture is rejected 409 source_changed
    let diary_detail = read_json(
        req_json(
            &app,
            "GET",
            &format!("/api/diaries/{real_diary_id}"),
            &cookie,
            None,
        )
        .await,
    )
    .await;
    let diary_ver = diary_detail["version"].as_i64().unwrap();
    state
        .storage
        .withdraw_diary(&real_diary_id, Some(diary_ver), Some("隐私撤回"))
        .expect("withdraw");

    let cap_after_withdraw = req_json(
        &app,
        "POST",
        "/api/thinking/routing-cases/capture",
        &cookie,
        Some(json!({
            "signal_kind": "sidecar_dismiss",
            "diary_id": date_diary_id,
            "ref_id": "r_after_wd",
            "ref_title": "已撤回日记参考",
            "query": body
        })),
    )
    .await;
    assert_eq!(cap_after_withdraw.status(), StatusCode::CONFLICT);
    assert_eq!(
        read_json(cap_after_withdraw).await["detail"]["code"],
        "source_changed"
    );
}
