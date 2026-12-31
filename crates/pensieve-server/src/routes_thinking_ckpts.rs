//! Session-authenticated `/api/thinking/checkpoints*`, `/api/thinking/rollback`,
//! and `/api/thinking/pin-reference` routes.

use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_domain::RagRelation;
use pensieve_storage::{CreateCheckpointParams, PinReferenceInput};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

fn default_manual() -> String {
    "manual".to_owned()
}
fn default_empty_graph() -> Value {
    json!({ "nodes": [], "edges": [] })
}
fn default_rag_relation() -> RagRelation {
    RagRelation::SimilarCase
}

#[derive(Debug, Deserialize)]
struct ListCheckpointsQuery {
    diary_id: String,
    #[serde(default)]
    summary_only: bool,
}

async fn get_checkpoints(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<ListCheckpointsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let diary_id = q.diary_id.trim().to_owned();
    if diary_id.is_empty() {
        return Err(ApiError::unprocessable("diary_id 不能为空"));
    }
    let storage = Arc::clone(&state.storage);
    let did_clone = diary_id.clone();
    let (items, active_id) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let list = storage.list_checkpoints(&did_clone, q.summary_only)?;
        let (tip, _) = storage.get_latest_active_checkpoint(&did_clone)?;
        let aid = tip.and_then(|t| t.get("ckpt_id").and_then(Value::as_str).map(str::to_owned));
        Ok((list, aid))
    })
    .await
    .map_err(|_| ApiError::internal("查询检查点异常中断"))??;
    Ok(Json(json!({
        "diary_id": diary_id,
        "active_ckpt_id": active_id,
        "checkpoints": items,
    })))
}

#[derive(Debug, Default, Deserialize)]
struct GetCheckpointQuery {
    diary_id: Option<String>,
}

async fn get_single_checkpoint(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(ckpt_id): AxumPath<String>,
    Query(q): Query<GetCheckpointQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let cid = ckpt_id.clone();
    let item_opt = tokio::task::spawn_blocking(move || storage.get_checkpoint(&cid))
        .await
        .map_err(|_| ApiError::internal("读取检查点异常中断"))??;
    let Some(item) = item_opt else {
        return Err(ApiError::not_found(format!("检查点 {ckpt_id} 不存在")));
    };
    if let Some(exp_diary) = q.diary_id.as_deref().filter(|s| !s.is_empty()) {
        if item.get("diary_id").and_then(Value::as_str) != Some(exp_diary) {
            return Err(ApiError::not_found(format!("检查点 {ckpt_id} 不存在")));
        }
    }
    Ok(Json(item))
}

#[derive(Debug, Deserialize)]
struct CreateCheckpointBody {
    diary_id: String,
    parent_ckpt_id: Option<String>,
    #[serde(default)]
    diary_body_snapshot: String,
    #[serde(default = "default_empty_graph")]
    graph: Value,
    branch_name: Option<String>,
    #[serde(default)]
    metrics: Value,
    #[serde(default = "default_manual")]
    trigger_kind: String,
    focus_node_id: Option<String>,
}

async fn post_checkpoint(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<CreateCheckpointBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let created = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let prof = if req.parent_ckpt_id.is_some() {
            None
        } else {
            let compiled = storage.compile_personal_profile_block()?;
            (!compiled.is_empty()).then_some(compiled)
        };
        Ok(storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: req.diary_id,
            parent_ckpt_id: req.parent_ckpt_id,
            diary_body_snapshot: req.diary_body_snapshot,
            graph: req.graph,
            pinned_rag: None,
            branch_name: req.branch_name,
            metrics: req.metrics,
            profile_snapshot: prof,
            trigger_kind: req.trigger_kind,
            focus_node_id: req.focus_node_id,
        })?)
    })
    .await
    .map_err(|_| ApiError::internal("创建检查点异常中断"))??;
    Ok(Json(created))
}

#[derive(Debug, Deserialize)]
struct RollbackBody {
    diary_id: String,
    target_ckpt_id: String,
    archive_note: Option<String>,
}

