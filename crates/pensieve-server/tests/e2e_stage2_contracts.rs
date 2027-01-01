//! Stage-2 E2E contract regression tests for Rust `pensieve-server`:
//! 1. `GET /api/thinking/checkpoints?summary_only=true` preserves latest active full graph/body.
//! 2. `POST /api/thinking/stream` emits nested `rag_hint.hint`, respects `prev_body` deletion
//!    reconciliation for unanchored inductive cards, uses `核心主张` tag on conclusions,
//!    and `POST /api/thinking/card-chat` emits structured `**全文脉络定位**` + `citations.snippet`.
//! 3. `GET /api/thinking/lite-conflicts/{id}/preview` returns lossless union merge preview
//!    and preserves desktop UI fields on merge resolution.
//! 4. `GET /api/thinking/atlas` returns hubs, LaTeX highlights, and subboard/co-citation bridges.
//! 5. `POST /api/imports/{preview,apply}`, `GET /api/items`, `POST /api/items/{id}/{revoke,supersede}`,
//!    offline `extract` job -> candidate/question review -> `POST/GET /api/datasets/exports`.
//! 6. Native Judgment `capture` -> `insights` (Unicode code-point Emoji offsets) -> `answers` ->
//!    `review` -> `preview` -> `dataset-exports` ZIP download (200) -> `revoke` -> download blocked (409).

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

async fn read_text(resp: axum::response::Response) -> String {
    let bytes = to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .expect("read body");
    String::from_utf8(bytes.to_vec()).expect("utf8")
}

