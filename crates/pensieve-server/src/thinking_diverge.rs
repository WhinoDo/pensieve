//! Localized node divergence execution (`execute_diverge_turn`) preserving `body`-origin siblings.

use std::collections::{BTreeMap, HashSet};
use std::sync::Arc;

use pensieve_domain::{CardKind, NodeOrigin, NodeStage};
use pensieve_llm::{
    select_reasoning_profile as select_llm_profile, DivergeMode as MockDivergeMode,
    DivergeRequest as MockDivergeRequest, LlmError, MockReferenceChunk, SseFrame, StreamRequest,
};
use pensieve_storage::{CreateCheckpointParams, RetractNoisePruneParams};
use pensieve_thinking::{
    apply_graph_op, build_divergence_response_format, build_node_divergence_messages,
    extract_node_ancestor_path, normalize_graph_state, DivergeMode, NdjsonGraphOpParser,
};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::state::ServerState;
use crate::thinking_engine::{mock_op_to_wire_json, values_to_chat_messages, ThinkingSseEvent};

#[derive(Debug, Clone)]
pub struct DivergeTurnInput {
    pub diary_id: String,
    pub target_node_id: String,
    pub prompt: String,
    pub body: String,
    pub current_graph: Value,
    pub parent_ckpt_id: Option<String>,
    pub mode: DivergeMode,
    pub engine_tier: String,
    pub default_stage: NodeStage,
    pub auto_checkpoint: bool,
    pub seq: u64,
    pub extra_doc_ids: Vec<String>,
}

const DIVERGE_DEEP_THINKING_BUDGET: u32 = 768;

/// Selects mode-aware reasoning effort & optional `Qwen4` thinking budget for localized divergence,
/// matching `server/thinking_service.py::iter_diverge_node_events` while tightening deep modes
/// (`challenge` / `broad_explore`) to `thinking_budget = 768` to prevent >120s long-CoT tails.
#[must_use]
pub(crate) fn select_diverge_profile(
    mode: DivergeMode,
    default_stage: NodeStage,
) -> (pensieve_llm::ReasoningProfile, Option<u32>) {
    match mode {
        DivergeMode::FreePrompt if default_stage == NodeStage::Committed => {
            (select_llm_profile(2, 0.90, false), None)
        }
        DivergeMode::Challenge | DivergeMode::BroadExplore => (
            select_llm_profile(5, 0.72, false),
            Some(DIVERGE_DEEP_THINKING_BUDGET),
        ),
        DivergeMode::DrillDown | DivergeMode::Actionize | DivergeMode::FreePrompt => {
            (select_llm_profile(3, 0.88, false), None)
        }
    }
}

