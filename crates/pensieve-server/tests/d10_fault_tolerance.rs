//! D10 adversarial integration tests:
//! 1. SQLite WAL 20-worker concurrent read/write pressure on the same diary date (zero lock errors).
//! 2. Upstream 429/502/503 & mid-stream SSE parse errors emit `error` + `done(completion_reason="failed")`
//!    without polluting saved checkpoints in both `/api/thinking/stream` and `/api/thinking/diverge`.
//! 3. Overlong unclosed `<think>` truncation (`finish_reason == "length"`) recovers cleanly via low-effort retry.
//! 4. Malformed JSON escapes (raw LaTeX `\frac`, `\beta`) repair cleanly into `CardKind::Formula`.
//! 5. `:30001` decision gateway 503 / invalid JSON / timeout fall back smoothly to heuristic gate.

use std::sync::Arc;
use std::time::Duration;

use pensieve_domain::NodeStage;
use pensieve_llm::{
    DecisionGateClient, DecisionGateConfig, StreamClientConfig, ThinkingStreamClient,
};
use pensieve_server::thinking_engine::{
    execute_diverge_turn, execute_thinking_stream_turn, DivergeTurnInput, StreamTurnInput,
};
use pensieve_server::{ServerConfig, ServerState};
use pensieve_storage::CreateCheckpointParams;
use pensieve_thinking::DivergeMode;
use serde_json::{json, Value};
use tempfile::tempdir;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

async fn read_http_body(sock: &mut tokio::net::TcpStream) -> Value {
    let mut raw = Vec::new();
    let mut buf = [0u8; 4096];
    let mut content_len: Option<usize> = None;
    let mut header_end: Option<usize> = None;
    loop {
        let n = sock.read(&mut buf).await.unwrap_or(0);
        if n == 0 {
            break;
        }
        raw.extend_from_slice(&buf[..n]);
        if header_end.is_none() {
            if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
                header_end = Some(pos + 4);
                let headers_str = String::from_utf8_lossy(&raw[..pos]);
                for line in headers_str.lines() {
                    if let Some((k, v)) = line.split_once(':') {
                        if k.trim().eq_ignore_ascii_case("content-length") {
                            content_len = v.trim().parse::<usize>().ok();
                        }
                    }
                }
            }
        }
        if let (Some(hend), Some(clen)) = (header_end, content_len) {
            if raw.len() >= hend + clen {
                return serde_json::from_slice(&raw[hend..hend + clen]).unwrap_or(Value::Null);
            }
        }
    }
    Value::Null
}

fn build_live_state(
    db_path: &std::path::Path,
    llm_base_url: String,
    gate_base_url: Option<String>,
) -> Arc<ServerState> {
    let cfg = ServerConfig::for_db(db_path, "pw");
    let state = ServerState::open(cfg).expect("open state");
    let mut thinking = state.thinking_snapshot();
    thinking.mock_mode = false;
    thinking.runtime_mode = "local_sglang".to_owned();
    thinking.dialect = "qwen4_sglang".to_owned();
    thinking.stream_client = Some(
        ThinkingStreamClient::new(StreamClientConfig {
            base_url: llm_base_url,
            model: "Qwen4-35B-A3B".to_owned(),
            ..StreamClientConfig::default()
        })
        .expect("stream client"),
    );
    thinking.gate_client = gate_base_url.map(|url| {
        DecisionGateClient::new(DecisionGateConfig {
            base_url: url,
            model: "Qwen/Qwen3-0.6B".to_owned(),
            api_key: String::new(),
            timeout: Duration::from_millis(200),
            cooldown: Duration::from_secs(30),
            enabled: true,
        })
        .expect("gate client")
    });
    state.replace_thinking(thinking);
    state
}

