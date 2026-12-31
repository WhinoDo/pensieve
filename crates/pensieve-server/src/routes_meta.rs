//! Core metadata, session login/logout, zero-gzip SSE `/api/events`, `/api/agent/v1/*` endpoints,
//! and static SPA fallback routes.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::{Path as AxumPath, Request, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use chrono::Utc;
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tower_http::services::fs::AsyncReadBody;

use crate::auth::{
    build_clear_session_cookie, build_set_session_cookie, client_key, extract_session_cookie,
    peer_is_trusted_proxy, require_session, verify_password_constant_time, SESSION_TTL_SECONDS,
};
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(15);

#[derive(Debug, Deserialize)]
struct LoginBody {
    password: String,
}

async fn get_health(State(state): State<Arc<ServerState>>) -> Response {
    let mut resp = Json(json!({
        "ok": true,
        "auth_ready": state.auth_ready(),
    }))
    .into_response();
    resp.headers_mut().insert(
        header::ACCESS_CONTROL_ALLOW_ORIGIN,
        HeaderValue::from_static("*"),
    );
    resp
}

async fn get_meta(State(state): State<Arc<ServerState>>) -> Json<Value> {
    let _ = Utc::now();
    Json(json!({
        "name": "Pensieve",
        "version": env!("CARGO_PKG_VERSION"),
        "plugins": [
            "meta",
            "diary",
            "writing",
            "inbox",
            "export",
            "mobile_sync",
            "thinking",
            "agent_api"
        ],
        "uptime_seconds": state.uptime_seconds(),
    }))
}

async fn post_login(
    State(state): State<Arc<ServerState>>,
    req: Request,
) -> Result<Response, ApiError> {
    if !state.auth_ready() {
        return Err(ApiError::service_unavailable("服务端未配置登录密码"));
    }
    let key = client_key(
        req.headers(),
        req.extensions(),
        &state.config.trusted_proxies,
    );
    let trusted_https = peer_is_trusted_proxy(req.extensions(), &state.config.trusted_proxies)
        && req
            .headers()
            .get("x-forwarded-proto")
            .and_then(|v| v.to_str().ok())
            .is_some_and(|proto| proto.trim().eq_ignore_ascii_case("https"));

    let AppJson(login_body) =
        <AppJson<LoginBody> as axum::extract::FromRequest<_>>::from_request(req, &state).await?;
    state.login_limiter.check(&key)?;

    if !verify_password_constant_time(&state.config.auth_password, &login_body.password) {
        return Err(ApiError::unauthorized("密码错误"));
    }
    state.login_limiter.success(&key);

    let storage = Arc::clone(&state.storage);
    let session = tokio::task::spawn_blocking(move || storage.create_session(SESSION_TTL_SECONDS))
        .await
        .map_err(|_| ApiError::internal("创建会话任务异常中断"))??;
    let secure = trusted_https || state.config.cookie_secure;
    let cookie_str = build_set_session_cookie(&session.token, &session.expires_at, secure);

    let mut resp = Json(json!({
        "ok": true,
        "expires_at": session.expires_at,
    }))
    .into_response();
    if let Ok(cookie_val) = HeaderValue::from_str(&cookie_str) {
        resp.headers_mut().insert(header::SET_COOKIE, cookie_val);
    }
    Ok(resp)
}

async fn post_logout(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    if let Some(token) = extract_session_cookie(&headers) {
        let storage = Arc::clone(&state.storage);
        let _ = tokio::task::spawn_blocking(move || storage.delete_session(&token))
            .await
            .map_err(|_| ApiError::internal("注销会话任务异常中断"))??;
    }
    let mut resp = Json(json!({ "ok": true })).into_response();
    if let Ok(cookie_val) = HeaderValue::from_str(&build_clear_session_cookie()) {
        resp.headers_mut().insert(header::SET_COOKIE, cookie_val);
    }
    Ok(resp)
}

async fn get_me(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    Ok(Json(json!({
        "ok": true,
        "user": "pensieve",
    })))
}

async fn get_events_sse(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let mut event_rx = state.event_tx.subscribe();
    let (reader, mut writer) = tokio::io::duplex(4096);

    tokio::spawn(async move {
        if writer.write_all(b": connected\n\n").await.is_err() || writer.flush().await.is_err() {
            return;
        }
        loop {
            tokio::select! {
                recv_res = event_rx.recv() => {
                    match recv_res {
                        Ok(ev) => {
                            let frame = format!(
                                "id: {}\nevent: {}\ndata: {}\n\n",
                                ev.id, ev.event, ev.data
                            );
                            if writer.write_all(frame.as_bytes()).await.is_err()
                                || writer.flush().await.is_err()
                            {
                                break;
                            }
                        }
                        Err(tokio::sync::broadcast::error::RecvError::Lagged(_)) => {
                            if writer.write_all(b": resync-required\n\n").await.is_err()
                                || writer.flush().await.is_err()
                            {
                                break;
                            }
                        }
                        Err(tokio::sync::broadcast::error::RecvError::Closed) => break,
                    }
                }
                () = tokio::time::sleep(HEARTBEAT_INTERVAL) => {
                    if writer.write_all(b": heartbeat\n\n").await.is_err()
                        || writer.flush().await.is_err()
                    {
                        break;
                    }
                }
            }
        }
    });

    let stream_body = Body::new(AsyncReadBody::with_capacity(reader, 4096));
    let mut resp = (StatusCode::OK, stream_body).into_response();
    let h = resp.headers_mut();
    h.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/event-stream"),
    );
    h.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    h.insert(header::CONNECTION, HeaderValue::from_static("keep-alive"));
    h.insert("x-accel-buffering", HeaderValue::from_static("no"));
    Ok(resp)
}