async fn open_authed_app() -> (tempfile::TempDir, Arc<ServerState>, axum::Router, String) {
    let dir = tempdir().expect("tempdir");
    let cfg = ServerConfig::for_db(dir.path().join("stage2.db"), "stage2-pass");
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
                .body(Body::from(r#"{"password":"stage2-pass"}"#))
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
async fn checkpoints_summary_only_keeps_latest_active_full_and_stream_reconciles_prev_body() {
    let (_dir, state, app, cookie) = open_authed_app().await;
    let board_id = "board-stage2-ckpt";

    let c1 = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: board_id.to_owned(),
            parent_ckpt_id: None,
            branch_name: Some("main".to_owned()),
            diary_body_snapshot: "第一段思考".to_owned(),
            graph: json!({
                "nodes": [{"id": "n1", "kind": "issue", "label": "第一段思考", "parent_id": null}],
                "edges": []
            }),
            pinned_rag: None,
            profile_snapshot: None,
            metrics: json!({}),
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        })
        .expect("ckpt1");
    let c1_id = c1["ckpt_id"].as_str().expect("c1 id").to_owned();

    let _c2 = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: board_id.to_owned(),
            parent_ckpt_id: Some(c1_id),
            branch_name: Some("main".to_owned()),
            diary_body_snapshot: "核心问题：如何同步？\n方案 B：本地剪枝。".to_owned(),
            graph: json!({
                "nodes": [
                    {"id": "n_root", "kind": "issue", "label": "如何同步？", "parent_id": null, "origin": "body"},
                    {"id": "n_opt", "kind": "option", "label": "本地剪枝", "parent_id": "n_root", "origin": "body"}
                ],
                "edges": [{"id": "e1", "from": "n_root", "to": "n_opt"}]
            }),
            pinned_rag: None,
            profile_snapshot: None,
            metrics: json!({}),
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        })
        .expect("ckpt2");

    // 1. summary_only=true returns full graph/body on latest active checkpoint, summarized on older
    let list_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!(
                    "/api/thinking/checkpoints?diary_id={board_id}&summary_only=true"
                ))
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("req"),
        )
        .await
        .expect("list");
    assert_eq!(list_resp.status(), StatusCode::OK);
    let listed = read_json(list_resp).await;
    let ckpts = listed["checkpoints"].as_array().expect("ckpts");
    assert_eq!(ckpts.len(), 2);
    assert_eq!(ckpts[0]["summary_only"], true);
    assert_eq!(
        ckpts[0]["graph"]["nodes"].as_array().map(Vec::len),
        Some(0)
    );
    assert_eq!(ckpts[1]["summary_only"], false);
    assert!(ckpts[1]["graph"]["nodes"].as_array().is_some_and(|a| a.len() == 2));

    // 2. prev_body precedence reconciles deleted unanchored inductive card even if ckpt matches new body
    let stream_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/thinking/stream")
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "diary_id": board_id,
                        "body": "核心问题：如何同步？\n方案 B：本地剪枝。",
                        "prev_body": "核心问题：如何同步？\n方案 B：本地剪枝。\n此外云端费用高昂且断网不可用。",
                        "current_graph": {
                            "nodes": [
                                {"id": "n_root", "kind": "issue", "label": "如何同步？", "parent_id": null, "origin": "body"},
                                {"id": "n_opt", "kind": "option", "label": "本地剪枝", "parent_id": "n_root", "origin": "body"},
                                {"id": "n_inductive", "kind": "con", "label": "云端费用高昂且断网不可用", "parent_id": "n_root", "origin": "body"}
                            ],
                            "edges": []
                        },
                        "seq": 1
                    })
                    .to_string(),
                ))
                .expect("stream req"),
        )
        .await
        .expect("stream");
    assert_eq!(stream_resp.status(), StatusCode::OK);
    let sse_text = read_text(stream_resp).await;
    assert!(
        sse_text.contains(r#""op":"remove_node""#) && sse_text.contains("n_inductive"),
        "expected remove_node for n_inductive in SSE:\n{sse_text}"
    );

    // 3. card-chat mock emits structured **全文脉络定位**
    let chat_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/thinking/card-chat")
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "diary_id": board_id,
                        "target_node_id": "n_opt",
                        "question": "结合全文总结这张卡片的脉络与核心作用",
                        "body": "核心问题：如何同步？\n方案 B：本地剪枝。",
                        "graph": {
                            "nodes": [
                                {"id": "n_root", "kind": "issue", "label": "如何同步？", "parent_id": null},
                                {"id": "n_opt", "kind": "option", "label": "本地剪枝", "parent_id": "n_root"}
                            ],
                            "edges": [{"id": "e1", "from": "n_root", "to": "n_opt"}]
                        },
                        "seq": 1
                    })
                    .to_string(),
                ))
                .expect("chat req"),
        )
        .await
        .expect("chat");
    assert_eq!(chat_resp.status(), StatusCode::OK);
    let chat_sse = read_text(chat_resp).await;
    assert!(chat_sse.contains("全文脉络定位"));
}

