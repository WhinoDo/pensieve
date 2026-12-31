//! Integration regression tests for P0 + P1 real-GPU optimizations:
//! 1. Primary thinking stream attaches lean `H1-a` XGrammar `response_format` (`thinking_graph_ops` / `thinking_graph_ops_reconcile`).
//! 2. Incomplete trailing half-clauses short-circuit before calling `:30000`.
//! 3. Pure whitespace / Emoji-ZWJ cosmetic edits hit `fast_path_cosmetic` skipping both `:30001` & `:30000`.
//! 4. Long-CoT `finish_reason == "length"` truncation with 0 ops retries once at `effort = "low"`.

use std::sync::{Arc, Mutex};

use pensieve_domain::NodeStage;
use pensieve_llm::{StreamClientConfig, ThinkingStreamClient};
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

async fn read_http_json_body(sock: &mut tokio::net::TcpStream) -> Value {
    let mut raw = Vec::new();
    let mut buf = [0u8; 4096];
    let mut content_len: Option<usize> = None;
    let mut header_end: Option<usize> = None;
    loop {
        let n = sock.read(&mut buf).await.expect("read");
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
                let body = &raw[hend..hend + clen];
                return serde_json::from_slice(body).expect("json body");
            }
        }
    }
    Value::Null
}

fn build_live_state(db_path: &std::path::Path, llm_base_url: String) -> Arc<ServerState> {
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
    state.replace_thinking(thinking);
    state
}

#[tokio::test]
async fn primary_stream_attaches_xgrammar_schema_and_retries_length_truncation() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let captured_reqs: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let cap_clone = Arc::clone(&captured_reqs);

    let server_task = tokio::spawn(async move {
        // Request 1: truncated with finish_reason="length" and empty content
        let (mut s1, _) = listener.accept().await.expect("accept 1");
        let body1 = read_http_json_body(&mut s1).await;
        cap_clone.lock().expect("lock").push(body1);
        let sse1 = concat!(
            "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"很长的思考过程\"},\"finish_reason\":null}]}\n\n",
            "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"length\"}]}\n\n",
            "data: [DONE]\n\n"
        );
        let resp1 = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            sse1.len(),
            sse1
        );
        s1.write_all(resp1.as_bytes()).await.expect("write 1");

        // Request 2 (automatic bounded retry): returns valid XGrammar JSON op
        let (mut s2, _) = listener.accept().await.expect("accept 2");
        let body2 = read_http_json_body(&mut s2).await;
        cap_clone.lock().expect("lock").push(body2);
        let content_json = r#"{"topology":"tradeoff_decision","anchor_parent_id":null,"active_topic":"存储选型","is_new_topic":true,"ops":[{"op":"upsert_node","id":"n1","kind":"issue","tag":"架构选型","icon":"🧭","label":"本地存储引擎选型","parent_id":null,"quote":"对比 SQLite 与 DuckDB 的写入并发与分析性能"}]}"#;
        let sse2 = format!(
            "data: {}\n\ndata: {{\"choices\":[{{\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\n\ndata: [DONE]\n\n",
            json!({"choices": [{"delta": {"content": content_json}, "finish_reason": null}]})
        );
        let resp2 = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            sse2.len(),
            sse2
        );
        s2.write_all(resp2.as_bytes()).await.expect("write 2");
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("p0.db"), format!("http://{addr}/v1"));
    let (tx, mut rx) = mpsc::channel(32);

    execute_thinking_stream_turn(
        state,
        StreamTurnInput {
            diary_id: "board-p0-retry".to_owned(),
            body: "对比 SQLite 与 DuckDB 的写入并发与分析性能，权衡离线体积与事务风险。".to_owned(),
            prev_body: None,
            current_graph: json!({ "nodes": [], "edges": [] }),
            parent_ckpt_id: None,
            seq: 1,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx,
    )
    .await;
    server_task.await.expect("server join");

    let mut events = Vec::new();
    while let Some(ev) = rx.recv().await {
        events.push(ev);
    }

    let reqs = captured_reqs.lock().expect("lock");
    assert_eq!(
        reqs.len(),
        2,
        "expected initial pass + 1 length-truncation retry"
    );
    assert_eq!(
        reqs[0]["response_format"]["json_schema"]["name"],
        json!("thinking_graph_ops")
    );
    assert_eq!(
        reqs[1]["response_format"]["json_schema"]["name"],
        json!("thinking_graph_ops")
    );
    assert_eq!(reqs[1]["reasoning_effort"], json!("low"));
    assert!(reqs[1]["messages"]
        .as_array()
        .and_then(|a| a.last())
        .and_then(|m| m["content"].as_str())
        .is_some_and(|s| s.contains("[重试约束]")));

    let op_events: Vec<_> = events.iter().filter(|e| e.event == "graph_op").collect();
    assert_eq!(op_events.len(), 1);
    assert_eq!(op_events[0].data["op"]["id"], json!("n1"));
    assert!(events
        .iter()
        .any(|e| e.event == "done" && e.data["ops_count"] == json!(1)));
}

