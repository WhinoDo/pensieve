//! HTTP middleware layers: desktop loopback token guard, maintenance 503 barrier,
//! `/api/health` CORS header, and zero-buffering SSE/woff2 gzip bypass.

use std::sync::Arc;

use axum::extract::{Request, State};
use axum::http::{
    header, HeaderValue, Request as HttpRequest, Response as HttpResponse, StatusCode,
};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::json;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use tower_http::compression::predicate::Predicate;
use tower_http::compression::CompressionLayer;

use crate::auth::COOKIE_NAME;
use crate::state::ServerState;

const AGENT_API_PREFIX: &str = "/api/agent/v1/";
const MOBILE_SYNC_PREFIX: &str = "/api/mobile-sync";
const DESKTOP_TOKEN_HEADER: &str = "x-pensieve-desktop-token";

fn percent_decode_path(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut idx = 0;
    while idx < bytes.len() {
        if bytes[idx] == b'%' && idx + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (
                (bytes[idx + 1] as char).to_digit(16),
                (bytes[idx + 2] as char).to_digit(16),
            ) {
                if let Ok(decoded_byte) = u8::try_from((hi << 4) | lo) {
                    out.push(decoded_byte);
                    idx += 3;
                    continue;
                }
            }
        }
        out.push(bytes[idx]);
        idx += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn posix_normpath(path: &str) -> String {
    let leading_slash = path.starts_with('/');
    let mut stack: Vec<&str> = Vec::new();
    for seg in path.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                if leading_slash || stack.last().is_some_and(|&top| top != "..") {
                    let _ = stack.pop();
                } else {
                    stack.push("..");
                }
            }
            other => stack.push(other),
        }
    }
    if leading_slash {
        format!("/{}", stack.join("/"))
    } else if stack.is_empty() {
        ".".to_owned()
    } else {
        stack.join("/")
    }
}

/// Matches `server/desktop.py::_is_agent_api_path` (blocks `/api/agent/v1/../backup` traversal).
#[must_use]
pub fn is_agent_api_path(raw_path: &str) -> bool {
    let decoded = percent_decode_path(raw_path);
    if !decoded.starts_with(AGENT_API_PREFIX) && decoded != "/api/agent/v1" {
        return false;
    }
    let normalized = posix_normpath(&decoded);
    normalized == "/api/agent/v1" || normalized.starts_with(AGENT_API_PREFIX)
}

/// Desktop private loopback guard matching `server/desktop.py::DesktopApp`.
pub async fn desktop_loopback_middleware(
    State(state): State<Arc<ServerState>>,
    mut req: Request,
    next: Next,
) -> Response {
    let Some(ref desktop) = state.config.desktop_loopback else {
        return next.run(req).await;
    };

    let raw_path = req.uri().path().to_owned();
    if is_agent_api_path(&raw_path) {
        req.headers_mut().remove(header::COOKIE);
        req.headers_mut().remove(DESKTOP_TOKEN_HEADER);
        return next.run(req).await;
    }

    let provided_tokens: Vec<&[u8]> = req
        .headers()
        .get_all(DESKTOP_TOKEN_HEADER)
        .iter()
        .map(HeaderValue::as_bytes)
        .collect();

    let authorized = provided_tokens.len() == 1 && {
        let provided = provided_tokens[0];
        let expected = desktop.token.as_bytes();
        let provided_digest = Sha256::digest(provided);
        let expected_digest = Sha256::digest(expected);
        let digest_eq = provided_digest.as_slice().ct_eq(expected_digest.as_slice());
        let len_eq = provided.len().ct_eq(&expected.len());
        bool::from(digest_eq & len_eq)
    };

    if !authorized {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({ "detail": "桌面请求未授权" })),
        )
            .into_response();
    }

    let trimmed_path = raw_path.trim_end_matches('/');
    if matches!(trimmed_path, "/api/login" | "/api/logout") {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({ "detail": "本地工作区无需登录或退出" })),
        )
            .into_response();
    }

    req.headers_mut().remove(header::COOKIE);
    req.headers_mut().remove(DESKTOP_TOKEN_HEADER);
    if let Ok(cookie_val) =
        HeaderValue::from_str(&format!("{COOKIE_NAME}={}", desktop.session_token))
    {
        req.headers_mut().insert(header::COOKIE, cookie_val);
    }

    next.run(req).await
}