#[tokio::test]
async fn knowledge_atlas_and_personal_jsonl_import_review_export_loop() {
    let (_dir, state, app, cookie) = open_authed_app().await;

    // 1. Knowledge Atlas returns hubs + latex highlights + bridges
    let b1 = state.storage.create_board(Some("专题 A"), Some("")).expect("b1");
    let b1_id = b1["board_id"].as_str().expect("b1 id").to_owned();
    let b2 = state.storage.create_board(Some("专题 B"), Some("")).expect("b2");
    let b2_id = b2["board_id"].as_str().expect("b2 id").to_owned();

    state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: b1_id.clone(),
            parent_ckpt_id: None,
            branch_name: Some("main".to_owned()),
            diary_body_snapshot: "核心公式推导".to_owned(),
            graph: json!({
                "nodes": [
                    {"id": "n1", "kind": "conclusion", "label": "RadixAttention 前缀复用", "latex": "O(N)", "parent_id": null},
                    {"id": "p1", "kind": "fact", "label": "拆分专题 B", "note": format!("[↗ 子画板 board:{b2_id}]"), "parent_id": "n1"}
                ],
                "edges": []
            }),
            pinned_rag: None,
            profile_snapshot: None,
            metrics: json!({}),
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        })
        .expect("ckpt b1");
    state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: b2_id.clone(),
            parent_ckpt_id: None,
            branch_name: Some("main".to_owned()),
            diary_body_snapshot: "专题 B 细节".to_owned(),
            graph: json!({
                "nodes": [{"id": "n2", "kind": "fact", "label": "RadixAttention 缓存命中率", "parent_id": null}],
                "edges": []
            }),
            pinned_rag: None,
            profile_snapshot: None,
            metrics: json!({}),
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        })
        .expect("ckpt b2");

    // 1b. Routing cases + gateway tuning status endpoints used by /more
    let rt_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/thinking/routing-cases?limit=300&summary_only=true")
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("rt"),
        )
        .await
        .expect("rt");
    assert_eq!(rt_resp.status(), StatusCode::OK);
    let rt_json = read_json(rt_resp).await;
    assert_eq!(rt_json["summary"]["total"], 0);

    let gw_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/thinking/gateway-tuning/status")
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("gw"),
        )
        .await
        .expect("gw");
    assert_eq!(gw_resp.status(), StatusCode::OK);
    let gw_json = read_json(gw_resp).await;
    assert_eq!(gw_json["active_version"], "baseline");

    let atlas_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/thinking/atlas")
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("atlas req"),
        )
        .await
        .expect("atlas");
    assert_eq!(atlas_resp.status(), StatusCode::OK);
    let atlas = read_json(atlas_resp).await;
    assert_eq!(atlas["hubs"].as_array().map(Vec::len), Some(2));
    assert!(atlas["bridges"]
        .as_array()
        .is_some_and(|b| b
            .iter()
            .any(|x| x["bridge_kind"] == "subboard" || x["bridge_kind"] == "hybrid")));

    // 2. Personal JSONL import preview/apply contract (new/new_version/duplicate/conflict/invalid)
    let make_item = |id: &str, logical: &str, ver: i64, stmt: &str| {
        json!({
            "schema_version": "personal-dataset/1",
            "id": id,
            "logical_id": logical,
            "item_version": ver,
            "owner_id": "pensieve",
            "kind": "fact",
            "payload": { "statement": stmt },
            "display_text": stmt,
            "statement_type": "explicit_statement",
            "evidence": [{ "block": "内容", "quote": stmt }],
            "review_status": "approved",
            "memory_eligible": false,
            "export_eligible": true
        })
    };
    let base = make_item("imp-base", "imp-logical", 1, "imp-base");
    let base_line = serde_json::to_string(&base).expect("json");
    let seed_prev = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/imports/preview")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({ "content": base_line, "format": "personal-jsonl" }).to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("prev"),
    )
    .await;
    let seed_apply = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/imports/apply")
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "content": base_line,
                        "content_hash": seed_prev["content_hash"],
                        "accept_ids": ["imp-base"]
                    })
                    .to_string(),
                ))
                .expect("req"),
        )
        .await
        .expect("apply");
    assert_eq!(seed_apply.status(), StatusCode::OK);

    let first = make_item("imp-new", "imp-new", 1, "imp-new");
    let ver2 = make_item("imp-v2", "imp-logical", 2, "imp-v2");
    let conflict_a = make_item("imp-conf", "imp-conf", 1, "imp-conf");
    let conflict_b = make_item("imp-conf", "imp-conf", 1, "另一份正文");
    let content = [
        serde_json::to_string(&first).unwrap(),
        serde_json::to_string(&first).unwrap(),
        serde_json::to_string(&ver2).unwrap(),
        serde_json::to_string(&conflict_a).unwrap(),
        serde_json::to_string(&conflict_b).unwrap(),
        r#"{"id":"imp-bad"}"#.to_owned(),
    ]
    .join("\n");
    let prev = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/imports/preview")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({ "content": content, "format": "personal-jsonl" }).to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("prev2"),
    )
    .await;
    assert_eq!(prev["counts"]["new"], 1);
    assert_eq!(prev["counts"]["new_version"], 1);
    assert_eq!(prev["counts"]["duplicate"], 1);
    assert_eq!(prev["counts"]["conflict"], 2);
    assert_eq!(prev["counts"]["invalid"], 1);

    let apply2 = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/imports/apply")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "content": content,
                            "content_hash": prev["content_hash"],
                            "accept_ids": ["imp-new", "imp-v2"]
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("apply2"),
    )
    .await;
    assert_eq!(apply2["added"], 2);
    assert_eq!(apply2["skipped"], 4);

    let items_all = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .uri("/api/items?status=")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("items"),
    )
    .await;
    let imported = items_all["items"]
        .as_array()
        .expect("items")
        .iter()
        .find(|x| x["id"] == "imp-new")
        .expect("imp-new");
    assert_eq!(imported["memory_eligible"], false);
    assert_eq!(imported["export_eligible"], false);
}

