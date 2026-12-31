//! Session-authenticated `/api/thinking/references*`, `/api/thinking/nodes/adopt`,
//! `/api/thinking/synthesize`, `/api/thinking/lite-sync`, and `/api/thinking/lite-conflicts*` routes.

use std::collections::HashSet;
use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_domain::sha256_hex;
use pensieve_storage::{
    CreateCheckpointParams, ResolveLiteConflictParams, RetractNoisePruneParams,
};
use pensieve_thinking::{
    apply_graph_ops_batch, normalize_graph_state, synthesize_graph_to_markdown,
};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

fn default_true() -> bool {
    true
}
fn default_paste() -> String {
    "paste".to_owned()
}
fn default_source_node() -> String {
    "source_node".to_owned()
}
fn default_source_kind() -> String {
    "source".to_owned()
}
fn default_open() -> String {
    "open".to_owned()
}

#[derive(Debug, Deserialize)]
struct ListRefsQuery {
    diary_id: String,
    node_id: Option<String>,
}

async fn get_references(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<ListRefsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let diary_id = q.diary_id.trim().to_owned();
    if diary_id.is_empty() {
        return Err(ApiError::unprocessable("diary_id 不能为空"));
    }
    let storage = Arc::clone(&state.storage);
    let did = diary_id.clone();
    let refs = tokio::task::spawn_blocking(move || {
        storage.list_node_references(&did, q.node_id.as_deref())
    })
    .await
    .map_err(|_| ApiError::internal("查询文献绑定异常中断"))??;
    Ok(Json(json!({ "diary_id": diary_id, "references": refs })))
}

