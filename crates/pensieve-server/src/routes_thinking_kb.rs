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
fn default_memory_preview_limit() -> usize {
    6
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

#[derive(Debug, Default, Deserialize)]
struct MemoryPreviewQuery {
    #[serde(default)]
    q: String,
    exclude_diary_id: Option<String>,
    exclude_date: Option<String>,
    #[serde(default = "default_memory_preview_limit")]
    limit: usize,
}

async fn get_memory_preview(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<MemoryPreviewQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if query.q.chars().count() > 600 {
        return Err(ApiError::unprocessable("查询词超过 600 字符上限"));
    }
    let storage = Arc::clone(&state.storage);
    let preview = tokio::task::spawn_blocking(move || {
        storage.preview_memory_recall(
            &query.q,
            query.exclude_diary_id.as_deref(),
            query.exclude_date.as_deref(),
            query.limit.clamp(1, 12),
        )
    })
    .await
    .map_err(|_| ApiError::internal("双轨记忆召回预演异常中断"))??;
    Ok(Json(preview))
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
        .route("/api/thinking/memory/preview", get(get_memory_preview))
        .route("/api/thinking/workspace-search", get(get_workspace_search))
}

#[cfg(test)]
mod tests {
    use axum::body::{to_bytes, Body};
    use axum::http::{header, Request, StatusCode};
    use serde_json::{json, Value};
    use tempfile::tempdir;
    use tower::ServiceExt;

    use crate::{build_full_router, ServerConfig, ServerState};

    async fn json_body(resp: axum::response::Response) -> Value {
        let bytes = to_bytes(resp.into_body(), 4 * 1024 * 1024)
            .await
            .expect("read body");
        serde_json::from_slice(&bytes).expect("valid json")
    }

    #[tokio::test]
    async fn diary_withdraw_purge_and_memory_preview_http_contracts() {
        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("p1.db"), "unit-secret");
        let state = ServerState::open(cfg).expect("open state");
        let app = build_full_router(state);

        // Login to acquire session cookie
        let login = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/login")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(json!({ "password": "unit-secret" }).to_string()))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(login.status(), StatusCode::OK);
        let cookie = login
            .headers()
            .get(header::SET_COOKIE)
            .and_then(|v| v.to_str().ok())
            .expect("cookie")
            .split(';')
            .next()
            .expect("kv")
            .to_owned();

        // 1. Ensure diary -> withdraw (CAS check + success) -> purge (confirm check + success)
        let ensure = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/diaries/ensure")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(json!({ "diary_date": "2026-10-22" }).to_string()))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(ensure.status(), StatusCode::CREATED);
        let ensured_json = json_body(ensure).await;
        let diary_id = ensured_json["id"].as_str().expect("id").to_owned();
        let ver0 = ensured_json["version"].as_i64().unwrap_or(0);

        let missing_ver = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/diaries/{diary_id}/withdraw"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(json!({}).to_string()))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(missing_ver.status(), StatusCode::BAD_REQUEST);

        let withdrawn = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/diaries/{diary_id}/withdraw"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({ "expected_version": ver0, "reason": "撤回测试" }).to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(withdrawn.status(), StatusCode::OK);
        let w_json = json_body(withdrawn).await;
        assert_eq!(w_json["ok"], true);
        assert_eq!(w_json["diary_id"], diary_id);

        let get_after = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/diaries/{diary_id}"))
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        let after_json = json_body(get_after).await;
        assert_eq!(after_json["withdrawn"], true);
        let ver1 = after_json["version"].as_i64().expect("ver1");

        let purged = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/api/diaries/{diary_id}/purge"))
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({ "scope": "all", "confirm": true, "expected_version": ver1 })
                            .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(purged.status(), StatusCode::OK);
        let p_json = json_body(purged).await;
        assert_eq!(p_json["ok"], true);
        assert_eq!(p_json["scope"], "all");

        let gone = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/diaries/{diary_id}"))
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(gone.status(), StatusCode::NOT_FOUND);

        // 2. Quick-add context + sidecar docs and call GET /api/thinking/memory/preview
        for (title, content, kb_mode) in [
            (
                "RadixAttention 前缀指南",
                "个人画像固化入系统前缀命中 RadixAttention 缓存。",
                "context",
            ),
            (
                "旁路历史 RAG 隔离手册",
                "旁路历史记忆未确认前不拼入主提示词。",
                "sidecar",
            ),
        ] {
            let add_resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri("/api/thinking/knowledge/quick-add")
                        .header(header::COOKIE, &cookie)
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(
                            json!({ "title": title, "content": content, "kb_mode": kb_mode })
                                .to_string(),
                        ))
                        .expect("req"),
                )
                .await
                .expect("oneshot");
            assert_eq!(add_resp.status(), StatusCode::OK);
        }

        let preview = app
            .oneshot(
                Request::builder()
                    .uri("/api/thinking/memory/preview?q=RadixAttention%20%E6%97%81%E8%B7%AF%E5%8E%86%E5%8F%B2&limit=6")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(preview.status(), StatusCode::OK);
        let pv = json_body(preview).await;
        assert_eq!(pv["profile_budget_max"], 650);
        assert_eq!(pv["kb_counts"]["context"], 1);
        assert_eq!(pv["kb_counts"]["sidecar"], 1);
        assert!(pv["context_chunks"]
            .as_array()
            .expect("ctx")
            .iter()
            .any(|c| c["title"] == "RadixAttention 前缀指南"));
        assert!(pv["sidecar_items"]
            .as_array()
            .expect("sidecar")
            .iter()
            .any(|s| s["title"] == "旁路历史 RAG 隔离手册" && s["kb_mode"] == "sidecar"));
    }
}