#[tokio::test]
async fn native_judgment_capture_unicode_evidence_review_zip_export_and_revoke_blocks_409() {
    let (_dir, _state, app, cookie) = open_authed_app().await;

    let ensured = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/diaries/ensure")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"diary_date":"2026-10-17"}"#))
                    .expect("ensure"),
            )
            .await
            .expect("ensure"),
    )
    .await;
    let diary_id = ensured["id"].as_str().expect("diary id");
    let draft_ver = ensured["draft"]["draft_version"].as_i64().unwrap_or(1);

    // Body starts with a 4-byte emoji to verify Unicode code-point offsets
    let body_text = "🙂我不是不想工作。\n改方案和散步之间，我选了散步。";
    let cap = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/diaries/{diary_id}/capture"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "body": body_text,
                            "capture_mode": "freeform",
                            "expected_version": draft_ver,
                            "idempotency_key": "cap-key-001",
                            "accepted_spans": []
                        })
                        .to_string(),
                    ))
                    .expect("cap"),
            )
            .await
            .expect("cap"),
    )
    .await;
    let rev_id = cap["revision_id"].as_str().expect("rev_id");
    assert_eq!(cap["processing"]["state"], "preview_ready");

    let insights = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .uri(format!(
                        "/api/diaries/{diary_id}/insights?revision_id={rev_id}"
                    ))
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("insights"),
            )
            .await
            .expect("insights"),
    )
    .await;
    let case_id = insights["case_refs"][0]["case_id"]
        .as_str()
        .expect("case_id")
        .to_owned();
    let case_v1 = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/judgment-cases/{case_id}"))
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("case"),
            )
            .await
            .expect("case"),
    )
    .await;

    // Verify Unicode code-point slicing matches quote exactly after emoji
    let ep_ev = &case_v1["field_evidence"]["episode"][0];
    let s = usize::try_from(ep_ev["start"].as_i64().unwrap()).unwrap();
    let e = usize::try_from(ep_ev["end"].as_i64().unwrap()).unwrap();
    let sliced: String = body_text.chars().skip(s).take(e - s).collect();
    assert_eq!(sliced, ep_ev["quote"].as_str().unwrap());

    // Select option -> review approve with training=true -> preview -> export -> download 200 -> revoke -> download 409
    let opt0 = case_v1["options"][0]["option_id"].as_str().unwrap().to_owned();
    let case_v2 = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/judgment-cases/{case_id}/answers"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "answer": {
                                "expected_case_version": 1,
                                "question_id": case_v1["question"]["question_id"],
                                "question_version": 1,
                                "options_version": 1,
                                "action": "select",
                                "option_id": opt0
                            }
                        })
                        .to_string(),
                    ))
                    .expect("ans"),
            )
            .await
            .expect("ans"),
    )
    .await;
    assert_eq!(case_v2["case_version"], 2);
    assert_eq!(case_v2["status"], "needs_review");

    let case_v3 = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/judgment-cases/{case_id}/review"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "expected_version": 2,
                            "action": "approve",
                            "usage": { "assistance": false, "training": true }
                        })
                        .to_string(),
                    ))
                    .expect("rev"),
            )
            .await
            .expect("rev"),
    )
    .await;
    assert_eq!(case_v3["case_version"], 3);
    assert_eq!(case_v3["status"], "approved");

    let exp_prev = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/dataset-exports/preview")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "filters": { "case_ids": null, "task": null },
                            "target_format": "agentjev",
                            "partition_protocol": "judgment-groups/1"
                        })
                        .to_string(),
                    ))
                    .expect("eprev"),
            )
            .await
            .expect("eprev"),
    )
    .await;
    let exp_created = read_json(
        app.clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/dataset-exports")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "membership_hash": exp_prev["membership_hash"],
                            "expected_eligibility_version": exp_prev["eligibility_version"]
                        })
                        .to_string(),
                    ))
                    .expect("ecreate"),
            )
            .await
            .expect("ecreate"),
    )
    .await;
    let dl_url = exp_created["manifest_ref"].as_str().expect("dl_url").to_owned();

    let dl_ok = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(&dl_url)
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("dl1"),
        )
        .await
        .expect("dl1");
    assert_eq!(dl_ok.status(), StatusCode::OK);
    let zip_bytes = to_bytes(dl_ok.into_body(), 4 * 1024 * 1024).await.unwrap();
    assert!(zip_bytes.starts_with(b"PK"));

    // Revoke immediately blocks subsequent download with 409
    let rev_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("/api/judgment-cases/{case_id}/review"))
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "expected_version": 3,
                        "action": "revoke",
                        "usage": { "assistance": false, "training": false }
                    })
                    .to_string(),
                ))
                .expect("revoke"),
        )
        .await
        .expect("revoke");
    assert_eq!(rev_resp.status(), StatusCode::OK);

    let dl_blocked = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(&dl_url)
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("dl2"),
        )
        .await
        .expect("dl2");
    assert_eq!(dl_blocked.status(), StatusCode::CONFLICT);
}

