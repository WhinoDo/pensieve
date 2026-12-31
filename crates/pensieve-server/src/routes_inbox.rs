//! Source inbox extraction & batch import routes (`/api/inbox/extract`, `/api/inbox/preview`,
//! `/api/inbox/apply`, `/api/inbox`, `/api/inbox/{document_id}`, `/api/inbox/batches/{batch_id}/undo`).

use std::sync::Arc;

use axum::body::to_bytes;
use axum::extract::{Path as AxumPath, Query, Request, State};
use axum::http::{header, HeaderMap};
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_ingest::{parse_document, validate_filename, ExtractionError, MAX_UPLOAD};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

#[derive(Debug, Deserialize)]
struct ExtractQuery {
    filename: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
struct ListInboxQuery {
    q: Option<String>,
}

#[derive(Debug, Deserialize)]
struct PreviewBody {
    documents: Vec<Value>,
}

#[derive(Debug, Deserialize)]
struct ApplyBody {
    documents: Vec<Value>,
    content_hash: String,
    accept_indices: Vec<usize>,
    kb_mode: Option<String>,
}

async fn extract_inbox_binary(
    State(state): State<Arc<ServerState>>,
    Query(query): Query<ExtractQuery>,
    req: Request,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, req.headers()).await?;
    let raw_filename = query
        .filename
        .as_deref()
        .ok_or_else(|| ApiError::unprocessable("缺少必填参数 filename"))?;
    let extension =
        validate_filename(raw_filename).map_err(|err| ApiError::bad_request(err.to_string()))?;

    let media_type = req
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .and_then(|ct| ct.split(';').next())
        .map(str::trim)
        .unwrap_or("");
    if !media_type.eq_ignore_ascii_case("application/octet-stream") {
        return Err(ApiError::unsupported_media_type("请以二进制文件上传"));
    }

    if let Some(declared) = req.headers().get(header::CONTENT_LENGTH) {
        let valid_len = declared
            .to_str()
            .ok()
            .filter(|s| !s.is_empty() && s.len() <= 10 && s.bytes().all(|b| b.is_ascii_digit()))
            .and_then(|s| s.parse::<usize>().ok())
            .filter(|&n| n <= MAX_UPLOAD);
        if valid_len.is_none() {
            return Err(ApiError::payload_too_large(
                "文件超过 20 MiB 或上传大小无效",
            ));
        }
    }

    let bytes = to_bytes(req.into_body(), MAX_UPLOAD)
        .await
        .map_err(|_| ApiError::payload_too_large("文件超过 20 MiB，请拆分文件"))?;

    let permit = Arc::clone(&state.extract_semaphore)
        .try_acquire_owned()
        .map_err(|_| ApiError::too_many_requests("正在提取另一个文件，请稍后重试"))?;

    let parse_res = tokio::task::spawn_blocking(move || {
        let _held = permit;
        parse_document(&bytes, extension)
    })
    .await
    .map_err(|_| ApiError::bad_request("文件解析进程异常中断"))?;

    match parse_res {
        Ok(extracted) => Ok(Json(json!({
            "content": extracted.content,
            "warnings": extracted.warnings,
        }))),
        Err(ExtractionError::UploadTooLarge) => {
            Err(ApiError::payload_too_large("文件超过 20 MiB，请拆分文件"))
        }
        Err(err) => Err(ApiError::bad_request(err.to_string())),
    }
}

async fn preview_inbox(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<PreviewBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let docs = body.documents;
    let res = tokio::task::spawn_blocking(move || storage.preview_documents(&docs))
        .await
        .map_err(|_| ApiError::internal("收件箱预览任务异常中断"))??;
    Ok(Json(res))
}

async fn apply_inbox(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<ApplyBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let ApplyBody {
        documents,
        content_hash,
        accept_indices,
        kb_mode,
    } = body;
    let res = tokio::task::spawn_blocking(move || {
        storage.apply_documents(
            &documents,
            &content_hash,
            &accept_indices,
            kb_mode.as_deref(),
        )
    })
    .await
    .map_err(|_| ApiError::internal("收件箱导入任务异常中断"))??;
    Ok(Json(res))
}

async fn list_inbox(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<ListInboxQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if let Some(ref q) = query.q {
        if q.chars().count() > 200 {
            return Err(ApiError::unprocessable("搜索词不能超过 200 个字符"));
        }
    }
    let storage = Arc::clone(&state.storage);
    let q_opt = query.q;
    let res = tokio::task::spawn_blocking(move || storage.list_inbox(q_opt.as_deref()))
        .await
        .map_err(|_| ApiError::internal("读取收件箱列表任务异常中断"))??;
    Ok(Json(res))
}

async fn get_inbox_document(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(document_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.get_document(&document_id))
        .await
        .map_err(|_| ApiError::internal("读取收件箱文档任务异常中断"))??;
    Ok(Json(res))
}

async fn undo_inbox_batch(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(batch_id): AxumPath<String>,
    AppJson(raw_body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let confirmed = raw_body
        .as_object()
        .and_then(|o| o.get("confirm"))
        .and_then(Value::as_bool);
    match confirmed {
        Some(true) => {}
        Some(false) => return Err(ApiError::bad_request("请确认撤销这个导入批次")),
        None => return Err(ApiError::unprocessable("confirm 必须是布尔值")),
    }
    let storage = Arc::clone(&state.storage);
    let res = tokio::task::spawn_blocking(move || storage.undo_batch(&batch_id))
        .await
        .map_err(|_| ApiError::internal("撤销导入批次任务异常中断"))??;
    Ok(Json(res))
}

/// Mounts `/api/inbox/*` routes.
pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/inbox/extract", post(extract_inbox_binary))
        .route("/api/inbox/preview", post(preview_inbox))
        .route("/api/inbox/apply", post(apply_inbox))
        .route("/api/inbox", get(list_inbox))
        .route("/api/inbox/{document_id}", get(get_inbox_document))
        .route("/api/inbox/batches/{batch_id}/undo", post(undo_inbox_batch))
}