async fn get_reference_detail(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(doc_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let detail = tokio::task::spawn_blocking(move || storage.get_reference_detail(&doc_id))
        .await
        .map_err(|_| ApiError::internal("读取文献详情异常中断"))??;
    Ok(Json(detail))
}

#[derive(Debug, Deserialize)]
struct AttachReferenceBody {
    diary_id: String,
    node_id: Option<String>,
    parent_node_id: Option<String>,
    doc_id: Option<String>,
    title: Option<String>,
    content: Option<String>,
    #[serde(default = "default_paste")]
    source_kind: String,
    source_path: Option<String>,
    #[serde(default = "default_source_node")]
    role: String,
    #[serde(default = "default_true")]
    create_source_node: bool,
    #[serde(default = "default_source_kind")]
    spawn_card_kind: String,
    spawn_label: Option<String>,
    spawn_latex: Option<String>,
    spawn_tag: Option<String>,
    anchor_quote: Option<String>,
    anchor_start: Option<usize>,
    anchor_end: Option<usize>,
    parent_ckpt_id: Option<String>,
    #[serde(default)]
    diary_body_snapshot: String,
    current_graph: Option<Value>,
    #[serde(default)]
    auto_checkpoint: bool,
}

async fn post_attach_reference(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AttachReferenceBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let doc_id = if let Some(did) = req
            .doc_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            did.to_owned()
        } else if let (Some(t), Some(c)) = (req.title.as_deref(), req.content.as_deref()) {
            let ing = storage.find_or_ingest_document(
                t,
                c,
                &req.source_kind,
                req.source_path.as_deref(),
                Some("sidecar"),
                true,
            )?;
            ing["doc_id"]
                .as_str()
                .ok_or_else(|| ApiError::unprocessable("参考文献保存失败"))?
                .to_owned()
        } else {
            return Err(ApiError::unprocessable(
                "请提供已有 doc_id，或提供文献标题与正文内容",
            ));
        };

        let mut ops = Vec::new();
        let bound = if req.create_source_node {
            let parent_id = req
                .parent_node_id
                .as_deref()
                .or(req.node_id.as_deref())
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let skind = if matches!(
                req.spawn_card_kind.as_str(),
                "source" | "fact" | "formula" | "conclusion" | "con"
            ) {
                req.spawn_card_kind.as_str()
            } else {
                "source"
            };
            let seed = format!(
                "{doc_id}:{}:{skind}:{}:{}",
                parent_id.unwrap_or("root"),
                req.anchor_start.unwrap_or(0),
                req.anchor_quote.as_deref().unwrap_or("")
            );
            let prefix = if skind == "source" { "src_" } else { "study_" };
            let source_node_id = format!("{prefix}{}", &sha256_hex(seed.as_bytes())[..8]);
            let eff_role = if skind == "source" {
                "source_node"
            } else {
                "attached_ref"
            };
            let b = storage.attach_reference_to_node(
                &req.diary_id,
                &source_node_id,
                &doc_id,
                eff_role,
                req.anchor_quote.as_deref(),
                req.anchor_start,
                req.anchor_end,
            )?;
            let b_title = b["title"].as_str().unwrap_or("参考文献");
            let label = req
                .spawn_label
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| s.chars().take(220).collect::<String>())
                .unwrap_or_else(|| match b.get("anchor_quote").and_then(Value::as_str) {
                    Some(aq) if !aq.is_empty() => {
                        format!("摘录：{}", aq.chars().take(22).collect::<String>())
                    }
                    _ => b_title.chars().take(42).collect(),
                });
            let note_text: String = b["summary_text"]
                .as_str()
                .unwrap_or("")
                .chars()
                .take(220)
                .collect();
            let mut node_op = json!({
                "op": "upsert_node",
                "id": source_node_id,
                "kind": skind,
                "label": label,
                "parent_id": parent_id,
                "origin": "reference",
                "stage": "committed",
                "personal_eligible": false,
                "ref_doc_ids": [doc_id],
                "note": note_text,
            });
            if let Some(obj) = node_op.as_object_mut() {
                if let Some(tag) = req
                    .spawn_tag
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    obj.insert(
                        "tag".to_owned(),
                        Value::String(tag.chars().take(24).collect()),
                    );
                }
                if let Some(ltx) = req
                    .spawn_latex
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    obj.insert(
                        "latex".to_owned(),
                        Value::String(ltx.chars().take(1200).collect()),
                    );
                }
                if let (Some(aq), Some(s), Some(e)) = (
                    b.get("anchor_quote").and_then(Value::as_str),
                    b.get("anchor_start").and_then(Value::as_i64),
                    b.get("anchor_end").and_then(Value::as_i64),
                ) {
                    obj.insert(
                        "evidence".to_owned(),
                        json!({
                            "start": s,
                            "end": e,
                            "quote": aq,
                            "source_type": "inbox_doc",
                            "source_id": doc_id,
                        }),
                    );
                }
            }
            ops.push(node_op);
            if let Some(pid) = parent_id {
                ops.push(json!({
                    "op": "upsert_edge",
                    "id": format!("e_{pid}_{source_node_id}"),
                    "from": pid,
                    "to": source_node_id,
                    "relation": "参考文献",
                    "edge_kind": "tree",
                }));
            }
            b
        } else {
            let target_nid = req
                .node_id
                .as_deref()
                .or(req.parent_node_id.as_deref())
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| ApiError::unprocessable("挂载到现有节点时必须提供 node_id"))?;
            storage.attach_reference_to_node(
                &req.diary_id,
                target_nid,
                &doc_id,
                &req.role,
                req.anchor_quote.as_deref(),
                req.anchor_start,
                req.anchor_end,
            )?
        };

        let saved_ckpt = if req.auto_checkpoint {
            if let Some(ref cur_g) = req.current_graph {
                let working = apply_graph_ops_batch(cur_g, &ops);
                let focus = bound["node_id"].as_str().map(str::to_owned);
                Some(storage.create_checkpoint(&CreateCheckpointParams {
                    diary_id: req.diary_id,
                    parent_ckpt_id: req.parent_ckpt_id,
                    diary_body_snapshot: req.diary_body_snapshot,
                    graph: working,
                    pinned_rag: None,
                    branch_name: None,
                    metrics: json!({ "source": "attach_reference" }),
                    profile_snapshot: None,
                    trigger_kind: "ref_attach".to_owned(),
                    focus_node_id: focus,
                })?)
            } else {
                None
            }
        } else {
            None
        };

        Ok(json!({
            "reference": bound,
            "ops": ops,
            "checkpoint": saved_ckpt,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("挂载文献异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct AdoptNodesBody {
    diary_id: String,
    parent_ckpt_id: Option<String>,
    focus_node_id: Option<String>,
    #[serde(default)]
    diary_body_snapshot: String,
    graph: Value,
    #[serde(default)]
    adopt_node_ids: Vec<String>,
    #[serde(default)]
    dismiss_node_ids: Vec<String>,
    #[serde(default)]
    promote_personal: bool,
    #[serde(default = "default_true")]
    dismiss_sibling_candidates: bool,
}

async fn post_adopt_nodes(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AdoptNodesBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let mut working = normalize_graph_state(&req.graph);
        let adopt_set: HashSet<String> = req
            .adopt_node_ids
            .into_iter()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .collect();
        let mut dismiss_set: HashSet<String> = req
            .dismiss_node_ids
            .into_iter()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty() && !adopt_set.contains(s))
            .collect();

        let mut adopted_ids = Vec::new();
        if let Some(nodes) = working.get_mut("nodes").and_then(Value::as_array_mut) {
            for node in nodes {
                let nid = node
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                if adopt_set.contains(&nid) {
                    if let Some(obj) = node.as_object_mut() {
                        obj.insert("stage".to_owned(), Value::String("committed".to_owned()));
                        if req.promote_personal {
                            obj.insert("personal_eligible".to_owned(), Value::Bool(true));
                        }
                    }
                    adopted_ids.push(nid);
                } else if req.dismiss_sibling_candidates
                    && req.focus_node_id.is_some()
                    && node.get("parent_id").and_then(Value::as_str) == req.focus_node_id.as_deref()
                    && node.get("stage").and_then(Value::as_str) == Some("candidate")
                {
                    dismiss_set.insert(nid);
                }
            }
        }
        let mut removed_ids: Vec<String> = dismiss_set.into_iter().collect();
        removed_ids.sort();
        if !removed_ids.is_empty() {
            let rem_ops: Vec<Value> = removed_ids
                .iter()
                .map(|id| json!({ "op": "remove_node", "id": id }))
                .collect();
            working = apply_graph_ops_batch(&working, &rem_ops);
        }
        let saved_ckpt = if !adopted_ids.is_empty() {
            let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
                diary_id: req.diary_id.clone(),
                parent_ckpt_id: req.parent_ckpt_id,
                diary_body_snapshot: req.diary_body_snapshot,
                graph: working.clone(),
                pinned_rag: None,
                branch_name: None,
                metrics: json!({ "source": "adopt_nodes", "adopted": adopted_ids.len() }),
                profile_snapshot: None,
                trigger_kind: "node_diverge".to_owned(),
                focus_node_id: req.focus_node_id.clone(),
            })?;
            let _ = storage.retract_recent_noise_prune_cases(&RetractNoisePruneParams {
                diary_id: req.diary_id,
                trigger_action: "manual_create".to_owned(),
                parent_node_id: req.focus_node_id.clone(),
                issue_node_id: req.focus_node_id,
                ..RetractNoisePruneParams::default()
            });
            Some(ckpt)
        } else {
            None
        };
        Ok(json!({
            "graph": working,
            "adopted_ids": adopted_ids,
            "removed_ids": removed_ids,
            "checkpoint": saved_ckpt,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("采纳候选节点异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct SynthesizeBody {
    graph: Value,
    #[serde(default = "default_true")]
    include_reference_footnotes: bool,
}

async fn post_synthesize(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<SynthesizeBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let res = synthesize_graph_to_markdown(&req.graph, req.include_reference_footnotes);
    Ok(Json(
        serde_json::to_value(res).unwrap_or_else(|_| json!({})),
    ))
}

async fn post_lite_sync(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let summary = tokio::task::spawn_blocking(move || storage.sync_lite_stores_to_db())
        .await
        .map_err(|_| ApiError::internal("离线副库合并异常中断"))??;
    Ok(Json(summary))
}

#[derive(Debug, Deserialize)]
struct LiteConflictsQuery {
    #[serde(default = "default_open")]
    status: String,
    board_id: Option<String>,
    limit: Option<usize>,
    #[serde(default)]
    offset: usize,
    #[serde(default = "default_true")]
    include_body: bool,
    #[serde(default)]
    counts_only: bool,
}

async fn get_lite_conflicts(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<LiteConflictsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !matches!(q.status.as_str(), "open" | "resolved" | "all") {
        return Err(ApiError::unprocessable(
            "status 仅支持 open / resolved / all",
        ));
    }
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        if q.counts_only {
            let cnt = storage.count_open_lite_sync_conflicts()?;
            return Ok(json!({
                "conflicts": [],
                "open_count": cnt,
                "duplicate_candidates": [],
            }));
        }
        Ok(storage.list_lite_sync_conflicts(
            &q.status,
            q.board_id.as_deref(),
            q.limit,
            q.offset,
            q.include_body,
        )?)
    })
    .await
    .map_err(|_| ApiError::internal("查询离线冲突异常中断"))??;
    Ok(Json(res))
}

async fn get_lite_conflict_preview(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(conflict_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let preview =
        tokio::task::spawn_blocking(move || storage.build_lite_conflict_preview(&conflict_id))
            .await
            .map_err(|_| ApiError::internal("加载离线冲突差异预览异常中断"))??;
    Ok(Json(preview))
}

async fn post_resolve_lite_conflict(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(conflict_id): AxumPath<String>,
    AppJson(req): AppJson<ResolveLiteConflictParams>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let resolved =
        tokio::task::spawn_blocking(move || storage.resolve_lite_sync_conflict(&conflict_id, &req))
            .await
            .map_err(|_| ApiError::internal("解决离线冲突异常中断"))??;
    Ok(Json(resolved))
}

pub(crate) fn refs_and_lite_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/thinking/references", get(get_references))
        .route(
            "/api/thinking/references/{doc_id}",
            get(get_reference_detail),
        )
        .route(
            "/api/thinking/references/attach",
            post(post_attach_reference),
        )
        .route("/api/thinking/nodes/adopt", post(post_adopt_nodes))
        .route("/api/thinking/synthesize", post(post_synthesize))
        .route("/api/thinking/lite-sync", post(post_lite_sync))
        .route("/api/thinking/lite-conflicts", get(get_lite_conflicts))
        .route(
            "/api/thinking/lite-conflicts/{conflict_id}/preview",
            get(get_lite_conflict_preview),
        )
        .route(
            "/api/thinking/lite-conflicts/{conflict_id}/resolve",
            post(post_resolve_lite_conflict),
        )
}
