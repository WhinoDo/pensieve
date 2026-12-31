//! Bearer-authenticated `/api/agent/v1/boards/upsert` and `/api/agent/v1/boards/push-cards` routes.

use std::sync::Arc;

use axum::extract::State;
use axum::http::HeaderMap;
use axum::routing::post;
use axum::{Json, Router};
use pensieve_io::{
    MAX_AI_REVIEW_CHARS, MAX_EDGE_ID_CHARS, MAX_EDGE_RELATION_CHARS, MAX_LABEL_CHARS,
    MAX_LATEX_CHARS, MAX_NODE_ID_CHARS, MAX_NOTE_CHARS, VALID_CARD_KINDS, VALID_DEV_STATUSES,
    VALID_ORIGINS, VALID_STAGES,
};
use pensieve_storage::{BoardUpdatePatch, CreateCheckpointParams};
use pensieve_thinking::{
    apply_graph_ops_batch, clean_card_icon, clean_card_tag, clean_latex_expression,
    normalize_graph_state, validate_evidence,
};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::auth::authenticate_agent_bearer;
use crate::error::{ApiError, AppJson};
pub(crate) use crate::routes_agent_ref_io::{
    agent_attach_reference_core, agent_export_board_core, agent_import_board_core, ref_io_router,
    AgentAttachReferenceBody, AgentImportBoardBody,
};
use crate::state::ServerState;

pub(crate) fn validate_push_card_op_enums(ops: &[Value]) -> Result<(), ApiError> {
    if ops.len() > 4000 {
        return Err(ApiError::unprocessable("单次提交 ops 不得超过 4000 条"));
    }
    for raw_op in ops {
        let Some(obj) = raw_op.as_object() else {
            continue;
        };
        let op_name = obj.get("op").and_then(Value::as_str).unwrap_or("").trim();
        let is_node_op = matches!(
            op_name,
            "upsert_node" | "add_node" | "create_node" | "update_node"
        ) || (op_name.is_empty()
            && obj
                .get("id")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
            && !(obj.contains_key("from") && obj.contains_key("to")));
        if !is_node_op {
            continue;
        }
        if let Some(v) = obj.get("kind").filter(|v| !v.is_null()) {
            if v.as_str()
                .filter(|s| VALID_CARD_KINDS.contains(s))
                .is_none()
            {
                return Err(ApiError::unprocessable(format!("非法卡片类型 kind: {v}")));
            }
        }
        if let Some(v) = obj.get("origin").filter(|v| !v.is_null()) {
            if v.as_str().filter(|s| VALID_ORIGINS.contains(s)).is_none() {
                return Err(ApiError::unprocessable(format!("非法节点来源 origin: {v}")));
            }
        }
        if let Some(v) = obj.get("stage").filter(|v| !v.is_null()) {
            if v.as_str().filter(|s| VALID_STAGES.contains(s)).is_none() {
                return Err(ApiError::unprocessable(format!("非法节点阶段 stage: {v}")));
            }
        }
        if let Some(v) = obj
            .get("dev_status")
            .filter(|v| !v.is_null() && v.as_str() != Some(""))
        {
            if v.as_str()
                .filter(|s| VALID_DEV_STATUSES.contains(s))
                .is_none()
            {
                return Err(ApiError::unprocessable(format!(
                    "非法排障状态 dev_status: {v}"
                )));
            }
        }
    }
    Ok(())
}

