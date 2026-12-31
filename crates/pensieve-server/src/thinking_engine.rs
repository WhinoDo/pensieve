//! Core dual-model / offline-mock thinking stream pipeline shared across SSE `/api/thinking/stream`
//! and Agent `/api/agent/v1/thinking/generate-cards`.
//!
//! Enforces `AGENTS.md` §2.1 invariants:
//! - `Qwen4Effort` strictly limited to `off | low | high | xhigh` (never `"medium"`).
//! - `RadixAttention` prefix built strictly from [`pensieve_storage::FrozenPrefixChain`] +
//!   compile-time `&[pensieve_domain::PinnedReference]`; unpinned sidecar RAG candidates emit ONLY
//!   as `rag_hint` events and NEVER enter primary model prompts.
//! - Body deletion pruning removes ONLY `NodeOrigin::Body` nodes, preserving `node_input`,
//!   `reference`, and `ai_diverged` nodes & subtrees.

use std::collections::HashSet;
use std::sync::Arc;

use pensieve_llm::{
    select_reasoning_profile as select_llm_profile, ChatMessage, DecisionGatewayRequest,
    GateOutcome, LlmError, SseFrame, StreamRequest,
};
use pensieve_storage::CreateCheckpointParams;
use pensieve_thinking::{
    analyze_body_deletion, apply_graph_op, build_prefix_aligned_messages_with_context,
    build_thinking_response_format, collect_protected_non_body_subtree_ids, compute_text_delta,
    derive_first_board_title, evaluate_heuristic_gate, is_incomplete_trailing_clause,
    is_whitespace_or_emoji_only_delta, normalize_graph_state, reconcile_deletion_lexical,
    sanitize_thinking_input_with_meta, ClauseContinuationCoalescer, HardwareTier, LiveTurnContext,
    NdjsonGraphOpParser,
};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::state::ServerState;
pub use crate::thinking_diverge::{execute_diverge_turn, DivergeTurnInput};
use crate::thinking_gate_parse::parse_sglang_gate_decisions;
pub(crate) use crate::thinking_mock_wire::{graph_to_existing_mock_nodes, mock_op_to_wire_json};
use crate::thinking_sidecar::{SidecarRagTask, SIDECAR_DRAIN_BUDGET};

/// Single incremental SSE event frame (`event: <name>\ndata: <json>\n\n`).
#[derive(Debug, Clone)]
pub struct ThinkingSseEvent {
    pub event: &'static str,
    pub data: Value,
}

impl ThinkingSseEvent {
    #[must_use]
    pub fn to_sse_bytes(&self) -> Vec<u8> {
        let payload = serde_json::to_string(&self.data).unwrap_or_else(|_| "{}".to_owned());
        format!("event: {}\ndata: {payload}\n\n", self.event).into_bytes()
    }
}

#[derive(Debug, Clone)]
pub struct StreamTurnInput {
    pub diary_id: String,
    pub body: String,
    pub current_graph: Value,
    pub parent_ckpt_id: Option<String>,
    pub seq: u64,
    pub auto_checkpoint: bool,
    pub topology_override: Option<String>,
}

pub(crate) fn values_to_chat_messages(messages: &[Value]) -> Vec<ChatMessage> {
    messages
        .iter()
        .filter_map(|m| {
            Some(ChatMessage {
                role: m.get("role")?.as_str()?.to_owned(),
                content: m.get("content")?.as_str()?.to_owned(),
            })
        })
        .collect()
}

struct StreamPassOutcome {
    ops_emitted: usize,
    finish_reason: Option<String>,
    active_topic: Option<String>,
    errored: bool,
    cancelled: bool,
}

fn is_llm_op_permitted(
    op: &Value,
    allow_remove: bool,
    protected_non_body_ids: &HashSet<String>,
) -> bool {
    let op_kind = op.get("op").and_then(Value::as_str).unwrap_or("");
    let target_id = op.get("id").and_then(Value::as_str).unwrap_or("");
    match op_kind {
        "remove_node" => {
            allow_remove && !target_id.is_empty() && !protected_non_body_ids.contains(target_id)
        }
        "upsert_node" => !protected_non_body_ids.contains(target_id),
        _ => true,
    }
}

