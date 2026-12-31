//! Native Judgment HTTP endpoints:
//! - `POST /api/diaries/{diary_id}/capture`
//! - `GET /api/diaries/{diary_id}/insights`
//! - `GET /api/judgment-cases`, `GET /api/judgment-cases/{case_id}`
//! - `POST /api/judgment-cases/{case_id}/answers`, `POST /api/judgment-cases/{case_id}/review`
//! - `GET /api/judgment-cases/{case_id}/preview`
//! - `POST /api/dataset-exports/preview`, `POST /api/dataset-exports`, `GET /api/dataset-exports/{export_id}/download`
//! - `POST /api/processing/{run_id}/retry`, `POST /api/processing/{run_id}/cases/batch`

use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_domain::{sha256_hex, SpanError, WireSpan};
use pensieve_storage::judgment_repo::CaptureInput;
use serde::Deserialize;
use serde_json::Value;

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

#[derive(Debug, Clone, Deserialize)]
struct RawWireSpan {
    start: i64,
    end: i64,
    text: String,
    suggestion_id: String,
}

impl RawWireSpan {
    fn into_wire_span(self) -> Result<WireSpan, ApiError> {
        let Ok(start) = usize::try_from(self.start) else {
            return Err(ApiError::unprocessable(SpanError::InvalidRange.to_string()));
        };
        let Ok(end) = usize::try_from(self.end) else {
            return Err(ApiError::unprocessable(SpanError::InvalidRange.to_string()));
        };
        Ok(WireSpan::new(start, end, self.text, self.suggestion_id))
    }
}

#[derive(Debug, Deserialize)]
struct CaptureBody {
    body: String,
    capture_mode: String,
    expected_version: i64,
    idempotency_key: String,
    #[serde(default)]
    accepted_spans: Vec<RawWireSpan>,
}

#[derive(Debug, Deserialize)]
struct InsightsQuery {
    revision_id: String,
}

fn default_limit() -> usize {
    20
}

fn default_status_filter() -> String {
    "all".to_owned()
}

#[derive(Debug, Deserialize)]
struct ListCasesQuery {
    #[serde(default)]
    offset: usize,
    #[serde(default = "default_limit")]
    limit: usize,
    #[serde(default = "default_status_filter")]
    status_filter: String,
}

fn default_agentjev() -> String {
    "agentjev".to_owned()
}

#[derive(Debug, Deserialize)]
struct CasePreviewQuery {
    case_version: i64,
    #[serde(default = "default_agentjev")]
    target_format: String,
}

#[derive(Debug, Deserialize)]
struct UsageBody {
    assistance: bool,
    training: bool,
}

#[derive(Debug, Deserialize)]
struct ReviewCaseBody {
    expected_version: i64,
    action: String,
    usage: UsageBody,
}

#[derive(Debug, Deserialize)]
struct CreateJudgmentExportBody {
    membership_hash: String,
    expected_eligibility_version: i64,
}

fn is_valid_export_id(id: &str) -> bool {
    !id.is_empty()
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

async fn post_capture_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(raw_val): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let fingerprint = sha256_hex(serde_json::to_string(&raw_val).unwrap_or_default().as_bytes());
    let body: CaptureBody = serde_json::from_value(raw_val)
        .map_err(|e| ApiError::unprocessable(format!("请求体格式错误：{e}")))?;
    if !matches!(body.capture_mode.as_str(), "freeform" | "template") {
        return Err(ApiError::unprocessable(
            "capture_mode 仅支持 freeform 或 template",
        ));
    }
    if body.accepted_spans.len() > pensieve_domain::MAX_ACCEPTED_SPANS {
        return Err(ApiError::unprocessable(SpanError::TooManySpans.to_string()));
    }
    let mut wire_spans = Vec::with_capacity(body.accepted_spans.len());
    for sp in body.accepted_spans {
        wire_spans.push(sp.into_wire_span()?);
    }

    let mock_mode = state.thinking_snapshot().mock_mode;
    let storage = Arc::clone(&state.storage);
    let input = CaptureInput {
        body: body.body,
        capture_mode: body.capture_mode,
        expected_version: body.expected_version,
        idempotency_key: body.idempotency_key,
        accepted_spans: wire_spans,
        raw_request_fingerprint: fingerprint,
    };
    let res = tokio::task::spawn_blocking(move || storage.capture_diary(&diary_id, input, mock_mode))
        .await
        .map_err(|_| ApiError::internal("整理判断捕获任务异常"))??;
    Ok(Json(res))
}