pub(crate) async fn agent_upsert_board_core(
    state: &ServerState,
    raw_body: Value,
) -> Result<Value, ApiError> {
    let Some(obj) = raw_body.as_object() else {
        return Err(ApiError::unprocessable("请求体必须是 JSON 对象"));
    };
    let clean_bid = obj
        .get("board_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let title_opt = obj.get("title").and_then(Value::as_str).map(str::to_owned);
    let has_body = obj.contains_key("body");
    let body_str = obj
        .get("body")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let mode = obj
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("append")
        .to_owned();
    if !matches!(mode.as_str(), "append" | "replace") {
        return Err(ApiError::unprocessable("mode 仅支持 append 或 replace"));
    }
    let has_mood = obj.contains_key("mood");
    let mood = obj.get("mood").and_then(Value::as_str).map(str::to_owned);
    let has_energy = obj.contains_key("energy");
    let energy = obj.get("energy").and_then(Value::as_str).map(str::to_owned);

    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        if let Some(bid) = clean_bid {
            let existing = storage.get_board(&bid)?;
            let ex_body = existing["body"].as_str().unwrap_or("");
            let next_body = if has_body {
                if mode == "replace" {
                    Some(body_str)
                } else {
                    let merged = if ex_body.is_empty() {
                        body_str
                    } else if body_str.is_empty() {
                        ex_body.to_owned()
                    } else if ex_body.ends_with("\n\n") {
                        format!("{ex_body}{body_str}")
                    } else if ex_body.ends_with('\n') {
                        format!("{ex_body}\n{body_str}")
                    } else {
                        format!("{ex_body}\n\n{body_str}")
                    };
                    if merged.chars().count() > 50_000 {
                        return Err(ApiError::unprocessable(
                            "追加后画板正文超过 50,000 字符上限，请新建画板",
                        ));
                    }
                    Some(merged)
                }
            } else {
                None
            };
            let updated = storage.update_board(
                &bid,
                &BoardUpdatePatch {
                    title: title_opt,
                    body: next_body,
                    mood,
                    update_mood: has_mood,
                    energy,
                    update_energy: has_energy,
                    ..BoardUpdatePatch::default()
                },
            )?;
            let (tip_opt, _) = storage.get_latest_active_checkpoint(&bid)?;
            let ckpt_id = tip_opt
                .as_ref()
                .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                .map(str::to_owned);
            let graph = tip_opt
                .and_then(|t| t.get("graph").cloned())
                .map(|g| normalize_graph_state(&g))
                .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
            Ok(json!({
                "ok": true,
                "created": false,
                "mode": mode,
                "board": updated,
                "checkpoint_id": ckpt_id,
                "graph": graph,
            }))
        } else {
            if body_str.trim().is_empty()
                && title_opt.as_deref().map(str::trim).unwrap_or("").is_empty()
            {
                return Err(ApiError::unprocessable(
                    "新建思考画板时至少需要提供 title 或 body",
                ));
            }
            let mut board = storage.create_board(title_opt.as_deref(), Some(&body_str))?;
            if has_mood || has_energy {
                let bid = board["board_id"].as_str().unwrap_or("").to_owned();
                board = storage.update_board(
                    &bid,
                    &BoardUpdatePatch {
                        mood,
                        update_mood: has_mood,
                        energy,
                        update_energy: has_energy,
                        ..BoardUpdatePatch::default()
                    },
                )?;
            }
            Ok(json!({
                "ok": true,
                "created": true,
                "mode": mode,
                "board": board,
                "checkpoint_id": null,
                "graph": { "nodes": [], "edges": [] },
            }))
        }
    })
    .await
    .map_err(|_| ApiError::internal("Upsert 画板异常中断"))?
}

