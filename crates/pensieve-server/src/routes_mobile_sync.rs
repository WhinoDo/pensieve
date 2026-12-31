//! Frozen `pensieve-mobile-sync/1` endpoints (`GET /api/mobile-sync/capabilities`)
//! with top-level `MobileSyncError` (`code`/`message`/`retryable`) error boundary.

use std::sync::Arc;

use axum::extract::State;
use axum::http::HeaderMap;
use axum::routing::{any, get};
use axum::{Json, Router};
use pensieve_storage::MobileSyncCapabilities;

use crate::auth::extract_session_cookie;
use crate::error::MobileSyncApiError;
use crate::state::ServerState;

async fn require_sync_session(
    state: &ServerState,
    headers: &HeaderMap,
) -> Result<String, MobileSyncApiError> {
    let Some(token) = extract_session_cookie(headers) else {
        return Err(MobileSyncApiError::auth_required());
    };
    let storage = Arc::clone(&state.storage);
    let token_check = token.clone();
    let res = tokio::task::spawn_blocking(move || storage.validate_session(&token_check))
        .await
        .map_err(|_| MobileSyncApiError::internal_error())?;
    match res {
        Ok(true) => Ok(token),
        Ok(false) => Err(MobileSyncApiError::auth_required()),
        Err(_) => Err(MobileSyncApiError::internal_error()),
    }
}

async fn get_capabilities(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<MobileSyncCapabilities>, MobileSyncApiError> {
    let _session = require_sync_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let caps = tokio::task::spawn_blocking(move || storage.get_capabilities_typed())
        .await
        .map_err(|_| MobileSyncApiError::internal_error())?
        .map_err(|_| MobileSyncApiError::internal_error())?;
    Ok(Json(caps))
}

async fn mobile_sync_fallback(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<serde_json::Value>, MobileSyncApiError> {
    let _session = require_sync_session(&state, &headers).await?;
    Err(MobileSyncApiError::invalid_request("不支持的移动同步接口"))
}

/// Mounts `/api/mobile-sync/*` routes preserving the frozen top-level `MobileSyncError` contract.
pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/mobile-sync/capabilities", get(get_capabilities))
        .route("/api/mobile-sync", any(mobile_sync_fallback))
        .route("/api/mobile-sync/{*rest}", any(mobile_sync_fallback))
}