async fn post_rollback(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<RollbackBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let out = storage.rollback_to_checkpoint(
            &req.diary_id,
            &req.target_ckpt_id,
            req.archive_note.as_deref(),
        )?;
        if req
            .archive_note
            .as_deref()
            .is_some_and(|n| !n.trim().is_empty())
        {
            let archived_ids: Vec<String> = out
                .get("archived_ckpt_ids")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|v| v.as_str().map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();
            if !archived_ids.is_empty() {
                if let (Some(active_ckpt), Some(all_ckpts)) = (
                    out.get("active_checkpoint"),
                    out.get("checkpoints").and_then(Value::as_array),
                ) {
                    let _ = storage.capture_rollback_option_weighing(
                        &req.diary_id,
                        active_ckpt,
                        &archived_ids,
                        all_ckpts,
                        req.archive_note.as_deref(),
                    );
                }
            }
        }
        Ok(out)
    })
    .await
    .map_err(|_| ApiError::internal("回滚检查点异常中断"))??;
    Ok(Json(res))
}

#[derive(Debug, Deserialize)]
struct PinReferenceItemBody {
    ref_id: String,
    #[serde(default)]
    source_type: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    snippet: String,
    #[serde(default = "default_rag_relation")]
    relation: RagRelation,
}

#[derive(Debug, Deserialize)]
struct PinReferenceBody {
    ckpt_id: String,
    reference: PinReferenceItemBody,
    node_id: Option<String>,
    predicted_relation: Option<String>,
    gate_prediction: Option<Value>,
}

async fn post_pin_reference(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<PinReferenceBody>,
) -> Result<Json<Value>, ApiError> {
    let session_tok = require_session(&state, &headers).await?;
    if req.reference.ref_id.trim().is_empty() {
        return Err(ApiError::unprocessable("reference.ref_id 不能为空"));
    }
    if let Some(ref pr) = req.predicted_relation {
        if !matches!(
            pr.as_str(),
            "similar_case" | "view_shift" | "archived_attempt"
        ) {
            return Err(ApiError::unprocessable("predicted_relation 不合法"));
        }
    }
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let relation_str = serde_json::to_value(req.reference.relation)
            .ok()
            .and_then(|v| v.as_str().map(str::to_owned))
            .unwrap_or_else(|| "similar_case".to_owned());
        let ref_payload = json!({
            "ref_id": req.reference.ref_id,
            "source_type": if req.reference.source_type.trim().is_empty() {
                "dataset_item"
            } else {
                req.reference.source_type.as_str()
            },
            "title": req.reference.title,
            "snippet": req.reference.snippet,
            "relation": relation_str,
        });
        let input = PinReferenceInput {
            ref_id: req.reference.ref_id,
            source_type: if req.reference.source_type.trim().is_empty() {
                "dataset_item".to_owned()
            } else {
                req.reference.source_type
            },
            title: req.reference.title,
            snippet: req.reference.snippet,
            relation: req.reference.relation,
        };
        let _pinned = storage.pin_reference_to_checkpoint(&req.ckpt_id, &input, &session_tok)?;
        let updated = storage
            .get_checkpoint(&req.ckpt_id)?
            .ok_or_else(|| ApiError::not_found(format!("检查点 {} 不存在", req.ckpt_id)))?;
        let _ = storage.capture_sidecar_pin_from_checkpoint(
            &updated,
            &ref_payload,
            req.node_id.as_deref(),
            req.predicted_relation.as_deref(),
            req.gate_prediction.as_ref(),
        );
        Ok(json!({ "checkpoint": updated }))
    })
    .await
    .map_err(|_| ApiError::internal("Pin 参考锚点异常中断"))??;
    Ok(Json(out))
}

pub(crate) fn checkpoints_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route(
            "/api/thinking/checkpoints",
            get(get_checkpoints).post(post_checkpoint),
        )
        .route(
            "/api/thinking/checkpoints/{ckpt_id}",
            get(get_single_checkpoint),
        )
        .route("/api/thinking/rollback", post(post_rollback))
        .route("/api/thinking/pin-reference", post(post_pin_reference))
}
