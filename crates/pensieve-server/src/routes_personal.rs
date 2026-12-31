//! Personal dataset JSONL imports (`/api/imports/*`), background jobs (`/api/jobs*`),
//! candidate & item review (`/api/candidates/*`, `/api/items*`), confirmation questions
//! (`/api/questions/*`), and personal dataset exports (`/api/datasets/exports*`).

use std::collections::HashMap;
use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

fn default_personal_jsonl() -> String {
    "personal-jsonl".to_owned()
}

fn default_seed() -> String {
    "pensieve-v1".to_owned()
}

#[derive(Debug, Deserialize)]
struct ImportPreviewBody {
    content: String,
    #[serde(default = "default_personal_jsonl")]
    format: String,
}

#[derive(Debug, Deserialize)]
struct ImportApplyBody {
    content: String,
    content_hash: String,
    accept_ids: Option<Vec<String>>,
}

#[derive(Debug, Default, Deserialize)]
struct JobsQuery {
    kind: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
struct ItemsQuery {
    status: Option<String>,
}

#[derive(Debug, Deserialize)]
struct CandidateReviewBody {
    action: String,
    note: Option<String>,
    payload: Option<Value>,
    expected_entity_version: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct BatchReviewItem {
    id: String,
    expected_entity_version: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct BatchReviewBody {
    action: String,
    #[serde(default)]
    candidate_ids: Vec<String>,
    #[serde(default)]
    items: Vec<BatchReviewItem>,
}

#[derive(Debug, Deserialize)]
struct RevokeItemBody {
    reason: Option<String>,
    expected_item_version: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct SupersedeItemBody {
    #[serde(default)]
    payload: Value,
    display_text: Option<String>,
    expected_item_version: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct AnswerQuestionBody {
    response: String,
    action: Option<String>,
    expected_entity_version: Option<i64>,
}

#[derive(Debug, Default, Deserialize)]
struct SkipQuestionBody {
    expected_entity_version: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct CreateExportBody {
    #[serde(default = "default_personal_jsonl")]
    format: String,
    #[serde(default = "default_seed")]
    seed: String,
    expected_version: Option<i64>,
}

#[derive(Debug, Default, Deserialize)]
struct GetExportQuery {
    file: Option<String>,
}

async fn post_import_preview(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<ImportPreviewBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.preview_personal_jsonl(&body.content, &body.format)
    })
    .await
    .map_err(|_| ApiError::internal("导入预览任务异常中断"))??;
    Ok(Json(res))
}

async fn post_import_apply(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<ImportApplyBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.apply_personal_jsonl(
            &body.content,
            &body.content_hash,
            body.accept_ids.as_deref(),
        )
    })
    .await
    .map_err(|_| ApiError::internal("导入应用任务异常中断"))??;
    Ok(Json(res))
}

async fn list_jobs(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<JobsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let jobs = tokio::task::spawn_blocking(move || storage.list_jobs(query.kind.as_deref()))
        .await
        .map_err(|_| ApiError::internal("读取任务列表异常"))??;
    Ok(Json(json!({ "jobs": jobs })))
}

async fn get_job(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(job_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let job = tokio::task::spawn_blocking(move || storage.get_job(&job_id))
        .await
        .map_err(|_| ApiError::internal("读取任务状态异常"))??
        .ok_or_else(|| ApiError::not_found("任务不存在"))?;
    Ok(Json(job))
}

async fn retry_job(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(job_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let jid = job_id.clone();
    let retried = tokio::task::spawn_blocking(move || storage.retry_job(&jid))
        .await
        .map_err(|_| ApiError::internal("重试任务异常"))??;
    if state.thinking_snapshot().mock_mode {
        crate::routes_diary::spawn_offline_extract_worker(Arc::clone(&state), job_id);
    }
    Ok(Json(retried))
}

async fn list_pending_candidates(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.list_pending_candidates())
        .await
        .map_err(|_| ApiError::internal("读取待审核候选异常"))??;
    Ok(Json(res))
}

async fn review_candidate(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(candidate_id): AxumPath<String>,
    AppJson(body): AppJson<CandidateReviewBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.review_candidate(
            &candidate_id,
            &body.action,
            body.expected_entity_version,
            body.note.as_deref(),
            body.payload.as_ref(),
        )
    })
    .await
    .map_err(|_| ApiError::internal("审核候选异常"))??;
    Ok(Json(res))
}

async fn batch_review_candidates(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<BatchReviewBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let versions: HashMap<String, Option<i64>> = body
        .items
        .into_iter()
        .map(|it| (it.id, it.expected_entity_version))
        .collect();
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.batch_review_candidates(&body.action, &body.candidate_ids, &versions)
    })
    .await
    .map_err(|_| ApiError::internal("批量审核异常"))??;
    Ok(Json(res))
}

async fn list_items(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<ItemsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let resolved_status: Option<String> = match query.status {
        None => Some("approved".to_owned()),
        Some(s) if s.is_empty() => None,
        Some(s) => Some(s),
    };
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.list_dataset_items(resolved_status.as_deref())
    })
    .await
    .map_err(|_| ApiError::internal("读取数据集条目异常"))??;
    Ok(Json(res))
}

async fn revoke_item(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(item_id): AxumPath<String>,
    AppJson(body): AppJson<RevokeItemBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.revoke_dataset_item(&item_id, body.expected_item_version, body.reason.as_deref())
    })
    .await
    .map_err(|_| ApiError::internal("撤回条目异常"))??;
    Ok(Json(res))
}

