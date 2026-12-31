//! Session-authenticated `/api/thinking/profile`, `/api/thinking/knowledge*`,
//! and `/api/thinking/workspace-search` routes.

use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post, put};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

fn default_true() -> bool {
    true
}
fn default_context() -> String {
    "context".to_owned()
}
fn default_all() -> String {
    "all".to_owned()
}
fn default_search_limit() -> usize {
    24
}

async fn get_profile(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let prof = tokio::task::spawn_blocking(move || storage.get_personal_profile())
        .await
        .map_err(|_| ApiError::internal("读取个人画像异常中断"))??;
    Ok(Json(prof))
}

#[derive(Debug, Deserialize)]
struct UpdateProfileBody {
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    role_context: String,
    #[serde(default)]
    glossary: Vec<Value>,
    #[serde(default)]
    splitting_prefs: String,
    #[serde(default)]
    auto_merge_memories: bool,
}

async fn put_profile(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<UpdateProfileBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let saved = tokio::task::spawn_blocking(move || {
        storage.save_personal_profile(
            req.enabled,
            &req.role_context,
            &req.glossary,
            &req.splitting_prefs,
            req.auto_merge_memories,
        )
    })
    .await
    .map_err(|_| ApiError::internal("保存个人画像异常中断"))??;
    Ok(Json(saved))
}

#[derive(Debug, Default, Deserialize)]
struct KnowledgeQuery {
    #[serde(default)]
    counts_only: bool,
}

async fn get_knowledge(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<KnowledgeQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let counts = storage.count_knowledge_documents_by_mode()?;
        let docs = if q.counts_only {
            Vec::new()
        } else {
            storage.list_knowledge_documents()?
        };
        Ok(json!({ "documents": docs, "counts": counts }))
    })
    .await
    .map_err(|_| ApiError::internal("读取知识库异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct UpdateKbModeBody {
    kb_mode: String,
}

async fn put_knowledge_mode(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(doc_id): AxumPath<String>,
    AppJson(req): AppJson<UpdateKbModeBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let updated = tokio::task::spawn_blocking(move || {
        storage.set_knowledge_document_mode(&doc_id, &req.kb_mode)
    })
    .await
    .map_err(|_| ApiError::internal("更新知识库模式异常中断"))??;
    Ok(Json(updated))
}

#[derive(Debug, Deserialize)]
struct BatchKbModeBody {
    #[serde(default)]
    doc_ids: Vec<String>,
    kb_mode: String,
}

async fn post_knowledge_batch_mode(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<BatchKbModeBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.batch_set_knowledge_mode(&req.doc_ids, &req.kb_mode)
    })
    .await
    .map_err(|_| ApiError::internal("批量更新知识库模式异常中断"))??;
    Ok(Json(res))
}

#[derive(Debug, Deserialize)]
struct QuickAddKbBody {
    title: String,
    content: String,
    #[serde(default = "default_context")]
    kb_mode: String,
}

async fn post_knowledge_quick_add(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<QuickAddKbBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let ing = storage.find_or_ingest_document(
            &req.title,
            &req.content,
            "paste",
            None,
            Some(&req.kb_mode),
            false,
        )?;
        let doc = match ing.get("doc_id").and_then(Value::as_str) {
            Some(did) => Some(storage.set_knowledge_document_mode(did, &req.kb_mode)?),
            None => None,
        };
        Ok(json!({
            "ok": true,
            "added": ing.get("added").and_then(Value::as_i64).unwrap_or(0),
            "skipped": ing.get("skipped").and_then(Value::as_i64).unwrap_or(0),
            "document": doc,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("快捷录入知识异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct WorkspaceSearchQuery {
    q: String,
    #[serde(default = "default_all")]
    scope: String,
    #[serde(default = "default_search_limit")]
    limit: usize,
}

async fn get_workspace_search(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<WorkspaceSearchQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !matches!(
        query.scope.as_str(),
        "all" | "cards" | "boards" | "diaries" | "inbox" | "items"
    ) {
        return Err(ApiError::unprocessable(format!(
            "不支持的检索范围：{}",
            query.scope
        )));
    }
    let storage = Arc::clone(&state.storage);
    let hits = tokio::task::spawn_blocking(move || {
        storage.workspace_search(&query.q, &query.scope, query.limit.clamp(1, 60))
    })
    .await
    .map_err(|_| ApiError::internal("全局检索异常中断"))??;
    Ok(Json(hits))
}

pub(crate) fn kb_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/thinking/profile", get(get_profile).put(put_profile))
        .route("/api/thinking/knowledge", get(get_knowledge))
        .route("/api/thinking/knowledge/{doc_id}", put(put_knowledge_mode))
        .route(
            "/api/thinking/knowledge/batch-mode",
            post(post_knowledge_batch_mode),
        )
        .route(
            "/api/thinking/knowledge/quick-add",
            post(post_knowledge_quick_add),
        )
        .route("/api/thinking/workspace-search", get(get_workspace_search))
}