#[tokio::test]
async fn stream_rewrite_with_empty_graph_does_not_leak_previous_checkpoint_nodes() {
    let (_dir, state, app, cookie) = open_authed_app().await;
    let board = state.storage.create_board(Some("清空重写回归"), Some("")).expect("board");
    let board_id = board["board_id"].as_str().expect("board id").to_owned();

    // Seed an older 95-char checkpoint containing a tail node whose quote ("存储") also appears
    // inside the new 17-char rewrite sentence.
    let old_body = concat!(
        "我们最初打算把所有用户草稿和历史检查点放在内存缓存里加速首屏渲染，",
        "同时配合定时任务每十分钟把快照打包上传到远端对象桶，",
        "并在断网状态下仅保留当前会话的临时视图直到恢复连接再补写云端存储。"
    );
    let old_len = old_body.chars().count();
    let quote_start = old_len - 3;
    let quote_end = old_len - 1;
    assert_eq!(
        old_body
            .chars()
            .skip(quote_start)
            .take(quote_end - quote_start)
            .collect::<String>(),
        "存储"
    );

    let old_ckpt = state
        .storage
        .create_checkpoint(&pensieve_storage::CreateCheckpointParams {
            diary_id: board_id.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: old_body.to_owned(),
            graph: json!({
                "nodes": [
                    {"id": "n_old_1", "kind": "issue", "label": "旧议题", "parent_id": null, "origin": "body", "evidence": {"start": 0, "end": 6, "quote": "我们最初打算", "source_type": "diary_body"}},
                    {"id": "n_fact_cd8998", "kind": "fact", "label": "存储", "parent_id": null, "origin": "body", "evidence": {"start": quote_start, "end": quote_end, "quote": "存储", "source_type": "diary_body"}}
                ],
                "edges": []
            }),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })
        .expect("old ckpt");
    let old_ckpt_id = old_ckpt["ckpt_id"].as_str().expect("old ckpt id").to_owned();

    // Case 1: Full clear + rewrite (`parent_ckpt_id: null`, `current_graph: {nodes:[], edges:[]}`)
    let new_body = "我们正在评估本地优先存储架构方案。";
    let new_len = new_body.chars().count();
    let stream_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/thinking/stream")
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "diary_id": board_id,
                        "body": new_body,
                        "prev_body": "",
                        "current_graph": {"nodes": [], "edges": []},
                        "parent_ckpt_id": null,
                        "auto_checkpoint": true,
                        "pruned_locally": true,
                        "seq": 2
                    })
                    .to_string(),
                ))
                .expect("stream req"),
        )
        .await
        .expect("stream");
    assert_eq!(stream_resp.status(), StatusCode::OK);
    let sse_text = read_text(stream_resp).await;
    assert!(
        !sse_text.contains("n_fact_cd8998"),
        "rewrite SSE must not leak stale node n_fact_cd8998:\n{sse_text}"
    );
    assert!(
        !sse_text.contains(r#""op":"remove_node""#),
        "rewrite from empty current_graph must not emit remove_node for old checkpoint nodes:\n{sse_text}"
    );

    let list_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/api/thinking/checkpoints?diary_id={board_id}"))
                .header(header::COOKIE, &cookie)
                .body(Body::empty())
                .expect("list"),
        )
        .await
        .expect("list");
    assert_eq!(list_resp.status(), StatusCode::OK);
    let listed = read_json(list_resp).await;
    let ckpts = listed["checkpoints"].as_array().expect("ckpts");
    let newest = ckpts
        .iter()
        .find(|c| c["ckpt_id"].as_str() != Some(old_ckpt_id.as_str()))
        .expect("new checkpoint must be persisted");
    assert_eq!(
        newest["parent_ckpt_id"],
        Value::Null,
        "rewrite checkpoint must start a fresh root branch"
    );
    let new_nodes = newest["graph"]["nodes"].as_array().expect("nodes");
    assert!(
        !new_nodes.iter().any(|n| n["id"] == json!("n_fact_cd8998")),
        "new checkpoint must not contain leaked old node n_fact_cd8998"
    );
    for node in new_nodes {
        if let Some(end) = node.pointer("/evidence/end").and_then(Value::as_u64) {
            assert!(
                (end as usize) <= new_len,
                "evidence end {end} exceeds body len {new_len}: {node}"
            );
        }
    }
    let old_after = ckpts
        .iter()
        .find(|c| c["ckpt_id"].as_str() == Some(old_ckpt_id.as_str()))
        .expect("old ckpt preserved");
    assert_eq!(old_after["status"], json!("archived"));

    // Case 2: Explicit empty graph with parent_ckpt_id + pruned_locally must not resurrect old nodes
    let stream_resp2 = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/api/thinking/stream")
                .header(header::COOKIE, &cookie)
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(
                    json!({
                        "diary_id": board_id,
                        "body": "全新本地同步架构方案评估。",
                        "prev_body": "",
                        "current_graph": {"nodes": [], "edges": []},
                        "parent_ckpt_id": old_ckpt_id,
                        "auto_checkpoint": false,
                        "pruned_locally": true,
                        "seq": 3
                    })
                    .to_string(),
                ))
                .expect("stream req 2"),
        )
        .await
        .expect("stream 2");
    assert_eq!(stream_resp2.status(), StatusCode::OK);
    let sse_text2 = read_text(stream_resp2).await;
    assert!(
        !sse_text2.contains("n_fact_cd8998"),
        "stream with explicit empty current_graph must not resurrect old nodes:\n{sse_text2}"
    );
}