#[tokio::test]
async fn incomplete_trailing_clause_and_cosmetic_emoji_short_circuit_without_llm_call() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let hits = Arc::new(Mutex::new(0usize));
    let hits_clone = Arc::clone(&hits);
    let guard_task = tokio::spawn(async move {
        while let Ok((_sock, _)) = listener.accept().await {
            *hits_clone.lock().expect("lock") += 1;
        }
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("p1.db"), format!("http://{addr}/v1"));

    // 1. Dangling incomplete clause short-circuits before `:30000`
    let (tx1, mut rx1) = mpsc::channel(16);
    execute_thinking_stream_turn(
        Arc::clone(&state),
        StreamTurnInput {
            diary_id: "board-p1-clause".to_owned(),
            body: "我们准备把核心状态迁移到".to_owned(),
            prev_body: None,
            current_graph: json!({ "nodes": [], "edges": [] }),
            parent_ckpt_id: None,
            seq: 1,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx1,
    )
    .await;
    let mut evs1 = Vec::new();
    while let Some(ev) = rx1.recv().await {
        evs1.push(ev);
    }
    assert!(evs1
        .iter()
        .any(|e| e.event == "gate" && e.data["should_update"] == json!(false)));
    assert!(evs1
        .iter()
        .any(|e| e.event == "done" && e.data["ops_count"] == json!(0)));

    // 2. Cosmetic whitespace / Emoji-ZWJ edit hits Fast Path A0 skipping `:30001` & `:30000`
    let base_graph = json!({
        "nodes": [{ "id": "n1", "kind": "fact", "label": "首句完成", "parent_id": null, "origin": "body" }],
        "edges": []
    });
    let ckpt = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: "board-p1-cosmetic".to_owned(),
            parent_ckpt_id: None,
            diary_body_snapshot: "第一阶段已经完成验证。".to_owned(),
            graph: base_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })
        .expect("seed ckpt");
    let ckpt_id = ckpt["ckpt_id"].as_str().expect("ckpt_id").to_owned();

    let (tx2, mut rx2) = mpsc::channel(16);
    execute_thinking_stream_turn(
        Arc::clone(&state),
        StreamTurnInput {
            diary_id: "board-p1-cosmetic".to_owned(),
            body: "第一阶段已经完成验证。  🎉👨‍👩‍👧‍👦\n".to_owned(),
            prev_body: None,
            current_graph: base_graph,
            parent_ckpt_id: Some(ckpt_id),
            seq: 2,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx2,
    )
    .await;
    let mut evs2 = Vec::new();
    while let Some(ev) = rx2.recv().await {
        evs2.push(ev);
    }
    assert!(evs2.iter().any(|e| {
        e.event == "gate"
            && e.data["should_update"] == json!(false)
            && e.data["gate_source"] == json!("fast_path_cosmetic")
            && e.data["effort"] == json!("off")
    }));
    assert!(evs2
        .iter()
        .any(|e| e.event == "done" && e.data["ops_count"] == json!(0)));

    assert_eq!(
        *hits.lock().expect("lock"),
        0,
        "neither incomplete clause nor cosmetic edit may invoke :30000"
    );
    guard_task.abort();
}