/// Runs localized node divergence without mutating `body`-origin sibling nodes.
pub async fn execute_diverge_turn(
    state: Arc<ServerState>,
    input: DivergeTurnInput,
    cancel: CancellationToken,
    tx: mpsc::Sender<ThinkingSseEvent>,
) {
    let mut working_graph = normalize_graph_state(&input.current_graph);
    let ancestor_path = extract_node_ancestor_path(&working_graph, &input.target_node_id, 6);
    let Some(target_node) = ancestor_path.last().cloned() else {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "error",
                data: json!({
                    "seq": input.seq,
                    "message": format!("目标节点 {} 不存在", input.target_node_id),
                }),
            })
            .await;
        return;
    };
    let target_label = target_node
        .get("label")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let target_kind = target_node
        .get("kind")
        .cloned()
        .and_then(|v| serde_json::from_value::<CardKind>(v).ok())
        .unwrap_or(CardKind::Fact);

    let thinking = state.thinking_snapshot();
    let use_deep = matches!(input.engine_tier.as_str(), "deep_api" | "auto")
        && thinking.deep_stream_client.is_some();
    let tier_used = if thinking.mock_mode {
        "mock"
    } else if use_deep {
        "deep_api"
    } else {
        "local"
    };

    let storage_ref = Arc::clone(&state.storage);
    let did_ref = input.diary_id.clone();
    let extra_ids = input.extra_doc_ids.clone();
    let path_node_ids: HashSet<String> = ancestor_path
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let mut path_inline_doc_ids: Vec<String> = Vec::new();
    for anc in &ancestor_path {
        if let Some(arr) = anc.get("ref_doc_ids").and_then(Value::as_array) {
            for item in arr {
                if let Some(did) = item.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    if !path_inline_doc_ids.iter().any(|x| x == did) {
                        path_inline_doc_ids.push(did.to_owned());
                    }
                }
            }
        }
    }
    let q_str = format!("{target_label} {}", input.prompt);
    let (profile_snap, ref_summaries, ref_chunks, ref_docs_map) =
        tokio::task::spawn_blocking(move || {
            let prof = storage_ref
                .compile_personal_profile_block()
                .unwrap_or_default();
            let all_bound = storage_ref
                .list_node_references(&did_ref, None)
                .unwrap_or_default();
            let bound: Vec<Value> = all_bound
                .into_iter()
                .filter(|b| {
                    b.get("node_id")
                        .and_then(Value::as_str)
                        .is_some_and(|nid| path_node_ids.contains(nid))
                })
                .collect();
            let mut doc_ids = extra_ids;
            for did in path_inline_doc_ids {
                if !doc_ids.iter().any(|x| x == &did) {
                    doc_ids.push(did);
                }
            }
            for b in &bound {
                if let Some(d) = b.get("doc_id").and_then(Value::as_str) {
                    if !doc_ids.iter().any(|x| x == d) {
                        doc_ids.push(d.to_owned());
                    }
                }
            }
            let chunks = storage_ref
                .retrieve_reference_chunks(&doc_ids, &q_str, 4)
                .unwrap_or_default();
            let mut docs_map = storage_ref
                .load_board_reference_lookup(&did_ref, &doc_ids)
                .map(|(docs, _)| docs)
                .unwrap_or_default();
            for ch in &chunks {
                if let (Some(did), Some(ctext)) = (
                    ch.get("doc_id").and_then(Value::as_str),
                    ch.get("chunk_text").and_then(Value::as_str),
                ) {
                    if !did.is_empty() && !ctext.is_empty() && !docs_map.contains_key(did) {
                        docs_map.insert(did.to_owned(), ctext.to_owned());
                    }
                }
            }
            (prof, bound, chunks, docs_map)
        })
        .await
        .unwrap_or_else(|_| (String::new(), Vec::new(), Vec::new(), BTreeMap::new()));

    let (diverge_profile, diverge_budget_override) =
        select_diverge_profile(input.mode, input.default_stage);

    if tx
        .send(ThinkingSseEvent {
            event: "diverge_meta",
            data: json!({
                "seq": input.seq,
                "target_node_id": input.target_node_id,
                "mode": input.mode.as_str(),
                "tier_used": tier_used,
                "fallback": false,
                "effort": diverge_profile.effort.as_str(),
                "ref_count": ref_summaries.len(),
                "chunk_hits": ref_chunks.len(),
                "default_stage": input.default_stage,
            }),
        })
        .await
        .is_err()
    {
        return;
    }

    // Snapshot all pre-existing node IDs so divergence can NEVER overwrite or reparent
    // `target_node_id` or any `body`-origin / existing sibling node.
    let existing_node_ids: HashSet<String> = working_graph
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();

    let mut ops_emitted = 0usize;
    let mut stream_errored = false;
    let active_client = if use_deep {
        thinking.deep_stream_client.as_ref()
    } else {
        thinking.stream_client.as_ref()
    };

    if let Some(client) = active_client {
        if let Ok(msgs) = build_node_divergence_messages(
            &working_graph,
            &input.target_node_id,
            input.mode,
            &input.prompt,
            (!profile_snap.is_empty()).then_some(profile_snap.as_str()),
            &ref_summaries,
            &ref_chunks,
        ) {
            let default_origin = if input.mode == DivergeMode::FreePrompt
                && !input.prompt.trim().is_empty()
                && input.default_stage == NodeStage::Committed
            {
                NodeOrigin::NodeInput
            } else {
                NodeOrigin::AiDiverged
            };
            let req = StreamRequest {
                messages: values_to_chat_messages(&msgs),
                profile: diverge_profile,
                response_format: Some(build_divergence_response_format(8)),
                chat_template_kwargs_override: None,
                thinking_budget_override: diverge_budget_override,
            };
            match client.stream_frames(&req, cancel.clone()).await {
                Ok(mut rx) => {
                    let mut parser = NdjsonGraphOpParser::new(&input.body)
                        .with_default_origin(default_origin)
                        .with_default_stage(input.default_stage);
                    if !ref_docs_map.is_empty() {
                        parser = parser.with_reference_docs(ref_docs_map);
                    }
                    let is_diverge_op_allowed = |op: &Value| -> bool {
                        let op_kind = op.get("op").and_then(Value::as_str).unwrap_or("");
                        match op_kind {
                            "remove_node" => false,
                            "upsert_node" => {
                                op.get("id").and_then(Value::as_str).is_some_and(|id| {
                                    !id.is_empty() && !existing_node_ids.contains(id)
                                })
                            }
                            _ => true,
                        }
                    };
                    while let Some(frame_res) = rx.recv().await {
                        match frame_res {
                            Ok(SseFrame::Delta(d)) => {
                                if let Some(c) = d.content {
                                    for op in parser.feed(&c) {
                                        if !is_diverge_op_allowed(&op) {
                                            continue;
                                        }
                                        working_graph = apply_graph_op(&working_graph, &op);
                                        ops_emitted += 1;
                                        if tx
                                            .send(ThinkingSseEvent {
                                                event: "graph_op",
                                                data: json!({ "seq": input.seq, "op": op }),
                                            })
                                            .await
                                            .is_err()
                                        {
                                            return;
                                        }
                                    }
                                }
                            }
                            Ok(SseFrame::Done) => break,
                            Err(LlmError::Cancelled) => return,
                            Err(err) => {
                                stream_errored = true;
                                let _ = tx
                                    .send(ThinkingSseEvent {
                                        event: "error",
                                        data: json!({
                                            "seq": input.seq,
                                            "message": err.to_string(),
                                        }),
                                    })
                                    .await;
                                break;
                            }
                        }
                    }
                    if !stream_errored {
                        for op in parser.finish() {
                            if !is_diverge_op_allowed(&op) {
                                continue;
                            }
                            working_graph = apply_graph_op(&working_graph, &op);
                            ops_emitted += 1;
                            if tx
                                .send(ThinkingSseEvent {
                                    event: "graph_op",
                                    data: json!({ "seq": input.seq, "op": op }),
                                })
                                .await
                                .is_err()
                            {
                                return;
                            }
                        }
                    }
                }
                Err(LlmError::Cancelled) => return,
                Err(err) => {
                    stream_errored = true;
                    let _ = tx
                        .send(ThinkingSseEvent {
                            event: "error",
                            data: json!({
                                "seq": input.seq,
                                "message": err.to_string(),
                            }),
                        })
                        .await;
                }
            }
        }
    } else {
        let mock_mode = match input.mode {
            DivergeMode::FreePrompt => MockDivergeMode::FreePrompt,
            DivergeMode::DrillDown => MockDivergeMode::DrillDown,
            DivergeMode::Challenge => MockDivergeMode::Challenge,
            DivergeMode::Actionize => MockDivergeMode::Actionize,
            DivergeMode::BroadExplore => MockDivergeMode::BroadExplore,
        };
        let mock_ref_chunks: Vec<MockReferenceChunk> = ref_chunks
            .iter()
            .filter_map(|ch| {
                let doc_id = ch.get("doc_id")?.as_str()?.trim().to_owned();
                if doc_id.is_empty() {
                    return None;
                }
                let char_start = usize::try_from(ch.get("char_start")?.as_i64()?).ok()?;
                let char_end = usize::try_from(ch.get("char_end")?.as_i64()?).ok()?;
                Some(MockReferenceChunk {
                    doc_id,
                    doc_title: ch
                        .get("doc_title")
                        .and_then(Value::as_str)
                        .unwrap_or("参考文献")
                        .to_owned(),
                    chunk_id: ch
                        .get("chunk_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    heading: ch
                        .get("heading")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    char_start,
                    char_end,
                    chunk_text: ch
                        .get("chunk_text")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                })
            })
            .collect();
        let mock_ops = thinking.mock_engine.diverge_node(&MockDivergeRequest {
            target_node_id: input.target_node_id.clone(),
            target_kind,
            target_label,
            mode: mock_mode,
            user_prompt: input.prompt.clone(),
            default_stage: input.default_stage,
            max_cards: 3,
            reference_chunks: mock_ref_chunks,
        });
        let step_delay = thinking.mock_engine.step_delay();
        for mop in mock_ops {
            if !step_delay.is_zero() {
                tokio::select! {
                    biased;
                    () = cancel.cancelled() => return,
                    () = tokio::time::sleep(step_delay) => {}
                }
            } else if cancel.is_cancelled() {
                return;
            }
            let wire_op = mock_op_to_wire_json(&mop);
            working_graph = apply_graph_op(&working_graph, &wire_op);
            ops_emitted += 1;
            if tx
                .send(ThinkingSseEvent {
                    event: "graph_op",
                    data: json!({ "seq": input.seq, "op": wire_op, "tok_per_sec": 140.0 }),
                })
                .await
                .is_err()
            {
                return;
            }
        }
    }

    if cancel.is_cancelled() {
        return;
    }

    if stream_errored {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: json!({
                    "seq": input.seq,
                    "target_node_id": input.target_node_id,
                    "skipped": false,
                    "ops_count": ops_emitted,
                    "completion_reason": "failed",
                    "tok_per_sec": 0.0,
                    "ckpt_id": Value::Null,
                    "graph": working_graph,
                }),
            })
            .await;
        return;
    }

    let mut saved_ckpt_id: Option<String> = None;
    if input.auto_checkpoint && ops_emitted > 0 {
        let storage_ckpt = Arc::clone(&state.storage);
        let params = CreateCheckpointParams {
            diary_id: input.diary_id.clone(),
            parent_ckpt_id: input.parent_ckpt_id,
            diary_body_snapshot: input.body,
            graph: working_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({
                "source": "node_diverge",
                "mode": input.mode.as_str(),
                "tier_used": tier_used,
                "ops_count": ops_emitted,
            }),
            profile_snapshot: None,
            trigger_kind: "node_diverge".to_owned(),
            focus_node_id: Some(input.target_node_id.clone()),
        };
        if let Ok(Ok(ckpt)) =
            tokio::task::spawn_blocking(move || storage_ckpt.create_checkpoint(&params)).await
        {
            saved_ckpt_id = ckpt
                .get("ckpt_id")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let _ = tx
                .send(ThinkingSseEvent {
                    event: "checkpoint",
                    data: json!({ "seq": input.seq, "checkpoint": ckpt }),
                })
                .await;
        }
    }

    if ops_emitted > 0 {
        let storage_ret = Arc::clone(&state.storage);
        let did_ret = input.diary_id.clone();
        let target_id_ret = input.target_node_id.clone();
        let parent_id_ret = target_node
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let quote_ret = target_node
            .pointer("/evidence/quote")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let _ = tokio::task::spawn_blocking(move || {
            let _ = storage_ret.retract_recent_noise_prune_cases(&RetractNoisePruneParams {
                diary_id: did_ret,
                trigger_action: "diverge".to_owned(),
                node_id: Some(target_id_ret),
                parent_node_id: parent_id_ret,
                quote: quote_ret,
                ..RetractNoisePruneParams::default()
            });
        })
        .await;
    }

    let _ = tx
        .send(ThinkingSseEvent {
            event: "done",
            data: json!({
                "seq": input.seq,
                "target_node_id": input.target_node_id,
                "skipped": false,
                "ops_count": ops_emitted,
                "completion_reason": "completed",
                "tok_per_sec": if ops_emitted > 0 { 140.0 } else { 0.0 },
                "ckpt_id": saved_ckpt_id,
                "graph": working_graph,
            }),
        })
        .await;
}

