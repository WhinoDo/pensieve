//! Zero-gzip SSE streaming endpoints (`text/event-stream`, `Cache-Control: no-cache`,
//! instant `CancellationToken` preemption per board/diary stream key):
//! - `POST /api/thinking/stream`
//! - `POST /api/thinking/diverge`
//! - `POST /api/thinking/tour`
//! - `POST /api/thinking/card-chat`

use std::collections::HashSet;
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

use axum::body::{Body, Bytes};
use axum::extract::State;
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::post;
use axum::Router;
use futures_util::stream;
use pensieve_domain::NodeStage;
use pensieve_llm::{
    select_reasoning_profile as select_llm_profile, ChatMessage, LlmError, SseFrame, StreamRequest,
};
use pensieve_thinking::{
    build_card_chat_messages, extract_node_ancestor_path, normalize_graph_state,
    plan_structural_tour_stops, DivergeMode,
};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio_util::sync::{CancellationToken, DropGuard};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;
use crate::thinking_engine::{
    execute_diverge_turn, execute_thinking_stream_turn, DivergeTurnInput, StreamTurnInput,
    ThinkingSseEvent,
};
use crate::thinking_mock_wire::build_mock_card_chat_reply;

fn default_true() -> bool {
    true
}

fn default_seq() -> u64 {
    1
}

fn default_drill_down() -> String {
    "drill_down".to_owned()
}

fn default_local() -> String {
    "local".to_owned()
}

fn default_candidate_stage() -> String {
    "candidate".to_owned()
}

fn default_empty_graph() -> Value {
    json!({ "nodes": [], "edges": [] })
}

struct SseStreamGuard {
    state: Arc<ServerState>,
    stream_key: String,
    generation: u64,
    _cancel_guard: DropGuard,
}

impl Drop for SseStreamGuard {
    fn drop(&mut self) {
        self.state.release_stream(&self.stream_key, self.generation);
    }
}

fn build_sse_response_from_rx(
    state: Arc<ServerState>,
    stream_key: String,
    generation: u64,
    cancel: CancellationToken,
    rx: mpsc::Receiver<ThinkingSseEvent>,
) -> Response {
    let guard = SseStreamGuard {
        state,
        stream_key,
        generation,
        _cancel_guard: cancel.drop_guard(),
    };
    let byte_stream = stream::unfold((rx, guard), |(mut rx, guard)| async move {
        let ev = rx.recv().await?;
        let chunk = Bytes::from(ev.to_sse_bytes());
        Some((Ok::<Bytes, std::convert::Infallible>(chunk), (rx, guard)))
    });

    let body = Body::from_stream(byte_stream);
    let mut resp = (StatusCode::OK, body).into_response();
    let h = resp.headers_mut();
    h.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream"),
    );
    h.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    h.insert(header::CONNECTION, HeaderValue::from_static("keep-alive"));
    h.insert("x-accel-buffering", HeaderValue::from_static("no"));
    resp
}

async fn resolve_initial_graph(
    state: &ServerState,
    diary_id: &str,
    provided_graph: &Value,
    ckpt_hint: Option<&str>,
) -> Result<(Value, Option<String>), ApiError> {
    let normalized = normalize_graph_state(provided_graph);
    let has_nodes = normalized
        .get("nodes")
        .and_then(Value::as_array)
        .is_some_and(|a| !a.is_empty());
    if has_nodes {
        return Ok((normalized, ckpt_hint.map(str::to_owned)));
    }
    let storage = Arc::clone(&state.storage);
    let did = diary_id.to_owned();
    let hint = ckpt_hint.map(str::to_owned);
    tokio::task::spawn_blocking(move || -> Result<(Value, Option<String>), ApiError> {
        if let Some(ref cid) = hint {
            if let Some(ckpt) = storage.get_checkpoint(cid)? {
                if ckpt.get("diary_id").and_then(Value::as_str) == Some(did.as_str()) {
                    let g = ckpt
                        .get("graph")
                        .map(normalize_graph_state)
                        .unwrap_or_else(default_empty_graph);
                    return Ok((g, Some(cid.clone())));
                }
            }
        }
        let (tip_opt, _) = storage.get_latest_active_checkpoint(&did)?;
        if let Some(tip) = tip_opt {
            let cid = tip
                .get("ckpt_id")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let g = tip
                .get("graph")
                .map(normalize_graph_state)
                .unwrap_or_else(default_empty_graph);
            return Ok((g, cid));
        }
        Ok((normalized, None))
    })
    .await
    .map_err(|_| ApiError::internal("加载思考图谱快照异常中断"))?
}