async fn supersede_item(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(item_id): AxumPath<String>,
    AppJson(body): AppJson<SupersedeItemBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.supersede_dataset_item(
            &item_id,
            &body.payload,
            body.display_text.as_deref(),
            body.expected_item_version,
        )
    })
    .await
    .map_err(|_| ApiError::internal("更正条目异常"))??;
    Ok(Json(res))
}

async fn generate_questions(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.generate_questions())
        .await
        .map_err(|_| ApiError::internal("生成确认问题异常"))??;
    Ok(Json(res))
}

async fn next_question(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.get_next_question())
        .await
        .map_err(|_| ApiError::internal("读取待答问题异常"))??;
    Ok(Json(res))
}

async fn answer_question(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(question_id): AxumPath<String>,
    AppJson(body): AppJson<AnswerQuestionBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let action = body.action.unwrap_or_else(|| "answer".to_owned());
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.answer_question(
            &question_id,
            &action,
            &body.response,
            body.expected_entity_version,
        )
    })
    .await
    .map_err(|_| ApiError::internal("作答问题异常"))??;
    Ok(Json(res))
}

async fn skip_question(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(question_id): AxumPath<String>,
    raw_body: Bytes,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let parsed: SkipQuestionBody = if raw_body.is_empty() {
        SkipQuestionBody::default()
    } else {
        serde_json::from_slice(&raw_body).unwrap_or_default()
    };
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.answer_question(&question_id, "skip", "", parsed.expected_entity_version)
    })
    .await
    .map_err(|_| ApiError::internal("跳过问题异常"))??;
    Ok(Json(res))
}

async fn create_personal_export(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<CreateExportBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.create_personal_export(&body.format, &body.seed, body.expected_version)
    })
    .await
    .map_err(|_| ApiError::internal("生成个人数据集异常"))??;
    Ok(Json(res))
}

async fn list_personal_exports(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let exports = tokio::task::spawn_blocking(move || storage.list_dataset_exports())
        .await
        .map_err(|_| ApiError::internal("读取导出记录异常"))??;
    Ok(Json(json!({ "exports": exports })))
}

async fn get_personal_export(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(export_id): AxumPath<String>,
    Query(query): Query<GetExportQuery>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let row = tokio::task::spawn_blocking(move || storage.get_dataset_export(&export_id))
        .await
        .map_err(|_| ApiError::internal("读取导出文件异常"))??
        .ok_or_else(|| ApiError::not_found("导出不存在"))?;

    if row
        .get("recipe")
        .and_then(Value::as_str)
        .is_some_and(|r| r.starts_with("judgment-export/"))
    {
        return Err(ApiError::conflict("请使用判断数据的固定训练包下载入口"));
    }
    let status = row.get("status").and_then(Value::as_str).unwrap_or("");
    let files_obj = row.get("files").and_then(Value::as_object);
    if status != "succeeded" || files_obj.is_none() {
        return Err(ApiError::new(
            StatusCode::GONE,
            Value::String("导出已因来源更正或撤回失效，请重新创建".to_owned()),
        ));
    }
    let files_map = files_obj.expect("checked above");
    if let Some(file_name) = query.file.as_deref() {
        let Some(content) = files_map.get(file_name).and_then(Value::as_str) else {
            return Err(ApiError::not_found(format!("文件不存在：{file_name}")));
        };
        let mut resp = (StatusCode::OK, content.to_owned()).into_response();
        resp.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/jsonl; charset=utf-8"),
        );
        if let Ok(cd) = HeaderValue::from_str(&format!("attachment; filename=\"{file_name}\"")) {
            resp.headers_mut().insert(header::CONTENT_DISPOSITION, cd);
        }
        return Ok(resp);
    }

    let file_names: Vec<String> = files_map.keys().cloned().collect();
    let payload = json!({
        "id": row.get("id").cloned().unwrap_or(Value::Null),
        "format": row.get("format").cloned().unwrap_or(Value::Null),
        "status": status,
        "manifest": row.get("manifest").cloned().unwrap_or_else(|| json!({})),
        "files": file_names,
    });
    Ok(Json(payload).into_response())
}

pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/imports/preview", post(post_import_preview))
        .route("/api/imports/apply", post(post_import_apply))
        .route("/api/jobs", get(list_jobs))
        .route("/api/jobs/{job_id}", get(get_job))
        .route("/api/jobs/{job_id}/retry", post(retry_job))
        .route("/api/candidates/pending", get(list_pending_candidates))
        .route(
            "/api/candidates/{candidate_id}/review",
            post(review_candidate),
        )
        .route("/api/candidates/batch-review", post(batch_review_candidates))
        .route("/api/items", get(list_items))
        .route("/api/items/{item_id}/revoke", post(revoke_item))
        .route("/api/items/{item_id}/supersede", post(supersede_item))
        .route("/api/questions/generate", post(generate_questions))
        .route("/api/questions/next", get(next_question))
        .route(
            "/api/questions/{question_id}/answers",
            post(answer_question),
        )
        .route("/api/questions/{question_id}/skip", post(skip_question))
        .route(
            "/api/datasets/exports",
            get(list_personal_exports).post(create_personal_export),
        )
        .route("/api/datasets/exports/{export_id}", get(get_personal_export))
}