#[cfg(test)]
mod tests {
    use pensieve_llm::{StreamClientConfig, ThinkingStreamClient};
    use tempfile::tempdir;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    use super::*;
    use crate::state::ServerConfig;

    #[tokio::test]
    async fn execute_diverge_turn_emits_error_event_on_upstream_stream_failure() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server_task = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.expect("accept");
            let mut buf = [0u8; 2048];
            let _ = sock.read(&mut buf).await;
            let bad_sse = "data: {not-valid-sse-json\n\n";
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                bad_sse.len(),
                bad_sse
            );
            let _ = sock.write_all(resp.as_bytes()).await;
        });

        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("div_err.db"), "pw");
        let base_state = ServerState::open(cfg).expect("open state");
        let mut thinking = base_state.thinking_snapshot();
        thinking.mock_mode = false;
        thinking.runtime_mode = "local_sglang".to_owned();
        thinking.stream_client = Some(
            ThinkingStreamClient::new(StreamClientConfig {
                base_url: format!("http://{addr}/v1"),
                model: "Qwen4-35B-A3B".to_owned(),
                ..StreamClientConfig::default()
            })
            .expect("client"),
        );
        let state = Arc::new(ServerState {
            config: base_state.config.clone(),
            storage: Arc::clone(&base_state.storage),
            thinking: std::sync::RwLock::new(thinking),
            login_limiter: Arc::clone(&base_state.login_limiter),
            extract_semaphore: Arc::clone(&base_state.extract_semaphore),
            event_tx: base_state.event_tx.clone(),
            started_at: base_state.started_at,
            judgment_batch_instance: base_state.judgment_batch_instance.clone(),
            active_streams: std::sync::Mutex::new(std::collections::HashMap::new()),
        });

        let (tx, mut rx) = mpsc::channel(16);
        execute_diverge_turn(
            state,
            DivergeTurnInput {
                diary_id: "board-div-err".to_owned(),
                target_node_id: "n1".to_owned(),
                prompt: "测试流式报错传播".to_owned(),
                body: "根正文".to_owned(),
                current_graph: json!({
                    "nodes": [{"id": "n1", "kind": "issue", "label": "根节点", "parent_id": null}],
                    "edges": []
                }),
                parent_ckpt_id: None,
                mode: DivergeMode::Challenge,
                engine_tier: "local".to_owned(),
                default_stage: NodeStage::Candidate,
                auto_checkpoint: false,
                seq: 7,
                extra_doc_ids: Vec::new(),
            },
            CancellationToken::new(),
            tx,
        )
        .await;
        let _ = server_task.await;

        let mut events = Vec::new();
        while let Some(ev) = rx.recv().await {
            events.push(ev);
        }
        assert!(
            events.iter().any(|ev| {
                ev.event == "error"
                    && ev
                        .data
                        .get("message")
                        .and_then(Value::as_str)
                        .is_some_and(|m| !m.is_empty())
            }),
            "expected error SSE event when rx.recv() yields Err(err), got: {events:?}"
        );
    }

    #[test]
    fn select_diverge_profile_routes_modes_and_caps_deep_thinking_budget() {
        use pensieve_domain::Qwen4Effort;

        let (free_committed, b_fc) =
            select_diverge_profile(DivergeMode::FreePrompt, NodeStage::Committed);
        assert_eq!(free_committed.effort, Qwen4Effort::Off);
        assert_eq!(b_fc, None);

        let (drill, b_drill) = select_diverge_profile(DivergeMode::DrillDown, NodeStage::Candidate);
        assert_eq!(drill.effort, Qwen4Effort::Low);
        assert_eq!(b_drill, None);

        let (actionize, b_act) =
            select_diverge_profile(DivergeMode::Actionize, NodeStage::Candidate);
        assert_eq!(actionize.effort, Qwen4Effort::Low);
        assert_eq!(b_act, None);

        let (challenge, b_ch) =
            select_diverge_profile(DivergeMode::Challenge, NodeStage::Candidate);
        assert_eq!(challenge.effort, Qwen4Effort::High);
        assert_eq!(b_ch, Some(768));

        let (broad, b_br) = select_diverge_profile(DivergeMode::BroadExplore, NodeStage::Candidate);
        assert_eq!(broad.effort, Qwen4Effort::High);
        assert_eq!(b_br, Some(768));
    }
}
