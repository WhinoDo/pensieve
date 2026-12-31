//! Bearer-authenticated `/api/agent/v1/thinking/generate-cards` and `/api/agent/v1/thinking/diverge-card`.

use std::collections::HashSet;
use std::str::FromStr;
use std::sync::Arc;

use axum::extract::State;
use axum::http::HeaderMap;
use axum::routing::post;
use axum::{Json, Router};
use pensieve_domain::NodeStage;
use pensieve_storage::BoardUpdatePatch;
use pensieve_thinking::{extract_node_ancestor_path, normalize_graph_state, DivergeMode};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::auth::{assert_agent_scopes, authenticate_agent_bearer, AgentTokenRecord};
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;
use crate::thinking_engine::{
    execute_diverge_turn, execute_thinking_stream_turn, DivergeTurnInput, StreamTurnInput,
};

fn default_drill_down() -> String {
    "drill_down".to_owned()
}
fn default_local() -> String {
    "local".to_owned()
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct GenerateCardsBody {
    pub text: Option<String>,
    pub board_id: Option<String>,
    pub persist_board_id: Option<String>,
    pub current_graph: Option<Value>,
    pub topology_override: Option<String>,
    pub mood: Option<String>,
    pub energy: Option<String>,
}

pub(crate) async fn agent_generate_cards_core(
    state: Arc<ServerState>,
    token_rec: &AgentTokenRecord,
    req: GenerateCardsBody,
) -> Result<Value, ApiError> {
    assert_agent_scopes(token_rec, &["ai"])?;
    let has_board_id = req
        .board_id
        .as_deref()
        .is_some_and(|s| !s.trim().is_empty());
    let persist_bid = req
        .persist_board_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    if persist_bid.is_some() {
        assert_agent_scopes(token_rec, &["write"])?;
    }
    if has_board_id || persist_bid.is_some() {
        assert_agent_scopes(token_rec, &["ai", "read"])?;
    }

    let source_bid = req
        .board_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .or_else(|| persist_bid.clone());

    let storage = Arc::clone(&state.storage);
    let explicit_text = req.text.clone();
    let explicit_graph = req.current_graph.clone();
    let mood = req.mood.clone();
    let energy = req.energy.clone();
    let persist_clone = persist_bid.clone();

    let (resolved_diary_id, resolved_text, resolved_graph, parent_ckpt_id) =
        tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
            if let Some(ref bid) = source_bid {
                let b = storage.get_board(bid)?;
                if persist_clone.as_deref() == Some(bid.as_str())
                    && (mood.is_some() || energy.is_some())
                {
                    let _ = storage.update_board(
                        bid,
                        &BoardUpdatePatch {
                            mood,
                            update_mood: true,
                            energy,
                            update_energy: true,
                            ..BoardUpdatePatch::default()
                        },
                    )?;
                }
                let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
                let pid = tip_opt
                    .as_ref()
                    .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                    .map(str::to_owned);
                let g = explicit_graph
                    .or_else(|| tip_opt.and_then(|t| t.get("graph").cloned()))
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                let txt =
                    explicit_text.unwrap_or_else(|| b["body"].as_str().unwrap_or("").to_owned());
                Ok((bid.clone(), txt, g, pid))
            } else {
                let txt = explicit_text.unwrap_or_default();
                if txt.trim().is_empty() {
                    return Err(ApiError::unprocessable("请提供待拆解的 text 或 board_id"));
                }
                let g = explicit_graph
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                Ok(("ephemeral-agent-gen".to_owned(), txt, g, None))
            }
        })
        .await
        .map_err(|_| ApiError::internal("准备生卡上下文异常中断"))??;

    if resolved_text.trim().is_empty() {
        return Err(ApiError::unprocessable("待拆解文本不能为空"));
    }

    let (tx, mut rx) = mpsc::channel(128);
    let state_run = Arc::clone(&state);
    let should_persist = persist_bid.is_some();
    let target_diary = persist_bid.clone().unwrap_or(resolved_diary_id);

    tokio::spawn(async move {
        execute_thinking_stream_turn(
            state_run,
            StreamTurnInput {
                diary_id: target_diary,
                body: resolved_text,
                prev_body: None,
                current_graph: resolved_graph,
                parent_ckpt_id,
                seq: 1,
                auto_checkpoint: should_persist,
                pruned_locally: false,
                topology_override: req.topology_override,
            },
            CancellationToken::new(),
            tx,
        )
        .await;
    });

    let mut gate = None;
    let mut rag_hints = Vec::new();
    let mut final_graph = json!({ "nodes": [], "edges": [] });
    let mut ckpt_id: Option<String> = None;
    let mut ops_count = 0usize;

    while let Some(ev) = rx.recv().await {
        match ev.event {
            "gate" => gate = Some(ev.data),
            "rag_hint" => {
                rag_hints.push(ev.data.get("hint").cloned().unwrap_or(ev.data));
            }
            "checkpoint" => {
                ckpt_id = ev
                    .data
                    .get("checkpoint")
                    .and_then(|c| c.get("ckpt_id"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
            }
            "done" => {
                ops_count = ev
                    .data
                    .get("ops_count")
                    .and_then(Value::as_u64)
                    .and_then(|n| usize::try_from(n).ok())
                    .unwrap_or(0);
                if ckpt_id.is_none() {
                    ckpt_id = ev
                        .data
                        .get("ckpt_id")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                }
                if let Some(g) = ev.data.get("graph") {
                    final_graph = g.clone();
                }
            }
            _ => {}
        }
    }

    let out_bid = persist_bid.or(req.board_id);
    let board_val = if let Some(ref bid) = out_bid {
        let st = Arc::clone(&state.storage);
        let b_clone = bid.clone();
        tokio::task::spawn_blocking(move || st.get_board(&b_clone).ok())
            .await
            .ok()
            .flatten()
    } else {
        None
    };

    let nodes = final_graph
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let edges = final_graph
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    Ok(json!({
        "ok": true,
        "partial": false,
        "completion_reason": "completed",
        "board_id": out_bid,
        "board": board_val,
        "persisted": should_persist && ckpt_id.is_some(),
        "ckpt_id": ckpt_id,
        "checkpoint_id": ckpt_id,
        "nodes": nodes,
        "edges": edges,
        "graph": final_graph,
        "ops_count": ops_count,
        "gate": gate,
        "rag_hints": rag_hints,
        "warnings": [],
        "diagnostic_ids": [],
        "meta": { "runtime_mode": state.thinking_snapshot().runtime_mode },
    }))
}

async fn post_agent_generate_cards(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<GenerateCardsBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &["ai"]).await?;
    Ok(Json(agent_generate_cards_core(state, &tok, req).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct DivergeCardBody {
    pub board_id: Option<String>,
    pub target_node_id: String,
    #[serde(default)]
    pub prompt: String,
    #[serde(default)]
    pub body: String,
    pub current_graph: Option<Value>,
    #[serde(default = "default_drill_down")]
    pub mode: String,
    #[serde(default = "default_local")]
    pub engine_tier: String,
    #[serde(default)]
    pub persist: bool,
    #[serde(default)]
    pub extra_doc_ids: Vec<String>,
}

pub(crate) async fn agent_diverge_card_core(
    state: Arc<ServerState>,
    token_rec: &AgentTokenRecord,
    req: DivergeCardBody,
) -> Result<Value, ApiError> {
    let clean_bid = req
        .board_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let has_extra_docs = req.extra_doc_ids.iter().any(|d| !d.trim().is_empty());
    if clean_bid.is_some() || has_extra_docs {
        assert_agent_scopes(token_rec, &["ai", "read"])?;
    } else {
        assert_agent_scopes(token_rec, &["ai"])?;
    }
    if req.persist {
        assert_agent_scopes(token_rec, &["write"])?;
    }
    let mode =
        DivergeMode::from_str(&req.mode).map_err(|e| ApiError::unprocessable(e.to_string()))?;

    let storage = Arc::clone(&state.storage);
    let bid_clone = clean_bid.clone();
    let explicit_graph = req.current_graph.clone();
    let explicit_body = req.body.clone();
    let (base_graph, parent_ckpt_id, body_txt) =
        tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
            if let Some(ref bid) = bid_clone {
                let b = storage.get_board(bid)?;
                let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
                let pid = tip_opt
                    .as_ref()
                    .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                    .map(str::to_owned);
                let g = explicit_graph
                    .or_else(|| tip_opt.and_then(|t| t.get("graph").cloned()))
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                let bt = if explicit_body.is_empty() {
                    b["body"].as_str().unwrap_or("").to_owned()
                } else {
                    explicit_body
                };
                Ok((g, pid, bt))
            } else {
                let g = explicit_graph
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                Ok((g, None, explicit_body))
            }
        })
        .await
        .map_err(|_| ApiError::internal("加载发散上下文异常中断"))??;

    if extract_node_ancestor_path(&base_graph, req.target_node_id.trim(), 12).is_empty() {
        return Err(ApiError::not_found(format!(
            "目标节点 {} 不存在于当前画布",
            req.target_node_id
        )));
    }
    let before_ids: HashSet<String> = base_graph
        .get("nodes")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();

    let (tx, mut rx) = mpsc::channel(64);
    let state_run = Arc::clone(&state);
    let target_nid = req.target_node_id.trim().to_owned();
    let diary_for_turn = clean_bid
        .clone()
        .unwrap_or_else(|| "ephemeral-diverge".to_owned());
    let persist = req.persist && clean_bid.is_some();

    tokio::spawn(async move {
        execute_diverge_turn(
            state_run,
            DivergeTurnInput {
                diary_id: diary_for_turn,
                target_node_id: target_nid,
                prompt: req.prompt,
                body: body_txt,
                current_graph: base_graph,
                parent_ckpt_id,
                mode,
                engine_tier: req.engine_tier,
                default_stage: if persist {
                    NodeStage::Committed
                } else {
                    NodeStage::Candidate
                },
                auto_checkpoint: persist,
                seq: 1,
                extra_doc_ids: req.extra_doc_ids,
            },
            CancellationToken::new(),
            tx,
        )
        .await;
    });

    let mut diverge_meta = None;
    let mut final_graph = json!({ "nodes": [], "edges": [] });
    let mut ckpt_id = None;
    let mut ops_count = 0usize;

    while let Some(ev) = rx.recv().await {
        match ev.event {
            "diverge_meta" => diverge_meta = Some(ev.data),
            "checkpoint" => {
                ckpt_id = ev
                    .data
                    .get("checkpoint")
                    .and_then(|c| c.get("ckpt_id"))
                    .and_then(Value::as_str)
                    .map(str::to_owned);
            }
            "done" => {
                ops_count = ev
                    .data
                    .get("ops_count")
                    .and_then(Value::as_u64)
                    .and_then(|n| usize::try_from(n).ok())
                    .unwrap_or(0);
                if let Some(g) = ev.data.get("graph") {
                    final_graph = g.clone();
                }
            }
            _ => {}
        }
    }

    let nodes = final_graph
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let edges = final_graph
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let added_nodes: Vec<Value> = nodes
        .iter()
        .filter(|n| {
            n.get("id")
                .and_then(Value::as_str)
                .is_some_and(|id| !before_ids.contains(id))
        })
        .cloned()
        .collect();
    let added_ids: HashSet<&str> = added_nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str))
        .collect();
    let added_edges: Vec<Value> = edges
        .iter()
        .filter(|e| {
            e.get("to")
                .and_then(Value::as_str)
                .is_some_and(|t| added_ids.contains(t))
        })
        .cloned()
        .collect();

    let board_val = if let Some(ref bid) = clean_bid {
        let st = Arc::clone(&state.storage);
        let b_clone = bid.clone();
        tokio::task::spawn_blocking(move || st.get_board(&b_clone).ok())
            .await
            .ok()
            .flatten()
    } else {
        None
    };

    Ok(json!({
        "ok": true,
        "partial": false,
        "completion_reason": "completed",
        "board_id": clean_bid,
        "board": board_val,
        "target_node_id": req.target_node_id,
        "persisted": persist && ckpt_id.is_some(),
        "ckpt_id": ckpt_id,
        "checkpoint_id": ckpt_id,
        "added_nodes": added_nodes,
        "added_edges": added_edges,
        "nodes": nodes,
        "edges": edges,
        "graph": final_graph,
        "ops_count": ops_count,
        "diverge_meta": diverge_meta,
        "warnings": [],
        "diagnostic_ids": [],
        "meta": { "runtime_mode": state.thinking_snapshot().runtime_mode },
    }))
}

async fn post_agent_diverge_card(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<DivergeCardBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &["ai"]).await?;
    Ok(Json(agent_diverge_card_core(state, &tok, req).await?))
}

pub(crate) fn ai_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route(
            "/api/agent/v1/thinking/generate-cards",
            post(post_agent_generate_cards),
        )
        .route(
            "/api/agent/v1/thinking/diverge-card",
            post(post_agent_diverge_card),
        )
}