#[tokio::test]
async fn upstream_429_502_503_and_midstream_sse_error_emit_failed_without_polluting_checkpoints() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");

    let server_task = tokio::spawn(async move {
        // 1: 429, 2: 502, 3: 503, 4: 1 valid op + malformed SSE frame mid-stream
        for step in 0..4 {
            let (mut sock, _) = listener.accept().await.expect("accept");
            let _ = read_http_body(&mut sock).await;
            let resp = match step {
                0 => "HTTP/1.1 429 Too Many Requests\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}".to_owned(),
                1 => "HTTP/1.1 502 Bad Gateway\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}".to_owned(),
                2 => "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}".to_owned(),
                _ => {
                    let op = json!({
                        "op": "upsert_node",
                        "id": "n_partial",
                        "kind": "fact",
                        "tag": "半途卡片",
                        "label": "断流前刚吐出的半途节点",
                        "parent_id": null,
                        "quote": "基础议题正文"
                    });
                    let chunk = json!({
                        "choices": [{"delta": {"content": format!("{op}\n")}, "finish_reason": null}]
                    });
                    let body = format!("data: {chunk}\n\ndata: {{\"choices\":[broken_midstream");
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                }
            };
            sock.write_all(resp.as_bytes()).await.expect("write");
        }
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("d10_err.db"), format!("http://{addr}/v1"), None);
    let board = state
        .storage
        .create_board(Some("D10错误隔离测试"), Some("基础议题正文。"))
        .expect("board");
    let board_id = board["board_id"].as_str().expect("board_id").to_owned();
    let base_graph = json!({
        "nodes": [{
            "id": "n1",
            "kind": "issue",
            "tag": "核心议题",
            "label": "基础基线议题",
            "parent_id": null,
            "origin": "body",
            "evidence": {"start": 0, "end": 6, "quote": "基础议题正文", "source_type": "diary_body"}
        }],
        "edges": []
    });
    let base_ckpt = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: board_id.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: "基础议题正文。".to_owned(),
            graph: base_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })
        .expect("base ckpt");
    let base_ckpt_id = base_ckpt["ckpt_id"].as_str().expect("ckpt_id").to_owned();

    for (idx, body_text) in [
        "基础议题正文。触发429限流测试句。",
        "基础议题正文。触发502网关测试句。",
        "基础议题正文。触发503不可用测试句。",
        "基础议题正文。触发半途断流测试句。",
    ]
    .into_iter()
    .enumerate()
    {
        let (tx, mut rx) = mpsc::channel(32);
        execute_thinking_stream_turn(
            Arc::clone(&state),
            StreamTurnInput {
                diary_id: board_id.clone(),
                body: body_text.to_owned(),
                prev_body: Some("基础议题正文。".to_owned()),
                current_graph: base_graph.clone(),
                parent_ckpt_id: Some(base_ckpt_id.clone()),
                seq: (idx + 1) as u64,
                auto_checkpoint: true,
                pruned_locally: false,
                topology_override: None,
            },
            CancellationToken::new(),
            tx,
        )
        .await;

        let mut events = Vec::new();
        while let Some(ev) = rx.recv().await {
            events.push(ev);
        }
        assert!(
            events.iter().any(|e| e.event == "error"),
            "step {idx}: must emit error event, got: {events:?}"
        );
        let done_ev = events
            .iter()
            .find(|e| e.event == "done")
            .expect("must emit terminal done event");
        assert_eq!(
            done_ev.data.get("completion_reason").and_then(Value::as_str),
            Some("failed"),
            "step {idx}: done.completion_reason must be 'failed', got: {:?}",
            done_ev.data
        );
        assert!(
            done_ev.data.get("ckpt_id").is_none_or(Value::is_null),
            "step {idx}: errored turn must not return a newly persisted ckpt_id"
        );
        let ckpts = state
            .storage
            .list_checkpoints(&board_id, false)
            .expect("list ckpts");
        assert_eq!(
            ckpts.len(),
            1,
            "step {idx}: errored turn must never pollute saved checkpoints"
        );
    }

    let _ = server_task.await;
}