/// Maintenance barrier matching `server/main.py` (`PENSIEVE_MAINTENANCE=1`).
pub async fn maintenance_middleware(
    State(state): State<Arc<ServerState>>,
    req: Request,
    next: Next,
) -> Response {
    if !state.config.maintenance
        || matches!(req.uri().path(), "/api/health" | "/api/agent/v1/health")
    {
        return next.run(req).await;
    }

    let mut resp = if req.uri().path().starts_with(MOBILE_SYNC_PREFIX) {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "code": "provider_unavailable",
                "message": "正在升级，请稍后重试；本地草稿会保留。",
                "retryable": true,
            })),
        )
            .into_response()
    } else {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "detail": "正在升级，请稍后重试；本地草稿会保留。",
            })),
        )
            .into_response()
    };

    resp.headers_mut()
        .insert(header::RETRY_AFTER, HeaderValue::from_static("30"));
    resp
}

/// Cross-origin health probe CORS header matching `server/main.py::allow_health_cors`.
pub async fn health_cors_middleware(req: Request, next: Next) -> Response {
    let is_health = req.uri().path().ends_with("/api/health");
    let mut resp = next.run(req).await;
    if is_health {
        resp.headers_mut().insert(
            header::ACCESS_CONTROL_ALLOW_ORIGIN,
            HeaderValue::from_static("*"),
        );
    }
    resp
}

/// Returns `true` when `req` targets an SSE stream or pre-compressed `.woff2` asset.
#[must_use]
pub fn should_bypass_gzip_for_request<B>(req: &HttpRequest<B>) -> bool {
    let path = req.uri().path();
    if path == "/api/events"
        || path == "/api/thinking"
        || path.starts_with("/api/thinking/")
        || path.ends_with(".woff2")
    {
        return true;
    }
    req.headers()
        .get_all(header::ACCEPT)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .any(|accept| accept.to_ascii_lowercase().contains("text/event-stream"))
}

/// Request-level physical bypass stripping `Accept-Encoding` before [`CompressionLayer`]
/// so SSE streams and `.woff2` fonts never traverse any gzip encoder or buffer.
pub async fn sse_gzip_bypass_middleware(mut req: Request, next: Next) -> Response {
    if should_bypass_gzip_for_request(&req) {
        req.headers_mut().remove(header::ACCEPT_ENCODING);
    }
    next.run(req).await
}

/// Response-level compression predicate skipping `text/event-stream`, `font/woff2`,
/// and small bodies (`< 1024` bytes when `Content-Length` is known).
#[derive(Clone, Copy, Default)]
pub struct SseSafeGzipPredicate;

impl Predicate for SseSafeGzipPredicate {
    fn should_compress<B>(&self, response: &HttpResponse<B>) -> bool
    where
        B: axum::body::HttpBody,
    {
        if let Some(ct) = response
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
        {
            let lower = ct.to_ascii_lowercase();
            if lower.starts_with("text/event-stream") || lower.starts_with("font/woff2") {
                return false;
            }
        }
        if let Some(exact_len) = response.body().size_hint().exact() {
            if exact_len < 1024 {
                return false;
            }
        }
        true
    }
}

/// Builds the gzip [`CompressionLayer`] paired with [`sse_gzip_bypass_middleware`].
#[must_use]
pub fn build_compression_layer() -> CompressionLayer<SseSafeGzipPredicate> {
    CompressionLayer::new()
        .gzip(true)
        .compress_when(SseSafeGzipPredicate)
}