struct PrimaryStreamContext<'a> {
    clean_body: &'a str,
    seq: u64,
    allow_remove: bool,
    protected_non_body_ids: &'a HashSet<String>,
    cancel: &'a CancellationToken,
    tx: &'a mpsc::Sender<ThinkingSseEvent>,
}

enum StreamSelectEvent {
    Primary(Option<Result<SseFrame, LlmError>>),
    Sidecar(Option<pensieve_domain::UnpinnedRagCandidate>),
}

async fn apply_and_emit_stream_op(
    raw_op: Value,
    ctx: &PrimaryStreamContext<'_>,
    coalescer: &mut ClauseContinuationCoalescer,
    working_graph: &mut Value,
    outcome: &mut StreamPassOutcome,
) -> bool {
    let Some(op) = coalescer.process(&raw_op, working_graph) else {
        return true;
    };
    if !is_llm_op_permitted(&op, ctx.allow_remove, ctx.protected_non_body_ids) {
        return true;
    }
    *working_graph = apply_graph_op(working_graph, &op);
    outcome.ops_emitted += 1;
    if ctx
        .tx
        .send(ThinkingSseEvent {
            event: "graph_op",
            data: json!({ "seq": ctx.seq, "op": op }),
        })
        .await
        .is_err()
    {
        outcome.cancelled = true;
        return false;
    }
    true
}

async fn run_primary_stream_pass(
    client: &pensieve_llm::ThinkingStreamClient,
    req: &StreamRequest,
    ctx: &PrimaryStreamContext<'_>,
    coalescer: &mut ClauseContinuationCoalescer,
    sidecar: &mut Option<SidecarRagTask>,
    working_graph: &mut Value,
) -> StreamPassOutcome {
    let mut outcome = StreamPassOutcome {
        ops_emitted: 0,
        finish_reason: None,
        active_topic: None,
        errored: false,
        cancelled: false,
    };
    match client.stream_frames(req, ctx.cancel.clone()).await {
        Ok(mut rx) => {
            let mut parser = NdjsonGraphOpParser::new(ctx.clean_body);
            loop {
                let ev = tokio::select! {
                    biased;
                    frame = rx.recv() => StreamSelectEvent::Primary(frame),
                    hint = async {
                        match sidecar.as_mut() {
                            Some(sc) if !sc.is_finished() => sc.recv_next().await,
                            _ => std::future::pending().await,
                        }
                    } => StreamSelectEvent::Sidecar(hint),
                };
                match ev {
                    StreamSelectEvent::Sidecar(Some(cand)) => {
                        if ctx
                            .tx
                            .send(SidecarRagTask::to_sse_event(ctx.seq, cand))
                            .await
                            .is_err()
                        {
                            outcome.cancelled = true;
                            return outcome;
                        }
                    }
                    StreamSelectEvent::Sidecar(None) => {}
                    StreamSelectEvent::Primary(None) => break,
                    StreamSelectEvent::Primary(Some(frame_res)) => match frame_res {
                        Ok(SseFrame::Delta(d)) => {
                            if let Some(fr) = d.finish_reason {
                                outcome.finish_reason = Some(fr);
                            }
                            if let Some(c) = d.content {
                                for op in parser.feed(&c) {
                                    if !apply_and_emit_stream_op(
                                        op,
                                        ctx,
                                        coalescer,
                                        working_graph,
                                        &mut outcome,
                                    )
                                    .await
                                    {
                                        return outcome;
                                    }
                                }
                            }
                        }
                        Ok(SseFrame::Done) => break,
                        Err(LlmError::Cancelled) => {
                            outcome.cancelled = true;
                            return outcome;
                        }
                        Err(err) => {
                            outcome.errored = true;
                            let _ = ctx
                                .tx
                                .send(ThinkingSseEvent {
                                    event: "error",
                                    data: json!({ "seq": ctx.seq, "message": err.to_string() }),
                                })
                                .await;
                            break;
                        }
                    },
                }
            }
            for op in parser.finish() {
                if !apply_and_emit_stream_op(op, ctx, coalescer, working_graph, &mut outcome).await
                {
                    return outcome;
                }
            }
            outcome.active_topic = parser.active_topic().map(str::to_owned);
        }
        Err(LlmError::Cancelled) => {
            outcome.cancelled = true;
        }
        Err(err) => {
            outcome.errored = true;
            let _ = ctx
                .tx
                .send(ThinkingSseEvent {
                    event: "error",
                    data: json!({ "seq": ctx.seq, "message": err.to_string() }),
                })
                .await;
        }
    }
    outcome
}

