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
use std::time::Instant;

use pensieve_llm::{
    select_reasoning_profile as select_llm_profile, ChatMessage, DecisionGatewayRequest,
    GateOutcome, LlmError, SseFrame, StreamRequest,
};
use pensieve_storage::{sanitize_generator_model, CreateCheckpointParams, RetractNoisePruneParams};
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
use crate::thinking_ghost::build_answered_ghost_promotion_ops;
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
    pub prev_body: Option<String>,
    pub current_graph: Value,
    pub parent_ckpt_id: Option<String>,
    pub seq: u64,
    pub auto_checkpoint: bool,
    pub pruned_locally: bool,
    pub topology_override: Option<String>,
}

fn graph_node_signature(graph: &Value) -> Vec<(String, String, String)> {
    let mut sig: Vec<(String, String, String)> = graph
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|n| {
            let id = n.get("id")?.as_str()?.to_owned();
            let kind = n
                .get("kind")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let label = n
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            Some((id, kind, label))
        })
        .collect();
    sig.sort();
    sig
}

fn has_unanchored_body_cards(graph: &Value) -> bool {
    graph
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .any(|n| {
            let origin = n.get("origin").and_then(Value::as_str).unwrap_or("body");
            let kind = n.get("kind").and_then(Value::as_str).unwrap_or("");
            if origin != "body" || kind == "ghost_question" {
                return false;
            }
            n.get("evidence")
                .and_then(|e| e.get("quote"))
                .and_then(Value::as_str)
                .is_none_or(|q| q.trim().is_empty())
        })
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
    upserted_quotes: Vec<String>,
    upserted_parent_ids: Vec<String>,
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
    if op.get("op").and_then(Value::as_str) == Some("upsert_node") {
        if let Some(q) = op
            .pointer("/evidence/quote")
            .or_else(|| op.get("quote"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            if outcome.upserted_quotes.len() < 6 {
                outcome.upserted_quotes.push(q.to_owned());
            }
        }
        if let Some(pid) = op
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            if outcome.upserted_parent_ids.len() < 6
                && !outcome.upserted_parent_ids.iter().any(|p| p == pid)
            {
                outcome.upserted_parent_ids.push(pid.to_owned());
            }
        }
    }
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
        upserted_quotes: Vec::new(),
        upserted_parent_ids: Vec::new(),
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
        let parent_graph = match parent_ckpt.as_deref() {
            Some(pid) => storage
                .get_checkpoint(pid)?
                .and_then(|c| c.get("graph").cloned()),
            None => None,
        };
        let compiled_prof = if chain.profile_snapshot.is_some() {
            chain.profile_snapshot.clone()
        } else {
            let p = storage.compile_personal_profile_block()?;
            (!p.is_empty()).then_some(p)
        };
        Ok::<_, pensieve_storage::StorageError>((chain, compiled_prof, parent_graph))
    })
    .await;

    let Ok(Ok((prefix_chain, effective_profile, parent_graph_opt))) = loaded_res else {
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

    let effective_prev_body = match input.prev_body.as_deref() {
        Some(prev) if !prev.is_empty() => prev,
        _ => prefix_chain.prev_body.as_str(),
    };
    let local_graph_changed = input.pruned_locally
        || parent_graph_opt
            .as_ref()
            .is_some_and(|pg| graph_node_signature(pg) != graph_node_signature(&working_graph));

    let active_delta = compute_text_delta(effective_prev_body, &clean_body).to_owned();
    let deletion = analyze_body_deletion(effective_prev_body, &clean_body, &working_graph);
    let force_deletion_pass = initial_node_count > 0 && deletion.is_significant;
    let answered_ghost_ops = build_answered_ghost_promotion_ops(&clean_body, &working_graph);

    // Fast Path A0: purely cosmetic whitespace or Emoji/ZWJ edits against an existing graph
    // short-circuit before calling either `:30001` or `:30000`.
    if initial_node_count > 0
        && !input.pruned_locally
        && !deletion.is_significant
        && answered_ghost_ops.is_empty()
        && deletion.deleted_text.trim().is_empty()
        && is_whitespace_or_emoji_only_delta(effective_prev_body, &clean_body)
    {
        let _ = tx
            .send(ThinkingSseEvent {
                event: "gate",
                data: json!({
                    "seq": input.seq,
                    "should_update": false,
                    "complexity": 1,
                    "complexity_score": 1,
                    "label_mass": 1.0,
                    "effort": "off",
                    "gate_ms": 0.0,
                    "fallback": false,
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
                    "skipped": true,
                    "ops_count": 0,
                    "completion_reason": "skipped",
                    "tok_per_sec": 0.0,
                    "ckpt_id": Value::Null,
                    "graph": working_graph,
                }),
            })
            .await;
        return;
    }

    let thinking = state.thinking_snapshot();

    // Fast Path A: pure deletion / locally pruned graph with no added text -> zero-model
    // reconciliation & checkpoint persistence (in mock mode also reconciles unanchored cards).
    let pure_local_prune = answered_ghost_ops.is_empty()
        && deletion.added_text.trim().is_empty()
        && ((input.pruned_locally
            && (!has_unanchored_body_cards(&working_graph) || thinking.mock_mode))
            || (thinking.mock_mode && force_deletion_pass));
    if pure_local_prune {
        let mut removed_ops = Vec::new();
        for rem_id in reconcile_deletion_lexical(&clean_body, &working_graph) {
            let rem_op = json!({ "op": "remove_node", "id": rem_id });
            working_graph = apply_graph_op(&working_graph, &rem_op);
            removed_ops.push(rem_op);
        }
        let _ = tx
            .send(ThinkingSseEvent {
                event: "gate",
                data: json!({
                    "seq": input.seq,
                    "should_update": !removed_ops.is_empty(),
                    "complexity": 1,
                    "complexity_score": 1,
                    "label_mass": 1.0,
                    "effort": "off",
                    "gate_ms": 0.0,
                    "fallback": false,
                    "topology": input.topology_override.as_deref().unwrap_or("free_reflection"),
                    "thinking_move": "weighing",
                    "need_rag": false,
                    "gate_source": "fast_path_prune",
                    "active_delta_chars": active_delta.chars().count(),
                    "sanitized": sanitize_meta,
                }),
            })
            .await;
        for op in &removed_ops {
            if tx
                .send(ThinkingSseEvent {
                    event: "graph_op",
                    data: json!({ "seq": input.seq, "op": op, "tok_per_sec": 0.0 }),
                })
                .await
                .is_err()
            {
                return;
            }
        }
        let final_node_count = working_graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);
        let mut saved_fast_ckpt_id = input.parent_ckpt_id.clone();
        if input.auto_checkpoint
            && (local_graph_changed || !removed_ops.is_empty())
            && final_node_count > 0
        {
            let effective_parent = prefix_chain
                .blocks
                .last()
                .map(|b| b.ckpt_id().to_owned())
                .or_else(|| input.parent_ckpt_id.clone());
            let storage_ckpt = Arc::clone(&state.storage);
            let ckpt_params = CreateCheckpointParams {
                diary_id: input.diary_id.clone(),
                parent_ckpt_id: effective_parent,
                diary_body_snapshot: clean_body.clone(),
                graph: working_graph.clone(),
                pinned_rag: None,
                branch_name: None,
                metrics: json!({
                    "gate_ms": 0.0,
                    "effort": "off",
                    "thinking_move": "weighing",
                    "topology": input.topology_override.as_deref().unwrap_or("free_reflection"),
                    "ops_count": removed_ops.len(),
                    "tok_per_sec": 0.0,
                    "runtime_mode": thinking.runtime_mode,
                    "cache_hit": !prefix_chain.blocks.is_empty(),
                }),
                profile_snapshot: if prefix_chain.blocks.is_empty() {
                    effective_profile.clone()
                } else {
                    None
                },
                trigger_kind: "text_milestone".to_owned(),
                focus_node_id: None,
            };
            if let Ok(Ok(ckpt)) =
                tokio::task::spawn_blocking(move || storage_ckpt.create_checkpoint(&ckpt_params))
                    .await
            {
                saved_fast_ckpt_id = ckpt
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
        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: json!({
                    "seq": input.seq,
                    "skipped": false,
                    "ops_count": removed_ops.len(),
                    "completion_reason": "completed",
                    "tok_per_sec": 0.0,
                    "ckpt_id": saved_fast_ckpt_id,
                    "graph": working_graph,
                }),
            })
            .await;
        return;
    }

    let gate_started = Instant::now();
    let (
        mut should_update,
        complexity_score,
        label_mass,
        topology_str,
        thinking_move,
        mut need_rag,
        gate_source,
        gate_ms,
        gate_fallback,
    ) = if thinking.mock_mode {
        let mg = thinking.mock_engine.evaluate_turn(
            &clean_body,
            effective_prev_body,
            initial_node_count > 0,
        );
        (
            mg.should_update || deletion.is_significant || !answered_ghost_ops.is_empty(),
            mg.complexity,
            mg.label_mass,
            input
                .topology_override
                .clone()
                .unwrap_or_else(|| mg.topology.clone()),
            mg.thinking_move,
            mg.need_rag,
            "mock",
            mg.gate_ms,
            mg.fallback,
        )
    } else if let Some(ref gate_client) = thinking.gate_client {
        let gate_input = pensieve_thinking::gate_questions::build_sglang_gate_turn_input(
            effective_prev_body,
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
                parse_sglang_gate_decisions(&data, effective_prev_body, &clean_body)
            }
            Ok(GateOutcome::FallbackHeuristic { .. }) | Err(_) => None,
        };
        let elapsed_ms = (gate_started.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0;

        if let Some(parsed) = sglang_parsed {
            let pure_deletion = force_deletion_pass && deletion.added_text.trim().is_empty();
            (
                parsed.should_update || force_deletion_pass || !answered_ghost_ops.is_empty(),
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
                elapsed_ms,
                false,
            )
        } else {
            let hg = evaluate_heuristic_gate(
                effective_prev_body,
                &clean_body,
                &working_graph,
                thinking.hardware_tier,
            );
            (
                hg.should_update || deletion.is_significant || !answered_ghost_ops.is_empty(),
                u8::try_from(hg.complexity.clamp(1, 5)).unwrap_or(2),
                hg.label_mass,
                input
                    .topology_override
                    .clone()
                    .unwrap_or_else(|| hg.topology.as_str().to_owned()),
                hg.thinking_move,
                hg.need_rag,
                "heuristic_fallback",
                elapsed_ms,
                true,
            )
        }
    } else {
        let hg = evaluate_heuristic_gate(
            effective_prev_body,
            &clean_body,
            &working_graph,
            thinking.hardware_tier,
        );
        let elapsed_ms = (gate_started.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0;
        (
            hg.should_update || deletion.is_significant || !answered_ghost_ops.is_empty(),
            u8::try_from(hg.complexity.clamp(1, 5)).unwrap_or(2),
            hg.label_mass,
            input
                .topology_override
                .clone()
                .unwrap_or_else(|| hg.topology.as_str().to_owned()),
            hg.thinking_move,
            hg.need_rag,
            "heuristic",
            elapsed_ms,
            false,
        )
    };

    if clean_body.trim().is_empty() {
        need_rag = false;
        if !deletion.is_significant {
            should_update = false;
        }
    } else if !force_deletion_pass
        && answered_ghost_ops.is_empty()
        && (effective_prev_body.is_empty()
            || (clean_body.starts_with(effective_prev_body) && !active_delta.trim().is_empty()))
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
                "complexity": complexity_score,
                "complexity_score": complexity_score,
                "label_mass": (label_mass * 10000.0).round() / 10000.0,
                "effort": llm_profile.effort.as_str(),
                "gate_ms": gate_ms,
                "fallback": gate_fallback,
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
    let mut last_tps = 0.0f64;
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

    if !answered_ghost_ops.is_empty() {
        for ghost_op in answered_ghost_ops {
            working_graph = apply_graph_op(&working_graph, &ghost_op);
            ops_emitted += 1;
            last_tps = 140.0;
            if tx
                .send(ThinkingSseEvent {
                    event: "graph_op",
                    data: json!({ "seq": input.seq, "op": ghost_op, "tok_per_sec": last_tps }),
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
    let mut upserted_quotes: Vec<String> = Vec::new();
    let mut upserted_parent_ids: Vec<String> = Vec::new();
    let stream_generator_model = thinking
        .stream_client
        .as_ref()
        .and_then(|c| sanitize_generator_model(Some(c.model())))
        .or_else(|| thinking.mock_mode.then(|| "mock".to_owned()));

    let mut stream_errored = false;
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
            if pass1.errored {
                stream_errored = true;
            }
            if stream_active_topic.is_none() {
                stream_active_topic = pass1.active_topic;
            }
            upserted_quotes.extend(pass1.upserted_quotes);
            upserted_parent_ids.extend(pass1.upserted_parent_ids);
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
                if pass2.errored {
                    stream_errored = true;
                }
                if stream_active_topic.is_none() {
                    stream_active_topic = pass2.active_topic;
                }
                upserted_quotes.extend(pass2.upserted_quotes);
                upserted_parent_ids.extend(pass2.upserted_parent_ids);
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
                    if wire_op.get("op").and_then(Value::as_str) == Some("upsert_node") {
                        if let Some(q) = wire_op
                            .pointer("/evidence/quote")
                            .or_else(|| wire_op.get("quote"))
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            if upserted_quotes.len() < 6 {
                                upserted_quotes.push(q.to_owned());
                            }
                        }
                        if let Some(pid) = wire_op
                            .get("parent_id")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            if upserted_parent_ids.len() < 6
                                && !upserted_parent_ids.iter().any(|p| p == pid)
                            {
                                upserted_parent_ids.push(pid.to_owned());
                            }
                        }
                    }
                    working_graph = apply_graph_op(&working_graph, &wire_op);
                    ops_emitted += 1;
                    let rounded_tps = (tps * 10.0).round() / 10.0;
                    last_tps = rounded_tps;
                    if tx
                        .send(ThinkingSseEvent {
                            event: "graph_op",
                            data: json!({
                                "seq": input.seq,
                                "op": wire_op,
                                "tok_per_sec": rounded_tps,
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

    if stream_errored {
        let mut failed_done = json!({
            "seq": input.seq,
            "skipped": false,
            "ops_count": ops_emitted,
            "completion_reason": "failed",
            "tok_per_sec": last_tps,
            "ckpt_id": Value::Null,
            "graph": working_graph,
        });
        if let Some(gmodel) = stream_generator_model {
            if let Some(map) = failed_done.as_object_mut() {
                map.insert("generator_model".to_owned(), Value::String(gmodel));
            }
        }
        let _ = tx
            .send(ThinkingSseEvent {
                event: "done",
                data: failed_done,
            })
            .await;
        return;
    }

    let mut saved_ckpt_id: Option<String> = None;
    let final_node_count = working_graph
        .get("nodes")
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    if input.auto_checkpoint
        && final_node_count > 0
        && (ops_emitted > 0 || local_graph_changed || input.parent_ckpt_id.is_none())
    {
        let effective_parent = prefix_chain.blocks.last().map(|b| b.ckpt_id().to_owned());
        let storage_ckpt = Arc::clone(&state.storage);
        let mut ckpt_metrics = json!({
            "gate_ms": gate_ms,
            "effort": effective_effort.as_str(),
            "thinking_move": thinking_move,
            "topology": topology_str,
            "ops_count": ops_emitted,
            "tok_per_sec": last_tps,
            "cache_hit": !prefix_chain.blocks.is_empty(),
            "runtime_mode": thinking.runtime_mode,
            "prefix_block_hashes": prefix_hashes,
            "live_pinned_ref_ids_in_prompt": live_pinned_ids,
        });
        if let Some(ref gmodel) = stream_generator_model {
            if let Some(m) = ckpt_metrics.as_object_mut() {
                m.insert("generator_model".to_owned(), Value::String(gmodel.clone()));
            }
        }
        let ckpt_params = CreateCheckpointParams {
            diary_id: input.diary_id.clone(),
            parent_ckpt_id: effective_parent,
            diary_body_snapshot: clean_body.clone(),
            graph: working_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: ckpt_metrics,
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

    if ops_emitted > 0 && (!upserted_quotes.is_empty() || !upserted_parent_ids.is_empty()) {
        let storage_ret = Arc::clone(&state.storage);
        let did_ret = input.diary_id.clone();
        let quotes_ret: Vec<String> = upserted_quotes.into_iter().take(6).collect();
        let parents_ret: Vec<String> = upserted_parent_ids.into_iter().take(6).collect();
        let _ = tokio::task::spawn_blocking(move || {
            for q in quotes_ret {
                let _ = storage_ret.retract_recent_noise_prune_cases(&RetractNoisePruneParams {
                    diary_id: did_ret.clone(),
                    trigger_action: "regenerate".to_owned(),
                    quote: Some(q),
                    ..RetractNoisePruneParams::default()
                });
            }
            for pid in parents_ret {
                let _ = storage_ret.retract_recent_noise_prune_cases(&RetractNoisePruneParams {
                    diary_id: did_ret.clone(),
                    trigger_action: "regenerate".to_owned(),
                    parent_node_id: Some(pid),
                    ..RetractNoisePruneParams::default()
                });
            }
        })
        .await;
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

    let skipped = ops_emitted == 0 && !local_graph_changed;
    let mut done_data = json!({
        "seq": input.seq,
        "skipped": skipped,
        "ops_count": ops_emitted,
        "completion_reason": if skipped { "skipped" } else { "completed" },
        "tok_per_sec": last_tps,
        "ckpt_id": saved_ckpt_id,
        "graph": working_graph,
    });
    if let Some(title) = auto_board_title {
        if let Some(map) = done_data.as_object_mut() {
            map.insert("board_title".to_owned(), Value::String(title));
        }
    }
    if let Some(gmodel) = stream_generator_model {
        if let Some(map) = done_data.as_object_mut() {
            map.insert("generator_model".to_owned(), Value::String(gmodel));
        }
    }

    let _ = tx
        .send(ThinkingSseEvent {
            event: "done",
            data: done_data,
        })
        .await;
}