async fn get_diary_insights(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    Query(query): Query<InsightsQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res =
        tokio::task::spawn_blocking(move || storage.get_diary_insights(&diary_id, &query.revision_id))
            .await
            .map_err(|_| ApiError::internal("读取整理洞察异常"))??;
    Ok(Json(res))
}

async fn list_judgment_cases(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<ListCasesQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let limit = query.limit.clamp(1, 100);
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.list_judgment_cases(query.offset, limit, &query.status_filter)
    })
    .await
    .map_err(|_| ApiError::internal("读取判断案例列表异常"))??;
    Ok(Json(res))
}

async fn get_judgment_case(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(case_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.get_judgment_case(&case_id))
        .await
        .map_err(|_| ApiError::internal("读取判断案例异常"))??;
    Ok(Json(res))
}

async fn post_judgment_answer(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(case_id): AxumPath<String>,
    AppJson(body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.answer_judgment_case(&case_id, &body))
        .await
        .map_err(|_| ApiError::internal("保存判断回答异常"))??;
    Ok(Json(res))
}

async fn post_judgment_review(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(case_id): AxumPath<String>,
    AppJson(body): AppJson<ReviewCaseBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.review_judgment_case(
            &case_id,
            body.expected_version,
            &body.action,
            body.usage.assistance,
            body.usage.training,
        )
    })
    .await
    .map_err(|_| ApiError::internal("保存判断审核异常"))??;
    Ok(Json(res))
}

async fn get_judgment_preview(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(case_id): AxumPath<String>,
    Query(query): Query<CasePreviewQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.preview_judgment_case(&case_id, query.case_version, &query.target_format)
    })
    .await
    .map_err(|_| ApiError::internal("预览训练输入异常"))??;
    Ok(Json(res))
}

async fn post_export_preview(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.preview_judgment_export(&body))
        .await
        .map_err(|_| ApiError::internal("预览判断导出异常"))??;
    Ok(Json(res))
}

async fn post_create_export(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<CreateJudgmentExportBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || {
        storage.create_judgment_export(&body.membership_hash, body.expected_eligibility_version)
    })
    .await
    .map_err(|_| ApiError::internal("生成固定训练包异常"))??;
    Ok(Json(res))
}

async fn get_download_export(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(export_id): AxumPath<String>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !is_valid_export_id(&export_id) {
        return Err(ApiError::not_found("导出不存在"));
    }
    let storage = Arc::clone(&state.storage);
    let eid_clone = export_id.clone();
    let bytes = tokio::task::spawn_blocking(move || storage.download_judgment_export_zip(&eid_clone))
        .await
        .map_err(|_| ApiError::internal("下载判断训练包异常"))??;
    let mut resp = (StatusCode::OK, bytes).into_response();
    resp.headers_mut()
        .insert(header::CONTENT_TYPE, HeaderValue::from_static("application/zip"));
    if let Ok(cd) = HeaderValue::from_str(&format!("attachment; filename=\"{export_id}.zip\"")) {
        resp.headers_mut().insert(header::CONTENT_DISPOSITION, cd);
    }
    Ok(resp)
}

async fn post_retry_processing(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(run_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.retry_processing_run(&run_id))
        .await
        .map_err(|_| ApiError::internal("重试处理运行异常"))??;
    Ok(Json(res))
}

async fn post_batch_cases(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(run_id): AxumPath<String>,
    AppJson(body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let read_instance = state.judgment_batch_instance.clone();
    let res = tokio::task::spawn_blocking(move || {
        storage.read_judgment_batch(&run_id, &body, &read_instance)
    })
    .await
    .map_err(|_| ApiError::internal("批量读取判断案例异常"))??;
    Ok(Json(res))
}

pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/diaries/{diary_id}/capture", post(post_capture_diary))
        .route("/api/diaries/{diary_id}/insights", get(get_diary_insights))
        .route("/api/judgment-cases", get(list_judgment_cases))
        .route("/api/judgment-cases/{case_id}", get(get_judgment_case))
        .route(
            "/api/judgment-cases/{case_id}/answers",
            post(post_judgment_answer),
        )
        .route(
            "/api/judgment-cases/{case_id}/review",
            post(post_judgment_review),
        )
        .route(
            "/api/judgment-cases/{case_id}/preview",
            get(get_judgment_preview),
        )
        .route("/api/dataset-exports/preview", post(post_export_preview))
        .route("/api/dataset-exports", post(post_create_export))
        .route(
            "/api/dataset-exports/{export_id}/download",
            get(get_download_export),
        )
        .route(
            "/api/processing/{run_id}/retry",
            post(post_retry_processing),
        )
        .route("/api/processing/{run_id}/cases/batch", post(post_batch_cases))
}