async fn post_agent_board_upsert(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(raw): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_upsert_board_core(&state, raw).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct PushCardsBody {
    pub board_id: Option<String>,
    pub title: Option<String>,
    pub body: Option<String>,
    #[serde(default)]
    pub ops: Vec<Value>,
    #[serde(default)]
    pub replace_graph: bool,
}

pub(crate) async fn agent_push_cards_core(
    state: &ServerState,
    req: PushCardsBody,
) -> Result<Value, ApiError> {
    validate_push_card_op_enums(&req.ops)?;
    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let (mut board, created, parent_ckpt_id, base_graph, next_body) = if let Some(bid) = req
            .board_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let mut b = storage.get_board(bid)?;
            let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
            let pid = tip_opt
                .as_ref()
                .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                .map(str::to_owned);
            let bg = if req.replace_graph {
                json!({ "nodes": [], "edges": [] })
            } else {
                tip_opt
                    .and_then(|t| t.get("graph").cloned())
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }))
            };
            let nb = req
                .body
                .clone()
                .unwrap_or_else(|| b["body"].as_str().unwrap_or("").to_owned());
            if req.title.is_some() || req.body.is_some() {
                b = storage.update_board(
                    bid,
                    &BoardUpdatePatch {
                        title: req.title.clone(),
                        body: req.body.clone(),
                        ..BoardUpdatePatch::default()
                    },
                )?;
            }
            (b, false, pid, bg, nb)
        } else {
            let title = req.title.as_deref().unwrap_or("Agent 思考画板");
            let body = req.body.as_deref().unwrap_or("");
            let b = storage.create_board(Some(title), Some(body))?;
            (
                b,
                true,
                None,
                json!({ "nodes": [], "edges": [] }),
                body.to_owned(),
            )
        };

        let bid = board["board_id"].as_str().unwrap_or("").to_owned();
        let mut hinted_docs = Vec::new();
        for op in &req.ops {
            if let Some(arr) = op.get("ref_doc_ids").and_then(Value::as_array) {
                for id in arr.iter().filter_map(Value::as_str) {
                    if !id.trim().is_empty() && !hinted_docs.iter().any(|x| x == id.trim()) {
                        hinted_docs.push(id.trim().to_owned());
                    }
                }
            }
            if let Some(sid) = op
                .get("evidence")
                .and_then(|e| e.get("source_id"))
                .and_then(Value::as_str)
            {
                if !sid.trim().is_empty() && !hinted_docs.iter().any(|x| x == sid.trim()) {
                    hinted_docs.push(sid.trim().to_owned());
                }
            }
        }
        let (ref_docs, chunks_by_doc) = storage.load_board_reference_lookup(&bid, &hinted_docs)?;

        let mut prepared_ops = Vec::new();
        let mut applied = 0usize;
        for raw_op in &req.ops {
            let Some(orig_obj) = raw_op.as_object() else {
                continue;
            };
            let mut op = orig_obj.clone();
            let raw_op_type = op.get("op").and_then(Value::as_str).unwrap_or("").trim();
            let canonical_op = match raw_op_type {
                "upsert_node" | "add_node" | "create_node" | "update_node" => "upsert_node",
                "" if op
                    .get("id")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.trim().is_empty())
                    && !(op.contains_key("from") && op.contains_key("to")) =>
                {
                    "upsert_node"
                }
                "upsert_edge" | "add_edge" | "create_edge" | "update_edge" | "link_node" => {
                    "upsert_edge"
                }
                "remove_node" | "delete_node" | "drop_node" => "remove_node",
                _ => continue,
            };
            op.insert("op".to_owned(), Value::String(canonical_op.to_owned()));
            match canonical_op {
                "upsert_node" => {
                    let id: String = op
                        .get("id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .chars()
                        .take(MAX_NODE_ID_CHARS)
                        .collect();
                    let label: String = op
                        .get("label")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .chars()
                        .take(MAX_LABEL_CHARS)
                        .collect();
                    if id.is_empty() || label.is_empty() {
                        continue;
                    }
                    op.insert("id".to_owned(), Value::String(id));
                    op.insert("label".to_owned(), Value::String(label));
                    if op.get("kind").is_none_or(Value::is_null) {
                        op.insert("kind".to_owned(), Value::String("fact".to_owned()));
                    }
                    let parent_val = op
                        .get("parent_id")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(|s| Value::String(s.chars().take(MAX_NODE_ID_CHARS).collect()))
                        .unwrap_or(Value::Null);
                    op.insert("parent_id".to_owned(), parent_val);
                    if op.get("origin").is_none_or(Value::is_null) {
                        op.insert("origin".to_owned(), Value::String("node_input".to_owned()));
                    }
                    if op.get("stage").is_none_or(Value::is_null) {
                        op.insert("stage".to_owned(), Value::String("committed".to_owned()));
                    }
                    if op.get("kind").and_then(Value::as_str) == Some("source") {
                        op.insert("origin".to_owned(), Value::String("reference".to_owned()));
                    }
                    if let Some(t) = op.get("tag").and_then(Value::as_str) {
                        let cleaned = clean_card_tag(t);
                        op.insert(
                            "tag".to_owned(),
                            if cleaned.is_empty() {
                                Value::Null
                            } else {
                                Value::String(cleaned)
                            },
                        );
                    }
                    if let Some(ic) = op.get("icon").and_then(Value::as_str) {
                        let cleaned = clean_card_icon(ic);
                        op.insert(
                            "icon".to_owned(),
                            if cleaned.is_empty() {
                                Value::Null
                            } else {
                                Value::String(cleaned)
                            },
                        );
                    }
                    if let Some(nt) = op.get("note").and_then(Value::as_str) {
                        op.insert(
                            "note".to_owned(),
                            Value::String(nt.chars().take(MAX_NOTE_CHARS).collect()),
                        );
                    }
                    if let Some(rev) = op.get("ai_review").and_then(Value::as_str) {
                        op.insert(
                            "ai_review".to_owned(),
                            Value::String(rev.chars().take(MAX_AI_REVIEW_CHARS).collect()),
                        );
                    }
                    if let Some(ltx) = op.get("latex").and_then(Value::as_str) {
                        let cleaned = clean_latex_expression(ltx);
                        if cleaned.is_empty() {
                            op.remove("latex");
                        } else {
                            op.insert(
                                "latex".to_owned(),
                                Value::String(cleaned.chars().take(MAX_LATEX_CHARS).collect()),
                            );
                        }
                    }
                    let mut raw_ev = op.get("evidence").cloned();
                    if raw_ev.is_none() {
                        if let Some(q) = op
                            .get("quote")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            raw_ev = Some(Value::String(q.to_owned()));
                        }
                    }
                    if let Some(ev_in) = raw_ev {
                        if let Some(mut v_ev) =
                            validate_evidence(Some(next_body.as_str()), &ev_in, Some(&ref_docs))
                        {
                            if v_ev.get("source_type").and_then(Value::as_str) == Some("inbox_doc")
                                && v_ev.get("chunk_id").is_none()
                            {
                                if let (Some(sid), Some(ev_s)) = (
                                    v_ev.get("source_id").and_then(Value::as_str),
                                    v_ev.get("start")
                                        .and_then(Value::as_i64)
                                        .and_then(|n| usize::try_from(n).ok()),
                                ) {
                                    if let Some(spans) = chunks_by_doc.get(sid) {
                                        if let Some((_, _, cid)) = spans
                                            .iter()
                                            .find(|(cs, ce, _)| *cs <= ev_s && ev_s < *ce)
                                        {
                                            if let Some(eo) = v_ev.as_object_mut() {
                                                eo.insert(
                                                    "chunk_id".to_owned(),
                                                    Value::String(cid.clone()),
                                                );
                                            }
                                        }
                                    }
                                }
                            }
                            op.insert("evidence".to_owned(), v_ev);
                        } else {
                            op.remove("evidence");
                        }
                    }
                }
                "upsert_edge" => {
                    let from: String = op
                        .get("from")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .chars()
                        .take(MAX_NODE_ID_CHARS)
                        .collect();
                    let to: String = op
                        .get("to")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .chars()
                        .take(MAX_NODE_ID_CHARS)
                        .collect();
                    if from.is_empty() || to.is_empty() {
                        continue;
                    }
                    let eid: String = op
                        .get("id")
                        .and_then(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                        .map(str::to_owned)
                        .unwrap_or_else(|| {
                            format!(
                                "e_{from}_{to}_{}",
                                &Uuid::new_v4().simple().to_string()[..4]
                            )
                        })
                        .chars()
                        .take(MAX_EDGE_ID_CHARS)
                        .collect();
                    let rel: String = op
                        .get("relation")
                        .and_then(Value::as_str)
                        .unwrap_or("展开")
                        .chars()
                        .take(MAX_EDGE_RELATION_CHARS)
                        .collect();
                    op.insert("from".to_owned(), Value::String(from));
                    op.insert("to".to_owned(), Value::String(to));
                    op.insert("id".to_owned(), Value::String(eid));
                    op.insert("relation".to_owned(), Value::String(rel));
                }
                "remove_node" => {
                    if op
                        .get("id")
                        .and_then(Value::as_str)
                        .is_none_or(|s| s.trim().is_empty())
                    {
                        continue;
                    }
                }
                _ => continue,
            }
            prepared_ops.push(Value::Object(op));
            applied += 1;
        }

        let working = if prepared_ops.is_empty() {
            normalize_graph_state(&base_graph)
        } else {
            apply_graph_ops_batch(&base_graph, &prepared_ops)
        };
        let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: bid.clone(),
            parent_ckpt_id,
            diary_body_snapshot: next_body,
            graph: working.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({ "source": "agent_push_cards", "applied_ops": applied }),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })?;
        board = storage.get_board(&bid).unwrap_or(board);
        Ok(json!({
            "ok": true,
            "created": created,
            "board": board,
            "checkpoint_id": ckpt["ckpt_id"],
            "graph": working,
            "applied_ops": applied,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("推送卡片异常中断"))?
}

async fn post_agent_push_cards(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<PushCardsBody>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_push_cards_core(&state, req).await?))
}

pub(crate) fn ops_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/agent/v1/boards/upsert", post(post_agent_board_upsert))
        .route(
            "/api/agent/v1/boards/push-cards",
            post(post_agent_push_cards),
        )
        .merge(ref_io_router())
}