#[tokio::test]
async fn deletion_reconcile_uses_reconcile_schema_and_blocks_non_body_removal() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let captured_reqs: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let cap_clone = Arc::clone(&captured_reqs);

    let server_task = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.expect("accept");
        let req_body = read_http_json_body(&mut sock).await;
        cap_clone.lock().expect("lock").push(req_body);
        // Malicious/hallucinated LLM response attempts to remove `div1` (ai_diverged), overwrite
        // `ref1` (reference), AND legitimately remove `b2` (body).
        let content_json = r#"{"topology":"free_reflection","anchor_parent_id":"b1","active_topic":"架构复盘","is_new_topic":false,"ops":[{"op":"remove_node","id":"div1"},{"op":"upsert_node","id":"ref1","kind":"fact","tag":"篡改","icon":"⚠️","label":"试图覆写文献卡","parent_id":"b1","quote":"保留第一段核心结论"},{"op":"remove_node","id":"b2"}]}"#;
        let sse = format!(
            "data: {}\n\ndata: {{\"choices\":[{{\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\n\ndata: [DONE]\n\n",
            json!({"choices": [{"delta": {"content": content_json}, "finish_reason": null}]})
        );
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            sse.len(),
            sse
        );
        sock.write_all(resp.as_bytes()).await.expect("write");
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("c1.db"), format!("http://{addr}/v1"));
    let prev_body =
        "保留第一段核心结论。这一段原本讨论临时过渡方案与旧版兼容脚本细节，现在决定全部删除。";
    let curr_body = "保留第一段核心结论。";
    let graph = json!({
        "nodes": [
            { "id": "b1", "kind": "issue", "label": "核心结论", "parent_id": null, "origin": "body", "evidence": { "start": 0, "end": 9, "quote": "保留第一段核心结论", "source_type": "diary_body" } },
            { "id": "b2", "kind": "fact", "label": "旧版兼容细节", "parent_id": "b1", "origin": "body" },
            { "id": "div1", "kind": "con", "label": "AI发散质疑点", "parent_id": "b1", "origin": "ai_diverged" },
            { "id": "ref1", "kind": "fact", "label": "外部文献依据", "parent_id": "b1", "origin": "reference" }
        ],
        "edges": []
    });
    let ckpt = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: "board-c1".to_owned(),
            parent_ckpt_id: None,
            diary_body_snapshot: prev_body.to_owned(),
            graph: graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })
        .expect("seed ckpt");
    let ckpt_id = ckpt["ckpt_id"].as_str().expect("ckpt_id").to_owned();

    let (tx, mut rx) = mpsc::channel(32);
    execute_thinking_stream_turn(
        state,
        StreamTurnInput {
            diary_id: "board-c1".to_owned(),
            body: curr_body.to_owned(),
            prev_body: None,
            current_graph: graph,
            parent_ckpt_id: Some(ckpt_id),
            seq: 2,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx,
    )
    .await;
    server_task.await.expect("join");

    let mut events = Vec::new();
    while let Some(ev) = rx.recv().await {
        events.push(ev);
    }

    let reqs = captured_reqs.lock().expect("lock");
    assert_eq!(reqs.len(), 1);
    assert_eq!(
        reqs[0]["response_format"]["json_schema"]["name"],
        json!("thinking_graph_ops_reconcile")
    );

    let done_graph = events
        .iter()
        .find(|e| e.event == "done")
        .map(|e| &e.data["graph"])
        .expect("done event");
    let nodes = done_graph["nodes"].as_array().expect("nodes");
    assert!(nodes.iter().any(|n| n["id"] == json!("b1")));
    assert!(!nodes.iter().any(|n| n["id"] == json!("b2")));
    assert!(
        nodes.iter().any(|n| n["id"] == json!("div1")),
        "ai_diverged node must survive LLM remove_node"
    );
    let ref_node = nodes
        .iter()
        .find(|n| n["id"] == json!("ref1"))
        .expect("reference node must survive");
    assert_eq!(ref_node["label"], json!("外部文献依据"));
    assert_eq!(ref_node["origin"], json!("reference"));
}