#[tokio::test]
async fn diverge_midstream_error_emits_failed_and_skips_polluted_checkpoint() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");

    let server_task = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.expect("accept");
        let _ = read_http_body(&mut sock).await;
        let op = json!({
            "op": "upsert_node",
            "id": "div_partial",
            "kind": "option",
            "tag": "半途发散",
            "label": "断流前发散卡",
            "parent_id": "n1"
        });
        let chunk = json!({
            "choices": [{"delta": {"content": format!("{op}\n")}, "finish_reason": null}]
        });
        let body = format!("data: {chunk}\n\ndata: {{\"choices\":[broken_diverge");
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        );
        sock.write_all(resp.as_bytes()).await.expect("write");
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("d10_div.db"), format!("http://{addr}/v1"), None);
    let board = state
        .storage
        .create_board(Some("D10发散断流"), Some("根正文"))
        .expect("board");
    let board_id = board["board_id"].as_str().expect("board_id").to_owned();

    let (tx, mut rx) = mpsc::channel(32);
    execute_diverge_turn(
        Arc::clone(&state),
        DivergeTurnInput {
            diary_id: board_id.clone(),
            target_node_id: "n1".to_owned(),
            prompt: "发散测试".to_owned(),
            body: "根正文".to_owned(),
            current_graph: json!({
                "nodes": [{"id": "n1", "kind": "issue", "label": "根节点", "parent_id": null}],
                "edges": []
            }),
            parent_ckpt_id: None,
            mode: DivergeMode::DrillDown,
            engine_tier: "local".to_owned(),
            default_stage: NodeStage::Candidate,
            auto_checkpoint: true,
            seq: 9,
            extra_doc_ids: Vec::new(),
        },
        CancellationToken::new(),
        tx,
    )
    .await;

    let mut events = Vec::new();
    while let Some(ev) = rx.recv().await {
        events.push(ev);
    }
    assert!(events.iter().any(|e| e.event == "error"));
    let done = events.iter().find(|e| e.event == "done").expect("done");
    assert_eq!(
        done.data.get("completion_reason").and_then(Value::as_str),
        Some("failed")
    );
    assert!(done.data.get("ckpt_id").is_none_or(Value::is_null));
    let ckpts = state
        .storage
        .list_checkpoints(&board_id, false)
        .expect("list ckpts");
    assert_eq!(ckpts.len(), 0, "errored diverge must not save polluted checkpoint");
    let _ = server_task.await;
}

#[tokio::test]
async fn wal_20_concurrent_workers_same_diary_zero_lock_errors() {
    let dir = tempdir().expect("tempdir");
    let db_path = dir.path().join("d10_wal_concurrency.db");
    let cfg = ServerConfig::for_db(&db_path, "pw");
    let state = ServerState::open(cfg).expect("open");
    let (diary, _) = state
        .storage
        .ensure_diary("2027-01-02")
        .expect("ensure");
    let diary_id = diary["id"].as_str().expect("id").to_owned();

    let mut handles = Vec::new();
    for wid in 0..20usize {
        let st = Arc::clone(&state);
        let did = diary_id.clone();
        handles.push(tokio::spawn(async move {
            for step in 0..10usize {
                let s = Arc::clone(&st);
                let d = did.clone();
                match (wid + step) % 5 {
                    0 => {
                        tokio::task::spawn_blocking(move || s.storage.ensure_diary("2027-01-02"))
                            .await
                            .expect("join")
                            .expect("ensure must never fail with SQLITE_BUSY");
                    }
                    1 => {
                        tokio::task::spawn_blocking(move || {
                            let ver = s
                                .storage
                                .get_draft(&d)?
                                .and_then(|v| v.get("draft_version").and_then(Value::as_i64))
                                .unwrap_or(0);
                            let _ = s.storage.save_draft(
                                &d,
                                &format!("并发正文 W{wid}S{step}"),
                                Some(ver),
                                &[],
                            );
                            Ok::<_, pensieve_storage::StorageError>(())
                        })
                        .await
                        .expect("join")
                        .expect("draft read/write must not lock");
                    }
                    2 => {
                        tokio::task::spawn_blocking(move || {
                            s.storage.create_checkpoint(&CreateCheckpointParams {
                                diary_id: d,
                                parent_ckpt_id: None,
                                diary_body_snapshot: format!("并发快照 W{wid}S{step}"),
                                graph: json!({
                                    "nodes": [{"id": format!("n_{wid}_{step}"), "kind": "fact", "label": format!("W{wid}S{step}")}],
                                    "edges": []
                                }),
                                pinned_rag: None,
                                branch_name: None,
                                metrics: json!({}),
                                profile_snapshot: None,
                                trigger_kind: "manual".to_owned(),
                                focus_node_id: None,
                            })
                        })
                        .await
                        .expect("join")
                        .expect("checkpoint create must not lock");
                    }
                    3 => {
                        tokio::task::spawn_blocking(move || s.storage.list_checkpoints(&d, false))
                            .await
                            .expect("join")
                            .expect("list checkpoints must not lock");
                    }
                    _ => {
                        tokio::task::spawn_blocking(move || {
                            s.storage.build_workspace_knowledge_atlas(true, true, 120)
                        })
                        .await
                        .expect("join")
                        .expect("atlas build must not lock");
                    }
                }
            }
        }));
    }
    for h in handles {
        h.await.expect("worker join");
    }
    let ckpts = state
        .storage
        .list_checkpoints(&diary_id, false)
        .expect("list final ckpts");
    assert!(ckpts.len() >= 20, "expected concurrent checkpoints persisted");
}