fn guess_static_mime(path: &Path) -> &'static str {
    match path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "html" => "text/html; charset=utf-8",
        "js" | "mjs" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "ico" => "image/x-icon",
        "woff2" => "font/woff2",
        "woff" => "font/woff",
        _ => "application/octet-stream",
    }
}

async fn serve_spa_or_404(state: &ServerState, spa_path: &str) -> Result<Response, ApiError> {
    if spa_path == "api" || spa_path.starts_with("api/") {
        return Err(ApiError::not_found("接口不存在"));
    }
    let Some(ref dist_dir) = state.config.frontend_dist else {
        if spa_path.is_empty() {
            return Ok((
                StatusCode::SERVICE_UNAVAILABLE,
                [(
                    header::CONTENT_TYPE,
                    HeaderValue::from_static("text/plain; charset=utf-8"),
                )],
                "前端构建产物缺失：cd frontend && npm install && npm run build",
            )
                .into_response());
        }
        return Err(ApiError::not_found("接口不存在"));
    };

    let index_path: PathBuf = dist_dir.join("index.html");
    let index_is_file = tokio::fs::metadata(&index_path)
        .await
        .is_ok_and(|meta| meta.is_file());
    if !index_is_file {
        if spa_path.is_empty() {
            return Ok((
                StatusCode::SERVICE_UNAVAILABLE,
                [(
                    header::CONTENT_TYPE,
                    HeaderValue::from_static("text/plain; charset=utf-8"),
                )],
                "前端构建产物缺失：cd frontend && npm install && npm run build",
            )
                .into_response());
        }
        return Err(ApiError::not_found("接口不存在"));
    }

    if !spa_path.is_empty() {
        let cand_path = dist_dir.join(spa_path);
        if let (Ok(canon_dist), Ok(canon_cand)) = (
            tokio::fs::canonicalize(dist_dir).await,
            tokio::fs::canonicalize(&cand_path).await,
        ) {
            let cand_is_file = canon_cand.starts_with(&canon_dist)
                && tokio::fs::metadata(&canon_cand)
                    .await
                    .is_ok_and(|meta| meta.is_file());
            if cand_is_file {
                let bytes = tokio::fs::read(&canon_cand)
                    .await
                    .map_err(|_| ApiError::internal("读取静态资源失败"))?;
                let mime = guess_static_mime(&canon_cand);
                let cache = if spa_path.starts_with("assets/") {
                    "max-age=31536000, immutable"
                } else {
                    "max-age=3600"
                };
                return Ok((
                    StatusCode::OK,
                    [
                        (header::CONTENT_TYPE, HeaderValue::from_static(mime)),
                        (header::CACHE_CONTROL, HeaderValue::from_static(cache)),
                    ],
                    bytes,
                )
                    .into_response());
            }
        }
    }

    let html_bytes = tokio::fs::read(&index_path)
        .await
        .map_err(|_| ApiError::internal("读取前端入口失败"))?;
    Ok((
        StatusCode::OK,
        [
            (
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/html; charset=utf-8"),
            ),
            (header::CACHE_CONTROL, HeaderValue::from_static("no-cache")),
        ],
        html_bytes,
    )
        .into_response())
}

async fn get_root_spa(State(state): State<Arc<ServerState>>) -> Result<Response, ApiError> {
    serve_spa_or_404(&state, "").await
}

async fn get_subpath_spa(
    State(state): State<Arc<ServerState>>,
    AxumPath(spa_path): AxumPath<String>,
) -> Result<Response, ApiError> {
    serve_spa_or_404(&state, &spa_path).await
}

async fn api_not_found() -> Result<Response, ApiError> {
    Err(ApiError::not_found("接口不存在"))
}

/// Core `/api/health`, `/api/meta`, `/api/login`, `/api/logout`, `/api/me`, and `/api/events` routes.
pub fn core_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/health", get(get_health))
        .route("/api/meta", get(get_meta))
        .route("/api/login", post(post_login))
        .route("/api/logout", post(post_logout))
        .route("/api/me", get(get_me))
        .route("/api/events", get(get_events_sse))
}

/// Catch-all SPA static file and `/api/*` 404 fallback routes.
pub fn fallback_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/", get(get_root_spa))
        .route("/api", any(api_not_found))
        .route("/api/{*rest}", any(api_not_found))
        .route("/{*spa_path}", get(get_subpath_spa))
}