/// Runs the dual-model / mock thinking stream pipeline, pushing incremental [`ThinkingSseEvent`]s to `tx`.
pub async fn execute_thinking_stream_turn(
    state: Arc<ServerState>,
    input: StreamTurnInput,
    cancel: CancellationToken,
    tx: mpsc::Sender<ThinkingSseEvent>,
) {
    let (clean_body, sanitize_meta) = sanitize_thinking_input_with_meta(&input.body);
    let mut working_graph = normalize_graph_state(&input.current_graph);
    let initial_node_count = working_graph
        .get("nodes")
        .and_then(Value::as_array)
        .map_or(0, Vec::len);

    let storage = Arc::clone(&state.storage);
    let did = input.diary_id.clone();
    let parent_ckpt = input.parent_ckpt_id.clone();
    let loaded_res = tokio::task::spawn_blocking(move || {
        let chain = storage.load_frozen_prefix_chain(parent_ckpt.as_deref(), &did)?;
        let compiled_prof = if chain.profile_snapshot.is_some() {
            chain.profile_snapshot.clone()
        } else {
            let p = storage.compile_personal_profile_block()?;
            (!p.is_empty()).then_some(p)
        };
        Ok::<_, pensieve_storage::StorageError>((chain, compiled_prof))
    })
    .await;

    let Ok(Ok((prefix_chain, effective_profile))) = loaded_res else {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "error",
                data: json!({ "seq": input.seq, "message": "检查点前缀加载失败" }),
            })
            .await;
        return;
    };
    if cancel.is_cancelled() {
        return;
    }

    let active_delta = compute_text_delta(&prefix_chain.prev_body, &clean_body).to_owned();
    let deletion = analyze_body_deletion(&prefix_chain.prev_body, &clean_body, &working_graph);
    let force_deletion_pass = initial_node_count > 0 && deletion.is_significant;

    // Fast Path A0: purely cosmetic whitespace or Emoji/ZWJ edits against an existing graph
    // short-circuit before calling either `:30001` or `:30000`.
    if initial_node_count > 0
        && !deletion.is_significant
        && deletion.deleted_text.trim().is_empty()
        && is_whitespace_or_emoji_only_delta(&prefix_chain.prev_body, &clean_body)
    {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "gate",
                data: json!({
                    "seq": input.seq,
                    "should_update": false,
                    "complexity_score": 1,
                    "label_mass": 1.0,
                    "effort": "off",
                    "topology": input.topology_override.as_deref().unwrap_or("free_reflection"),
                    "thinking_move": "weighing",
                    "need_rag": false,
                    "gate_source": "fast_path_cosmetic",
                    "active_delta_chars": active_delta.chars().count(),
                    "sanitized": sanitize_meta,
                }),
            })
            .await;
        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: json!({
                    "seq": input.seq,
                    "ops_count": 0,
                    "ckpt_id": Value::Null,
                    "graph": working_graph,
                }),
            })
            .await;
        return;
    }

    let thinking = state.thinking_snapshot();

    let (
        mut should_update,
        complexity_score,
        label_mass,
        topology_str,
        thinking_move,
        mut need_rag,
        gate_source,
    ) = if thinking.mock_mode {
        let mg = thinking.mock_engine.evaluate_turn(
            &clean_body,
            &prefix_chain.prev_body,
            initial_node_count > 0,
        );
        (
            mg.should_update || deletion.is_significant,
            mg.complexity,
            mg.label_mass,
            input
                .topology_override
                .clone()
                .unwrap_or_else(|| mg.topology.clone()),
            mg.thinking_move,
            mg.need_rag,
            "mock",
        )
    } else if let Some(ref gate_client) = thinking.gate_client {
        let gate_input = pensieve_thinking::gate_questions::build_sglang_gate_turn_input(
            &prefix_chain.prev_body,
            &clean_body,
            &working_graph,
        );
        let gate_questions = pensieve_thinking::gate_questions::build_sglang_gate_questions();
        let gate_req = DecisionGatewayRequest {
            model: gate_client.model().to_owned(),
            input: gate_input,
            questions: gate_questions,
        };
        let sglang_parsed = match gate_client.evaluate_request(&gate_req, &cancel).await {
            Err(LlmError::Cancelled) => return,
            Ok(GateOutcome::Decisions { data, .. }) => {
                parse_sglang_gate_decisions(&data, &prefix_chain.prev_body, &clean_body)
            }
            Ok(GateOutcome::FallbackHeuristic { .. }) | Err(_) => None,
        };

        if let Some(parsed) = sglang_parsed {
            let pure_deletion = force_deletion_pass && deletion.added_text.trim().is_empty();
            (
                parsed.should_update || force_deletion_pass,
                parsed.complexity_score,
                parsed.label_mass,
                input.topology_override.clone().unwrap_or(parsed.topology),
                parsed.thinking_move,
                if pure_deletion {
                    false
                } else {
                    parsed.need_rag
                },
                "sglang_decisions",
            )
        } else {
            let hg = evaluate_heuristic_gate(
                &prefix_chain.prev_body,
                &clean_body,
                &working_graph,
                thinking.hardware_tier,
            );
            (
                hg.should_update || deletion.is_significant,
                u8::try_from(hg.complexity.clamp(1, 5)).unwrap_or(2),
                hg.label_mass,
                input
                    .topology_override
                    .clone()
                    .unwrap_or_else(|| hg.topology.as_str().to_owned()),
                hg.thinking_move,
                hg.need_rag,
                "heuristic_fallback",
            )
        }
    } else {
        let hg = evaluate_heuristic_gate(
            &prefix_chain.prev_body,
            &clean_body,
            &working_graph,
            thinking.hardware_tier,
        );
        (
            hg.should_update || deletion.is_significant,
            u8::try_from(hg.complexity.clamp(1, 5)).unwrap_or(2),
            hg.label_mass,
            input
                .topology_override
                .clone()
                .unwrap_or_else(|| hg.topology.as_str().to_owned()),
            hg.thinking_move,
            hg.need_rag,
            "heuristic",
        )
    };

    if clean_body.trim().is_empty() {
        need_rag = false;
        if !deletion.is_significant {
            should_update = false;
        }
    } else if !force_deletion_pass
        && (prefix_chain.prev_body.is_empty()
            || (clean_body.starts_with(&prefix_chain.prev_body) && !active_delta.trim().is_empty()))
        && is_incomplete_trailing_clause(&clean_body)
    {
        // Incomplete dangling half-clause on initial turn or prefix append (e.g. "包括如何借助" /
        // trailing comma): skip `:30000` until the user finishes the thought, without blocking
        // mid-paragraph edits.
        should_update = false;
        need_rag = false;
    }

    let allow_xhigh = !thinking.mock_mode && thinking.hardware_tier == HardwareTier::RocmW7900d;
    let llm_profile = select_llm_profile(complexity_score, label_mass, allow_xhigh);

    if tx
        .send(ThinkingSseEvent {
            event: "gate",
            data: json!({
                "seq": input.seq,
                "should_update": should_update,
                "complexity_score": complexity_score,
                "label_mass": (label_mass * 10000.0).round() / 10000.0,
                "effort": llm_profile.effort.as_str(),
                "topology": topology_str,
                "thinking_move": thinking_move,
                "need_rag": need_rag,
                "gate_source": gate_source,
                "active_delta_chars": active_delta.chars().count(),
                "sanitized": sanitize_meta,
            }),
        })
        .await
        .is_err()
    {
        return;
    }

    // Sidecar RAG isolation + zero-TTFT-overhead concurrency: launch background retrieval without
    // awaiting it before `:30000`, streaming unpinned hits strictly as `event: rag_hint` (`pinned: false`).
    let mut sidecar_task = (need_rag && !clean_body.trim().is_empty()).then(|| {
        let pinned_ids_set: HashSet<String> = prefix_chain
            .live_pinned_refs
            .iter()
            .map(|p| p.ref_id().to_owned())
            .collect();
        SidecarRagTask::spawn(
            Arc::clone(&state.storage),
            clean_body.clone(),
            input.diary_id.clone(),
            pinned_ids_set,
        )
    });

    let mut ops_emitted = 0usize;
    if deletion.is_significant {
        for rem_id in reconcile_deletion_lexical(&clean_body, &working_graph) {
            let rem_op = json!({ "op": "remove_node", "id": rem_id });
            working_graph = apply_graph_op(&working_graph, &rem_op);
            ops_emitted += 1;
            if tx
                .send(ThinkingSseEvent {
                    event: "graph_op",
                    data: json!({ "seq": input.seq, "op": rem_op, "tok_per_sec": 0.0 }),
                })
                .await
                .is_err()
            {
                return;
            }
        }
    }

    let allow_remove = force_deletion_pass;
    let live_ctx = LiveTurnContext {
        topology: Some(topology_str.as_str()),
        thinking_move: Some(thinking_move.as_str()),
        current_graph: (prefix_chain.blocks.is_empty() && initial_node_count > 0)
            .then_some(&working_graph),
        deleted_text: allow_remove.then_some(deletion.deleted_text.as_str()),
    };

    // Compile-time guaranteed: ONLY `&[PinnedReference]` can enter `build_prefix_aligned_messages_with_context`!
    let prompt_messages = build_prefix_aligned_messages_with_context(
        "",
        &prefix_chain.blocks,
        &prefix_chain.live_pinned_refs,
        &active_delta,
        effective_profile.as_deref(),
        &live_ctx,
    );
    let prefix_hashes: Vec<String> = prefix_chain
        .blocks
        .iter()
        .map(|b| b.payload_sha256().to_owned())
        .collect();
    let live_pinned_ids: Vec<String> = prefix_chain
        .live_pinned_refs
        .iter()
        .map(|p| p.ref_id().to_owned())
        .collect();

    let mut effective_effort = llm_profile.effort;
    let protected_non_body_ids = collect_protected_non_body_subtree_ids(&working_graph);
    let mut coalescer = ClauseContinuationCoalescer::new(clean_body.clone())
        .with_protected_ids(protected_non_body_ids.iter().cloned());
    let mut stream_active_topic: Option<String> = None;

    if should_update && !cancel.is_cancelled() {
        if let Some(ref client) = thinking.stream_client {
            let stream_ctx = PrimaryStreamContext {
                clean_body: &clean_body,
                seq: input.seq,
                allow_remove,
                protected_non_body_ids: &protected_non_body_ids,
                cancel: &cancel,
                tx: &tx,
            };
            let chat_messages = values_to_chat_messages(&prompt_messages);
            let req = StreamRequest {
                messages: chat_messages.clone(),
                profile: llm_profile,
                response_format: Some(build_thinking_response_format(allow_remove)),
                chat_template_kwargs_override: None,
                thinking_budget_override: None,
            };
            let pass1 = run_primary_stream_pass(
                client,
                &req,
                &stream_ctx,
                &mut coalescer,
                &mut sidecar_task,
                &mut working_graph,
            )
            .await;
            if pass1.cancelled {
                return;
            }
            if stream_active_topic.is_none() {
                stream_active_topic = pass1.active_topic;
            }
            ops_emitted += pass1.ops_emitted;

            // Bounded recovery when a long-CoT turn hits `finish_reason == "length"` with 0 ops:
            // retry once at `effort="low"` with compact instruction, matching `server/thinking_service.py`.
            if !pass1.errored
                && pass1.ops_emitted == 0
                && pass1.finish_reason.as_deref() == Some("length")
                && !cancel.is_cancelled()
            {
                let mut retry_messages = chat_messages;
                if let Some(last) = retry_messages.last_mut() {
                    last.content.push_str(
                        "\n\n[重试约束] 上一轮思考过长导致输出截断，请立即收束思考并直接输出精简 JSON ops 数组。",
                    );
                }
                let retry_profile = select_llm_profile(4, label_mass.max(0.85), false);
                effective_effort = retry_profile.effort;
                let retry_req = StreamRequest {
                    messages: retry_messages,
                    profile: retry_profile,
                    response_format: Some(build_thinking_response_format(allow_remove)),
                    chat_template_kwargs_override: None,
                    thinking_budget_override: None,
                };
                let pass2 = run_primary_stream_pass(
                    client,
                    &retry_req,
                    &stream_ctx,
                    &mut coalescer,
                    &mut sidecar_task,
                    &mut working_graph,
                )
                .await;
                if pass2.cancelled {
                    return;
                }
                if stream_active_topic.is_none() {
                    stream_active_topic = pass2.active_topic;
                }
                ops_emitted += pass2.ops_emitted;
            }
        } else {
            let existing_nodes = graph_to_existing_mock_nodes(&working_graph);
            let del_opt =
                (!deletion.deleted_text.is_empty()).then_some(deletion.deleted_text.as_str());
            if let Ok(mut rx) = thinking
                .mock_engine
                .stream_body_ops(&clean_body, &existing_nodes, del_opt, cancel.clone())
                .await
            {
                while let Some(item_res) = rx.recv().await {
                    let Ok((mock_op, tps)) = item_res else {
                        return;
                    };
                    let wire_op = mock_op_to_wire_json(&mock_op);
                    working_graph = apply_graph_op(&working_graph, &wire_op);
                    ops_emitted += 1;
                    if tx
                        .send(ThinkingSseEvent {
                            event: "graph_op",
                            data: json!({
                                "seq": input.seq,
                                "op": wire_op,
                                "tok_per_sec": (tps * 10.0).round() / 10.0,
                            }),
                        })
                        .await
                        .is_err()
                    {
                        return;
                    }
                }
            }
        }
    }

    if let Some(mut sidecar) = sidecar_task {
        if !sidecar
            .drain_bounded_to_sse(input.seq, &tx, &cancel, SIDECAR_DRAIN_BUDGET)
            .await
        {
            return;
        }
    }

    if cancel.is_cancelled() {
        return;
    }

    let mut saved_ckpt_id: Option<String> = None;
    let final_node_count = working_graph
        .get("nodes")
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    if input.auto_checkpoint
        && (ops_emitted > 0 || (input.parent_ckpt_id.is_none() && final_node_count > 0))
    {
        let effective_parent = prefix_chain.blocks.last().map(|b| b.ckpt_id().to_owned());
        let storage_ckpt = Arc::clone(&state.storage);
        let ckpt_params = CreateCheckpointParams {
            diary_id: input.diary_id.clone(),
            parent_ckpt_id: effective_parent,
            diary_body_snapshot: clean_body.clone(),
            graph: working_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({
                "effort": effective_effort.as_str(),
                "topology": topology_str,
                "ops_count": ops_emitted,
                "runtime_mode": thinking.runtime_mode,
                "prefix_block_hashes": prefix_hashes,
                "live_pinned_ref_ids_in_prompt": live_pinned_ids,
            }),
            profile_snapshot: if prefix_chain.blocks.is_empty() {
                effective_profile
            } else {
                None
            },
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        };
        if let Ok(Ok(ckpt)) =
            tokio::task::spawn_blocking(move || storage_ckpt.create_checkpoint(&ckpt_params)).await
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

    let pure_deletion = force_deletion_pass && deletion.added_text.trim().is_empty();
    let mut auto_board_title: Option<String> = None;
    if !pure_deletion && final_node_count > 0 && input.diary_id.starts_with("board-") {
        if let Some(candidate) =
            derive_first_board_title(stream_active_topic.as_deref(), &working_graph)
        {
            let storage_title = Arc::clone(&state.storage);
            let did_title = input.diary_id.clone();
            if let Ok(Ok(Some(titled))) = tokio::task::spawn_blocking(move || {
                storage_title.auto_title_board_if_untitled(&did_title, &candidate)
            })
            .await
            {
                auto_board_title = Some(titled);
            }
        }
    }

    let mut done_data = json!({
        "seq": input.seq,
        "ops_count": ops_emitted,
        "ckpt_id": saved_ckpt_id,
        "graph": working_graph,
    });
    if let Some(title) = auto_board_title {
        if let Some(map) = done_data.as_object_mut() {
            map.insert("board_title".to_owned(), Value::String(title));
        }
    }

    let _ = tx
        .send(ThinkingSseEvent {
            event: "done",
            data: done_data,
        })
        .await;
}