#[derive(Debug, Deserialize)]
struct StreamRequestBody {
    diary_id: String,
    #[serde(default)]
    body: String,
    prev_body: Option<String>,
    #[serde(default = "default_empty_graph", alias = "graph")]
    current_graph: Value,
    #[serde(default, alias = "base_ckpt_id")]
    parent_ckpt_id: Option<String>,
    #[serde(default = "default_seq")]
    seq: u64,
    #[serde(default = "default_true")]
    auto_checkpoint: bool,
    #[serde(default)]
    pruned_locally: bool,
    topology_override: Option<String>,
}

async fn post_thinking_stream(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<StreamRequestBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let clean_diary = req.diary_id.trim().to_owned();
    if clean_diary.is_empty() {
        return Err(ApiError::unprocessable("diary_id 不能为空"));
    }

    let initial_graph = normalize_graph_state(&req.current_graph);
    let initial_parent = req.parent_ckpt_id.and_then(|pid| {
        let trimmed = pid.trim();
        (!trimmed.is_empty()).then(|| trimmed.to_owned())
    });

    let stream_key = format!("stream:{clean_diary}");
    let (generation, cancel) = state.preempt_stream(&stream_key);
    let cancel_for_sse = cancel.clone();
    let (tx, rx) = mpsc::channel(64);
    let state_clone = Arc::clone(&state);

    tokio::spawn(async move {
        execute_thinking_stream_turn(
            state_clone,
            StreamTurnInput {
                diary_id: clean_diary,
                body: req.body,
                prev_body: req.prev_body,
                current_graph: initial_graph,
                parent_ckpt_id: initial_parent,
                seq: req.seq,
                auto_checkpoint: req.auto_checkpoint,
                pruned_locally: req.pruned_locally,
                topology_override: req.topology_override,
            },
            cancel,
            tx,
        )
        .await;
    });

    Ok(build_sse_response_from_rx(
        state,
        stream_key,
        generation,
        cancel_for_sse,
        rx,
    ))
}

#[derive(Debug, Deserialize)]
struct DivergeRequestBody {
    diary_id: String,
    target_node_id: String,
    #[serde(default)]
    prompt: String,
    #[serde(default)]
    body: String,
    #[serde(default = "default_empty_graph")]
    current_graph: Value,
    parent_ckpt_id: Option<String>,
    base_ckpt_id: Option<String>,
    #[serde(default = "default_drill_down")]
    mode: String,
    #[serde(default = "default_local")]
    engine_tier: String,
    #[serde(default = "default_candidate_stage")]
    stage: String,
    #[serde(default)]
    auto_checkpoint: bool,
    #[serde(default = "default_seq")]
    seq: u64,
    #[serde(default)]
    extra_doc_ids: Vec<String>,
}

async fn post_thinking_diverge(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<DivergeRequestBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let clean_diary = req.diary_id.trim().to_owned();
    let clean_target = req.target_node_id.trim().to_owned();
    if clean_diary.is_empty() || clean_target.is_empty() {
        return Err(ApiError::unprocessable(
            "diary_id 与 target_node_id 不能为空",
        ));
    }
    let mode =
        DivergeMode::from_str(&req.mode).map_err(|e| ApiError::unprocessable(e.to_string()))?;
    let default_stage = match req.stage.trim() {
        "committed" => NodeStage::Committed,
        _ => {
            if mode == DivergeMode::FreePrompt && !req.prompt.trim().is_empty() {
                NodeStage::Committed
            } else {
                NodeStage::Candidate
            }
        }
    };

    let ckpt_hint = req
        .parent_ckpt_id
        .as_deref()
        .or(req.base_ckpt_id.as_deref());
    let (resolved_graph, resolved_parent) =
        resolve_initial_graph(&state, &clean_diary, &req.current_graph, ckpt_hint).await?;

    if extract_node_ancestor_path(&resolved_graph, &clean_target, 12).is_empty() {
        return Err(ApiError::not_found(format!(
            "目标节点 {clean_target} 不存在于当前画布"
        )));
    }

    let stream_key = format!("diverge:{clean_diary}:{clean_target}");
    let (generation, cancel) = state.preempt_stream(&stream_key);
    let cancel_for_sse = cancel.clone();
    let (tx, rx) = mpsc::channel(64);
    let state_clone = Arc::clone(&state);

    tokio::spawn(async move {
        execute_diverge_turn(
            state_clone,
            DivergeTurnInput {
                diary_id: clean_diary,
                target_node_id: clean_target,
                prompt: req.prompt,
                body: req.body,
                current_graph: resolved_graph,
                parent_ckpt_id: req.parent_ckpt_id.or(resolved_parent),
                mode,
                engine_tier: req.engine_tier,
                default_stage,
                auto_checkpoint: req.auto_checkpoint || default_stage == NodeStage::Committed,
                seq: req.seq,
                extra_doc_ids: req.extra_doc_ids,
            },
            cancel,
            tx,
        )
        .await;
    });

    Ok(build_sse_response_from_rx(
        state,
        stream_key,
        generation,
        cancel_for_sse,
        rx,
    ))
}