#[tokio::test]
async fn diverge_enforces_min_items_deep_budget_protects_body_ids_and_promotes_reference_origin() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let captured_reqs: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let cap_clone = Arc::clone(&captured_reqs);

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("h1_h2.db"), format!("http://{addr}/v1"));

    // Import an inbox document and attach it to target node `n1` so `load_board_reference_lookup`
    // resolves exact `source_doc_id` evidence offsets during divergence.
    let doc_text =
        "SGLang RadixAttention 依赖逐字节一致的前缀缓存块，任何非末尾改写都会触发 KV 失效。";
    let docs_in = vec![json!({
        "title": "RadixAttention 机制笔记",
        "content": doc_text,
        "source_kind": "paste",
        "source_path": "radix.md"
    })];
    let preview = state
        .storage
        .preview_documents(&docs_in)
        .expect("preview doc");
    let content_hash = preview["content_hash"].as_str().expect("hash");
    state
        .storage
        .apply_documents(&docs_in, content_hash, &[0], Some("sidecar"))
        .expect("apply doc");
    let listed = state.storage.list_inbox(None).expect("list inbox");
    let doc_id = listed["documents"][0]["id"]
        .as_str()
        .expect("doc_id")
        .to_owned();
    state
        .storage
        .attach_reference_to_node(
            "board-div-h1",
            "n1",
            &doc_id,
            "attached_ref",
            None,
            None,
            None,
        )
        .expect("attach ref");

    let doc_id_for_srv = doc_id.clone();
    let server_task = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.expect("accept");
        let req_body = read_http_json_body(&mut sock).await;
        cap_clone.lock().expect("lock").push(req_body);
        // Attempt both an illegal overwrite of existing body node `n1` AND a valid reference-backed
        // diverged child `d_ref_1`.
        let payload = json!({
            "focus_angle": "验证前缀缓存失效风险",
            "ops": [
                {
                    "op": "upsert_node",
                    "id": "n1",
                    "kind": "fact",
                    "tag": "篡改",
                    "icon": "⚠️",
                    "label": "非法覆写父节点",
                    "parent_id": "n1"
                },
                {
                    "op": "upsert_node",
                    "id": "d_ref_1",
                    "kind": "con",
                    "tag": "缓存风险",
                    "icon": "⚠️",
                    "label": "非末尾改写导致 KV 失效",
                    "parent_id": "n1",
                    "quote": "任何非末尾改写都会触发 KV 失效",
                    "source_doc_id": doc_id_for_srv
                }
            ]
        });
        let sse = format!(
            "data: {}\n\ndata: {{\"choices\":[{{\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\n\ndata: [DONE]\n\n",
            json!({"choices": [{"delta": {"content": payload.to_string()}, "finish_reason": null}]})
        );
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            sse.len(),
            sse
        );
        sock.write_all(resp.as_bytes()).await.expect("write");
    });

    let graph = json!({
        "nodes": [
            { "id": "n1", "kind": "issue", "label": "前缀缓存优化方案", "parent_id": null, "origin": "body" }
        ],
        "edges": []
    });
    let (tx, mut rx) = mpsc::channel(32);
    execute_diverge_turn(
        state,
        DivergeTurnInput {
            diary_id: "board-div-h1".to_owned(),
            target_node_id: "n1".to_owned(),
            prompt: "挑战该方案的缓存失效边界".to_owned(),
            body: "前缀缓存优化方案".to_owned(),
            current_graph: graph,
            parent_ckpt_id: None,
            mode: DivergeMode::Challenge,
            engine_tier: "local".to_owned(),
            default_stage: NodeStage::Candidate,
            auto_checkpoint: false,
            seq: 9,
            extra_doc_ids: Vec::new(),
        },
        CancellationToken::new(),
        tx,
    )
    .await;
    server_task.await.expect("join");

    let mut events = Vec::new();
    while let Some(ev) = rx.recv().await {
        events.push(ev);
    }

    let reqs = captured_reqs.lock().expect("lock");
    assert_eq!(reqs.len(), 1);
    assert_eq!(
        reqs[0]["response_format"]["json_schema"]["name"],
        json!("thinking_node_divergence_ops")
    );
    assert_eq!(
        reqs[0]["response_format"]["json_schema"]["schema"]["properties"]["ops"]["minItems"],
        json!(1)
    );
    assert_eq!(reqs[0]["reasoning_effort"], json!("high"));
    assert_eq!(reqs[0]["custom_params"]["thinking_budget"], json!(768));

    assert!(events.iter().any(|e| {
        e.event == "diverge_meta"
            && e.data["effort"] == json!("high")
            && e.data["ref_count"] == json!(1)
    }));

    let done_graph = events
        .iter()
        .find(|e| e.event == "done")
        .map(|e| &e.data["graph"])
        .expect("done event");
    let nodes = done_graph["nodes"].as_array().expect("nodes");
    let n1 = nodes.iter().find(|n| n["id"] == json!("n1")).expect("n1");
    assert_eq!(
        n1["label"],
        json!("前缀缓存优化方案"),
        "existing body node n1 must never be overwritten by diverge"
    );
    let d_ref = nodes
        .iter()
        .find(|n| n["id"] == json!("d_ref_1"))
        .expect("d_ref_1");
    assert_eq!(
        d_ref["origin"],
        json!("reference"),
        "validated source_doc_id quote must promote origin to reference"
    );
    assert_eq!(d_ref["evidence"]["source_type"], json!("inbox_doc"));
    assert_eq!(d_ref["evidence"]["source_id"], json!(doc_id));
}

