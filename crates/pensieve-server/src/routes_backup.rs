//! Full backup export (`GET /api/backup`) and atomic empty-DB restore (`POST /api/backups/restore`).

use std::sync::Arc;

use axum::extract::{DefaultBodyLimit, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_storage::StorageError;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

async fn export_full_backup(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let payload = tokio::task::spawn_blocking(move || storage.full_backup())
        .await
        .map_err(|_| ApiError::internal("备份导出任务异常中断"))??;

    let body = serde_json::to_string_pretty(&payload)
        .map_err(|_| ApiError::internal("序列化完整备份失败"))?;

    let mut resp = (StatusCode::OK, body).into_response();
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    resp.headers_mut().insert(
        header::CONTENT_DISPOSITION,
        HeaderValue::from_static("attachment; filename=\"pensieve-backup.json\""),
    );
    Ok(resp)
}

async fn restore_full_backup(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let Some(obj) = body.as_object() else {
        return Err(ApiError::bad_request("请选择完整备份并确认恢复到空数据库"));
    };
    let confirmed = obj.get("confirm").and_then(Value::as_bool) == Some(true);
    let Some(backup_val) = obj.get("backup").filter(|v| v.is_object()).cloned() else {
        return Err(ApiError::bad_request("请选择完整备份并确认恢复到空数据库"));
    };
    if !confirmed {
        return Err(ApiError::bad_request("请选择完整备份并确认恢复到空数据库"));
    }

    let storage = Arc::clone(&state.storage);
    let restore_res =
        tokio::task::spawn_blocking(move || storage.restore_backup(&backup_val, true))
            .await
            .map_err(|_| ApiError::internal("备份恢复任务异常中断"))?;

    match restore_res {
        Ok(counts) => Ok(Json(json!({
            "ok": true,
            "counts": counts,
        }))),
        Err(StorageError::BackupValidation(msg) | StorageError::BadRequest(msg)) => {
            Err(ApiError::bad_request(msg))
        }
        Err(_) => Err(ApiError::bad_request(
            "备份数据或引用关系无效，未恢复任何记录",
        )),
    }
}

/// Mounts `/api/backup` and `/api/backups/restore` (with a 64 MiB JSON body ceiling).
pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/backup", get(export_full_backup))
        .route(
            "/api/backups/restore",
            post(restore_full_backup).layer(DefaultBodyLimit::max(64 * 1024 * 1024)),
        )
}