#[derive(Debug, Deserialize)]
struct TourRequestBody {
    diary_id: String,
    #[serde(default = "default_empty_graph")]
    graph: Value,
    base_ckpt_id: Option<String>,
    root_node_id: Option<String>,
    #[serde(default = "default_seq")]
    seq: u64,
}

async fn post_thinking_tour(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<TourRequestBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let (initial_graph, _) = resolve_initial_graph(
        &state,
        req.diary_id.trim(),
        &req.graph,
        req.base_ckpt_id.as_deref(),
    )
    .await?;

    let solid_count = initial_graph
        .get("nodes")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter(|n| {
                    n.get("kind").and_then(Value::as_str) != Some("ghost_question")
                        && n.get("id")
                            .and_then(Value::as_str)
                            .is_some_and(|s| !s.is_empty())
                })
                .count()
        })
        .unwrap_or(0);
    if solid_count == 0 {
        return Err(ApiError::unprocessable("当前画布暂无可导读的思考卡片"));
    }

    let stops = plan_structural_tour_stops(&initial_graph, req.root_node_id.as_deref(), 6);
    let stream_key = format!("tour:{}", req.diary_id.trim());
    let (generation, cancel) = state.preempt_stream(&stream_key);
    let cancel_for_sse = cancel.clone();
    let (tx, rx) = mpsc::channel(32);

    tokio::spawn(async move {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "tour_meta",
                data: json!({
                    "seq": req.seq,
                    "total_cards": solid_count,
                    "planned_steps": stops.len(),
                    "tier_used": "structural",
                    "fallback": false,
                    "effort": "low",
                }),
            })
            .await;

        let pace = Duration::from_millis(20);
        let mut emitted = 0usize;
        for (idx, stop) in stops.iter().enumerate() {
            if cancel.is_cancelled() {
                return;
            }
            emitted += 1;
            if tx
                .send(ThinkingSseEvent {
                    event: "tour_step",
                    data: json!({
                        "seq": req.seq,
                        "step_index": idx,
                        "kind": stop.get("kind").cloned().unwrap_or_else(|| json!("focus")),
                        "title": stop.get("title").cloned().unwrap_or_else(|| json!("导读站点")),
                        "primary_node_id": stop.get("primary_node_id").cloned().unwrap_or(Value::Null),
                        "focus_node_ids": stop.get("focus_node_ids").cloned().unwrap_or_else(|| json!([])),
                    }),
                })
                .await
                .is_err()
            {
                return;
            }
            tokio::select! {
                biased;
                () = cancel.cancelled() => return,
                () = tokio::time::sleep(pace) => {}
            }
            let narration = stop
                .get("narration")
                .and_then(Value::as_str)
                .unwrap_or("聚焦当前节点在整体思考树中的位置与推理依据。");
            let _ = tx
                .send(ThinkingSseEvent {
                    event: "tour_delta",
                    data: json!({
                        "seq": req.seq,
                        "step_index": idx,
                        "delta": narration,
                        "tok_per_sec": 120.0,
                    }),
                })
                .await;
            tokio::select! {
                biased;
                () = cancel.cancelled() => return,
                () = tokio::time::sleep(pace) => {}
            }
        }
        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: json!({
                    "seq": req.seq,
                    "steps_count": emitted,
                    "tier_used": "structural",
                    "fallback": false,
                    "tok_per_sec": 120.0,
                }),
            })
            .await;
    });

    Ok(build_sse_response_from_rx(
        state,
        stream_key,
        generation,
        cancel_for_sse,
        rx,
    ))
}