#[tokio::test]
async fn stream_coalesces_continuation_streams_sidecar_rag_concurrently_and_auto_titles_untitled_board(
) {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let captured_reqs: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
    let cap_clone = Arc::clone(&captured_reqs);

    let server_task = tokio::spawn(async move {
        for _ in 0..2 {
            let (mut sock, _) = listener.accept().await.expect("accept");
            let req_body = read_http_json_body(&mut sock).await;
            cap_clone.lock().expect("lock").push(req_body);

            // Delay primary response 90ms so concurrent SQLite sidecar RAG finishes first and
            // streams `event: rag_hint` while `:30000` is still prefilling.
            tokio::time::sleep(std::time::Duration::from_millis(90)).await;

            let payload = json!({
                "topology": "tradeoff_decision",
                "anchor_parent_id": null,
                "active_topic": "核心议题：Rust 异步调度选型。",
                "is_new_topic": false,
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n_ext",
                        "kind": "fact",
                        "tag": "调度架构",
                        "icon": "⚡",
                        "label": "采用 Tokio 异步调度",
                        "parent_id": null,
                        "quote": "异步调度"
                    },
                    {
                        "op": "upsert_node",
                        "id": "n_child",
                        "kind": "pro",
                        "tag": "并发优势",
                        "icon": "✅",
                        "label": "对比传统线程更省内存",
                        "parent_id": "n_ext",
                        "quote": "对比传统线程更省内存"
                    }
                ]
            });
            let sse = format!(
                "data: {}\n\ndata: {{\"choices\":[{{\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\n\ndata: [DONE]\n\n",
                json!({"choices": [{"delta": {"content": payload.to_string()}, "finish_reason": null}]})
            );
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                sse.len(),
                sse
            );
            sock.write_all(resp.as_bytes()).await.expect("write");
        }
    });

    let dir = tempdir().expect("tempdir");
    let state = build_live_state(&dir.path().join("align3.db"), format!("http://{addr}/v1"));

    // Seed an unpinned inbox document containing a canary phrase matching the board body.
    let canary = "CANARY_CONCURRENT_SIDECAR_99";
    let docs_in = vec![json!({
        "title": "Tokio 调度基准记录",
        "content": format!("关于 Tokio 异步调度与线程内存开销的对比实证（{canary}）。"),
        "source_kind": "paste",
        "source_path": "tokio_bench.md"
    })];
    let preview = state
        .storage
        .preview_documents(&docs_in)
        .expect("preview doc");
    state
        .storage
        .apply_documents(
            &docs_in,
            preview["content_hash"].as_str().expect("hash"),
            &[0],
            Some("sidecar"),
        )
        .expect("apply doc");

    let untitled = state
        .storage
        .create_board(None, None)
        .expect("create untitled board");
    let untitled_id = untitled["board_id"].as_str().expect("board_id").to_owned();
    let named = state
        .storage
        .create_board(Some("手写固定标题"), None)
        .expect("create named board");
    let named_id = named["board_id"].as_str().expect("board_id").to_owned();

    let prev_body = "采用 Tokio";
    let curr_body = "采用 Tokio 异步调度，对比传统线程更省内存，参考历史实证。";
    let seed_graph = json!({
        "nodes": [{
            "id": "n1",
            "kind": "fact",
            "label": "采用 Tokio",
            "parent_id": null,
            "origin": "body",
            "evidence": { "start": 0, "end": 8, "quote": "采用 Tokio", "source_type": "diary_body" }
        }],
        "edges": []
    });
    let ckpt_u = state
        .storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: untitled_id.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: prev_body.to_owned(),
            graph: seed_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({}),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })
        .expect("seed untitled ckpt");

    // 1. Run on untitled board
    let (tx1, mut rx1) = mpsc::channel(32);
    execute_thinking_stream_turn(
        Arc::clone(&state),
        StreamTurnInput {
            diary_id: untitled_id.clone(),
            body: curr_body.to_owned(),
            prev_body: None,
            current_graph: seed_graph.clone(),
            parent_ckpt_id: ckpt_u["ckpt_id"].as_str().map(str::to_owned),
            seq: 1,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx1,
    )
    .await;
    let mut evs1 = Vec::new();
    while let Some(ev) = rx1.recv().await {
        evs1.push(ev);
    }

    // 1a. Concurrent sidecar RAG: emitted as `rag_hint` (`pinned: false`) BEFORE `graph_op`,
    //     and canary never leaked into `:30000` prompt!
    let first_rag_idx = evs1
        .iter()
        .position(|e| e.event == "rag_hint")
        .expect("expected rag_hint event");
    let first_op_idx = evs1
        .iter()
        .position(|e| e.event == "graph_op")
        .expect("expected graph_op event");
    assert!(
        first_rag_idx < first_op_idx,
        "concurrent sidecar rag_hint should arrive while :30000 is still prefilling"
    );
    assert_eq!(evs1[first_rag_idx].data["hint"]["pinned"], json!(false));
    assert!(evs1[first_rag_idx].data["hint"]["ref_id"].as_str().is_some());

    // 1b. Coalescer merged `n_ext` in-place onto `n1` and remapped `n_child.parent_id` -> `n1`.
    let done1 = evs1.iter().find(|e| e.event == "done").expect("done 1");
    let nodes1 = done1.data["graph"]["nodes"].as_array().expect("nodes");
    assert!(!nodes1.iter().any(|n| n["id"] == json!("n_ext")));
    let n1 = nodes1.iter().find(|n| n["id"] == json!("n1")).expect("n1");
    assert_eq!(n1["evidence"]["quote"], json!("采用 Tokio 异步调度"));
    let n_child = nodes1
        .iter()
        .find(|n| n["id"] == json!("n_child"))
        .expect("n_child");
    assert_eq!(n_child["parent_id"], json!("n1"));

    // 1c. Auto-titled untitled board atomically in DB + `done.board_title`.
    assert_eq!(done1.data["board_title"], json!("Rust 异步调度选型"));
    let fetched_u = state.storage.get_board(&untitled_id).expect("get untitled");
    assert_eq!(fetched_u["title"], json!("Rust 异步调度选型"));

    // 2. Run on user-renamed board: must NEVER overwrite "手写固定标题"
    let (tx2, mut rx2) = mpsc::channel(32);
    execute_thinking_stream_turn(
        Arc::clone(&state),
        StreamTurnInput {
            diary_id: named_id.clone(),
            body: curr_body.to_owned(),
            prev_body: None,
            current_graph: seed_graph,
            parent_ckpt_id: None,
            seq: 2,
            auto_checkpoint: false,
            pruned_locally: false,
            topology_override: None,
        },
        CancellationToken::new(),
        tx2,
    )
    .await;
    let mut evs2 = Vec::new();
    while let Some(ev) = rx2.recv().await {
        evs2.push(ev);
    }
    server_task.await.expect("join");

    let done2 = evs2.iter().find(|e| e.event == "done").expect("done 2");
    assert!(
        done2.data.get("board_title").is_none(),
        "user-renamed board must not emit auto board_title"
    );
    let fetched_n = state.storage.get_board(&named_id).expect("get named");
    assert_eq!(fetched_n["title"], json!("手写固定标题"));

    // Verify canary never entered any `:30000` primary LLM request.
    let reqs = captured_reqs.lock().expect("lock");
    assert_eq!(reqs.len(), 2);
    for r in reqs.iter() {
        assert!(
            !r.to_string().contains(canary),
            "unpinned sidecar RAG canary leaked into primary :30000 prompt!"
        );
    }
}