#[derive(Debug, Deserialize)]
struct CardChatBody {
    diary_id: String,
    target_node_id: String,
    question: String,
    #[serde(default)]
    body: String,
    #[serde(default = "default_empty_graph")]
    graph: Value,
    base_ckpt_id: Option<String>,
    #[serde(default)]
    history: Vec<Value>,
    #[serde(default = "default_seq")]
    seq: u64,
}

async fn post_thinking_card_chat(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<CardChatBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let clean_q = req.question.trim().to_owned();
    if clean_q.is_empty() {
        return Err(ApiError::unprocessable("提问内容不能为空"));
    }
    let (initial_graph, _) = resolve_initial_graph(
        &state,
        req.diary_id.trim(),
        &req.graph,
        req.base_ckpt_id.as_deref(),
    )
    .await?;
    let ancestor_path = extract_node_ancestor_path(&initial_graph, req.target_node_id.trim(), 12);
    let Some(target_node) = ancestor_path.last().cloned() else {
        return Err(ApiError::not_found(format!(
            "目标节点 {} 不存在于当前画布",
            req.target_node_id
        )));
    };

    let stream_key = format!("chat:{}:{}", req.diary_id.trim(), req.target_node_id.trim());
    let (generation, cancel) = state.preempt_stream(&stream_key);
    let cancel_for_sse = cancel.clone();
    let (tx, rx) = mpsc::channel(32);
    let state_clone = Arc::clone(&state);

    let path_node_ids: HashSet<String> = ancestor_path
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let mut inherited_inline_doc_ids: Vec<String> = Vec::new();
    for anc in &ancestor_path {
        if let Some(arr) = anc.get("ref_doc_ids").and_then(Value::as_array) {
            for item in arr {
                if let Some(did) = item.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    if !inherited_inline_doc_ids.iter().any(|x| x == did) {
                        inherited_inline_doc_ids.push(did.to_owned());
                    }
                }
            }
        }
    }
    let target_label_for_search = target_node
        .get("label")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();

    tokio::spawn(async move {
        let storage = Arc::clone(&state_clone.storage);
        let did = req.diary_id.clone();
        let q_search = format!("{clean_q} {target_label_for_search}");
        let (prof, refs, chunks, inherited_doc_count) = tokio::task::spawn_blocking(move || {
            let p = storage.compile_personal_profile_block().unwrap_or_default();
            let all_b = storage.list_node_references(&did, None).unwrap_or_default();
            let b: Vec<Value> = all_b
                .into_iter()
                .filter(|r| {
                    r.get("node_id")
                        .and_then(Value::as_str)
                        .is_some_and(|nid| path_node_ids.contains(nid))
                })
                .collect();
            let mut ids = inherited_inline_doc_ids;
            for r in &b {
                if let Some(d) = r.get("doc_id").and_then(Value::as_str) {
                    if !ids.iter().any(|x| x == d) {
                        ids.push(d.to_owned());
                    }
                }
            }
            let cnt = ids.len();
            let c = storage
                .retrieve_reference_chunks(&ids, &q_search, 4)
                .unwrap_or_default();
            (p, b, c, cnt)
        })
        .await
        .unwrap_or_default();

        let citations: Vec<Value> = chunks
            .iter()
            .filter_map(|c| {
                let doc_id = c.get("doc_id")?.as_str()?.trim();
                let cs = c.get("char_start").and_then(Value::as_i64).unwrap_or(0);
                let ce = c.get("char_end").and_then(Value::as_i64).unwrap_or(0);
                if doc_id.is_empty() || ce <= cs {
                    return None;
                }
                let snippet: String = c
                    .get("chunk_text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .chars()
                    .take(180)
                    .collect();
                Some(json!({
                    "chunk_id": c.get("chunk_id").and_then(Value::as_str).unwrap_or(""),
                    "doc_id": doc_id,
                    "doc_title": c.get("doc_title").and_then(Value::as_str).unwrap_or("未命名文献"),
                    "heading": c.get("heading").and_then(Value::as_str).unwrap_or(""),
                    "char_start": cs,
                    "char_end": ce,
                    "snippet": snippet,
                    "score": c.get("score").and_then(Value::as_f64).unwrap_or(0.0),
                }))
            })
            .collect();

        let thinking = state_clone.thinking_snapshot();
        let _ = tx
            .send(ThinkingSseEvent {
                event: "chat_meta",
                data: json!({
                    "seq": req.seq,
                    "target_node_id": req.target_node_id,
                    "tier_used": thinking.runtime_mode,
                    "fallback": false,
                    "effort": "low",
                    "ref_count": inherited_doc_count,
                    "chunk_hits": chunks.len(),
                    "citations": citations,
                    "read_only": true,
                }),
            })
            .await;

        let mut chars_emitted = 0usize;
        if let Some(ref client) = thinking.stream_client {
            if let Ok(msgs) = build_card_chat_messages(
                &initial_graph,
                req.target_node_id.trim(),
                &clean_q,
                &req.body,
                &req.history,
                (!prof.is_empty()).then_some(prof.as_str()),
                &refs,
                &chunks,
            ) {
                let chat_msgs: Vec<ChatMessage> = msgs
                    .iter()
                    .filter_map(|m| {
                        Some(ChatMessage {
                            role: m.get("role")?.as_str()?.to_owned(),
                            content: m.get("content")?.as_str()?.to_owned(),
                        })
                    })
                    .collect();
                let sreq = StreamRequest {
                    messages: chat_msgs,
                    profile: select_llm_profile(3, 0.85, false),
                    response_format: None,
                    chat_template_kwargs_override: None,
                    thinking_budget_override: None,
                };
                match client.stream_frames(&sreq, cancel.clone()).await {
                    Ok(mut frame_rx) => {
                        while let Some(frame_res) = frame_rx.recv().await {
                            match frame_res {
                                Ok(SseFrame::Delta(d)) => {
                                    if let Some(c) = d.content.filter(|s| !s.is_empty()) {
                                        chars_emitted += c.chars().count();
                                        if tx
                                            .send(ThinkingSseEvent {
                                                event: "chat_delta",
                                                data: json!({ "seq": req.seq, "delta": c, "tok_per_sec": 95.0 }),
                                            })
                                            .await
                                            .is_err()
                                        {
                                            return;
                                        }
                                    }
                                }
                                Ok(SseFrame::Done) => break,
                                Err(LlmError::Cancelled) => return,
                                Err(err) => {
                                    let _ = tx
                                        .send(ThinkingSseEvent {
                                            event: "error",
                                            data: json!({ "seq": req.seq, "message": err.to_string() }),
                                        })
                                        .await;
                                    break;
                                }
                            }
                        }
                    }
                    Err(LlmError::Cancelled) => return,
                    Err(err) => {
                        let _ = tx
                            .send(ThinkingSseEvent {
                                event: "error",
                                data: json!({ "seq": req.seq, "message": err.to_string() }),
                            })
                            .await;
                    }
                }
            }
        } else if !cancel.is_cancelled() {
            let reply = build_mock_card_chat_reply(
                &initial_graph,
                &ancestor_path,
                &target_node,
                &clean_q,
                &req.body,
                &citations,
            );
            chars_emitted = reply.chars().count();
            let step_delay = thinking.mock_engine.step_delay();
            if !step_delay.is_zero() {
                tokio::select! {
                    biased;
                    () = cancel.cancelled() => return,
                    () = tokio::time::sleep(step_delay) => {}
                }
            }
            if tx
                .send(ThinkingSseEvent {
                    event: "chat_delta",
                    data: json!({ "seq": req.seq, "delta": reply, "tok_per_sec": 140.0 }),
                })
                .await
                .is_err()
            {
                return;
            }
        }

        if cancel.is_cancelled() {
            return;
        }

        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: json!({
                    "seq": req.seq,
                    "chars": chars_emitted,
                    "read_only": true,
                }),
            })
            .await;
    });

    Ok(build_sse_response_from_rx(
        state,
        stream_key,
        generation,
        cancel_for_sse,
        rx,
    ))
}

pub(crate) fn sse_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/thinking/stream", post(post_thinking_stream))
        .route("/api/thinking/diverge", post(post_thinking_diverge))
        .route("/api/thinking/tour", post(post_thinking_tour))
        .route("/api/thinking/card-chat", post(post_thinking_card_chat))
}
