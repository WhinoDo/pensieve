//! Single-user cookie session authentication, constant-time password verification,
//! sliding-window login rate limiter, trusted-proxy client IP extraction, and Bearer agent tokens.

use std::collections::{HashMap, HashSet, VecDeque};
use std::net::{IpAddr, SocketAddr};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::extract::ConnectInfo;
use axum::http::{header, Extensions, HeaderMap};
use chrono::{DateTime, Utc};
use pensieve_storage::AgentTokenVerifyError;
use serde_json::json;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use crate::error::ApiError;
use crate::state::ServerState;

/// Cookie name storing the session token (`server/auth.py::COOKIE_NAME`).
pub const COOKIE_NAME: &str = "pensieve_session";

/// Default web session lifetime (`30 days`).
pub const SESSION_TTL_SECONDS: i64 = 30 * 24 * 3600;

/// Hard upper bound on active keys tracked simultaneously by [`LoginRateLimit`].
pub const MAX_ACTIVE_RATE_LIMIT_KEYS: usize = 10_000;

/// Verified external Agent Bearer token record (`agent_tokens` table).
#[derive(Debug, Clone)]
pub struct AgentTokenRecord {
    pub id: String,
    pub label: String,
    pub scopes: Vec<String>,
}

/// In-memory sliding-window rate limiter matching `server/auth.py::LoginRateLimit`
/// (`10` attempts per `60` seconds per client key, with automatic stale-bucket eviction
/// and a hard cap of [`MAX_ACTIVE_RATE_LIMIT_KEYS`] active keys).
pub struct LoginRateLimit {
    max_attempts: usize,
    window: Duration,
    max_keys: usize,
    hits: Mutex<HashMap<String, VecDeque<Instant>>>,
}

impl Default for LoginRateLimit {
    fn default() -> Self {
        Self::new(10, Duration::from_secs(60))
    }
}

impl LoginRateLimit {
    #[must_use]
    pub fn new(max_attempts: usize, window: Duration) -> Self {
        Self::with_max_keys(max_attempts, window, MAX_ACTIVE_RATE_LIMIT_KEYS)
    }

    #[must_use]
    pub fn with_max_keys(max_attempts: usize, window: Duration, max_keys: usize) -> Self {
        Self {
            max_attempts,
            window,
            max_keys: max_keys.max(1),
            hits: Mutex::new(HashMap::new()),
        }
    }

    /// Number of active client keys currently tracked (for diagnostics and testing).
    #[must_use]
    pub fn active_key_count(&self) -> usize {
        self.hits.lock().map_or(0, |m| m.len())
    }

    /// Records a login attempt for `key` or returns `HTTP 429` if the window budget is exhausted.
    pub fn check(&self, key: &str) -> Result<(), ApiError> {
        let now = Instant::now();
        let mut map = self
            .hits
            .lock()
            .map_err(|_| ApiError::internal("限流器锁已损坏"))?;

        if let Some(bucket) = map.get_mut(key) {
            while let Some(&front) = bucket.front() {
                if now.saturating_duration_since(front) > self.window {
                    bucket.pop_front();
                } else {
                    break;
                }
            }
            if bucket.len() >= self.max_attempts {
                return Err(ApiError::too_many_requests("登录尝试过于频繁，请稍后再试"));
            }
            bucket.push_back(now);
            map.retain(|k, q| {
                k == key
                    || q.back()
                        .is_some_and(|&last| now.saturating_duration_since(last) <= self.window)
            });
            return Ok(());
        }

        map.retain(|_, q| {
            q.back()
                .is_some_and(|&last| now.saturating_duration_since(last) <= self.window)
        });

        if self.max_attempts == 0 {
            return Err(ApiError::too_many_requests("登录尝试过于频繁，请稍后再试"));
        }

        while map.len() >= self.max_keys {
            let oldest_key = map
                .iter()
                .min_by_key(|(_, q)| q.back().copied())
                .map(|(k, _)| k.clone());
            if let Some(evict_k) = oldest_key {
                map.remove(&evict_k);
            } else {
                break;
            }
        }

        let mut bucket = VecDeque::with_capacity(1);
        bucket.push_back(now);
        map.insert(key.to_owned(), bucket);
        Ok(())
    }

    /// Clears the failure bucket for `key` after a successful login.
    pub fn success(&self, key: &str) {
        if let Ok(mut map) = self.hits.lock() {
            map.remove(key);
        }
    }
}

/// Verifies `provided` against `expected` in constant time using SHA-256 digests and [`ConstantTimeEq`].
#[must_use]
pub fn verify_password_constant_time(expected: &str, provided: &str) -> bool {
    let expected_digest = Sha256::digest(expected.as_bytes());
    let provided_digest = Sha256::digest(provided.as_bytes());
    let digest_eq = expected_digest.as_slice().ct_eq(provided_digest.as_slice());
    let len_eq = expected.len().ct_eq(&provided.len());
    bool::from(digest_eq & len_eq)
}

/// Extracts the direct TCP peer IP string from request extensions, falling back to `"testclient"`
/// when invoked in-memory via `tower::ServiceExt::oneshot`.
#[must_use]
pub fn direct_peer_host(extensions: &Extensions) -> String {
    extensions
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip().to_string())
        .unwrap_or_else(|| "testclient".to_owned())
}

/// Returns `true` ONLY when `trusted_proxies` is non-empty and contains the direct TCP peer.
#[must_use]
pub fn peer_is_trusted_proxy(extensions: &Extensions, trusted_proxies: &HashSet<String>) -> bool {
    if trusted_proxies.is_empty() {
        return false;
    }
    let peer = direct_peer_host(extensions);
    trusted_proxies.contains(&peer)
}

fn parse_valid_proxy_ip(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    trimmed.parse::<IpAddr>().ok().map(|ip| ip.to_string())
}

/// Computes the rate-limiting client key matching `server/auth.py::client_key`,
/// trusting `x-real-ip` or rightmost `x-forwarded-for` ONLY when the direct peer is in
/// `trusted_proxies` AND the extracted value parses as a valid [`IpAddr`].
#[must_use]
pub fn client_key(
    headers: &HeaderMap,
    extensions: &Extensions,
    trusted_proxies: &HashSet<String>,
) -> String {
    if peer_is_trusted_proxy(extensions, trusted_proxies) {
        if let Some(real_ip) = headers
            .get("x-real-ip")
            .and_then(|v| v.to_str().ok())
            .and_then(parse_valid_proxy_ip)
        {
            return real_ip;
        }
        if let Some(forwarded) = headers
            .get("x-forwarded-for")
            .and_then(|v| v.to_str().ok())
            .and_then(|raw| raw.split(',').next_back())
            .and_then(parse_valid_proxy_ip)
        {
            return forwarded;
        }
    }
    direct_peer_host(extensions)
}

/// Extracts the `pensieve_session` cookie token from HTTP `Cookie` headers.
#[must_use]
pub fn extract_session_cookie(headers: &HeaderMap) -> Option<String> {
    for val in headers.get_all(header::COOKIE) {
        let Ok(raw) = val.to_str() else {
            continue;
        };
        for pair in raw.split(';') {
            let trimmed = pair.trim();
            let Some((name, value)) = trimmed.split_once('=') else {
                continue;
            };
            if name.trim() == COOKIE_NAME {
                let unquoted = value.trim().trim_matches('"');
                if !unquoted.is_empty() {
                    return Some(unquoted.to_owned());
                }
            }
        }
    }
    None
}

/// Validates the request's `pensieve_session` cookie against `sessions` in [`pensieve_storage::StorageEngine`]
/// on Tokio's blocking thread pool.
pub async fn require_session(state: &ServerState, headers: &HeaderMap) -> Result<String, ApiError> {
    let Some(token) = extract_session_cookie(headers) else {
        return Err(ApiError::unauthorized("未登录"));
    };
    let storage = Arc::clone(&state.storage);
    let token_check = token.clone();
    let valid = tokio::task::spawn_blocking(move || storage.validate_session(&token_check))
        .await
        .map_err(|_| ApiError::internal("会话校验任务异常中断"))??;
    if !valid {
        return Err(ApiError::unauthorized("未登录"));
    }
    Ok(token)
}

/// Formats `Set-Cookie` for a newly created session matching `server/auth.py::set_session_cookie`.
#[must_use]
pub fn build_set_session_cookie(token: &str, expires_at: &str, secure: bool) -> String {
    let max_age = DateTime::parse_from_rfc3339(expires_at)
        .ok()
        .map(|exp| {
            let delta = exp.with_timezone(&Utc).timestamp() - Utc::now().timestamp();
            delta.max(0)
        })
        .unwrap_or(SESSION_TTL_SECONDS);

    let mut cookie =
        format!("{COOKIE_NAME}={token}; HttpOnly; Max-Age={max_age}; Path=/; SameSite=Lax");
    if secure {
        cookie.push_str("; Secure");
    }
    cookie
}

/// Formats `Set-Cookie` to delete `pensieve_session`.
#[must_use]
pub fn build_clear_session_cookie() -> String {
    format!(
        "{COOKIE_NAME}=\"\"; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/; SameSite=Lax"
    )
}

/// Asserts that an already-authenticated [`AgentTokenRecord`] possesses all `required_scopes`.
pub fn assert_agent_scopes(
    token_record: &AgentTokenRecord,
    required_scopes: &[&str],
) -> Result<(), ApiError> {
    let missing: Vec<&str> = required_scopes
        .iter()
        .copied()
        .filter(|req| !token_record.scopes.iter().any(|s| s == req))
        .collect();
    if !missing.is_empty() {
        return Err(ApiError::forbidden_detail(json!({
            "code": "agent_scope_denied",
            "message": format!("当前令牌缺少所需权限：{}", missing.join(", ")),
            "missing_scopes": missing,
        })));
    }
    Ok(())
}

/// Authenticates an external Agent `Authorization: Bearer psv_<token>` header against `agent_tokens`
/// (strictly ignoring cookies) and verifies required scopes (`read`, `write`, `ai`, `screen`).
pub async fn authenticate_agent_bearer(
    state: &ServerState,
    headers: &HeaderMap,
    required_scopes: &[&str],
) -> Result<AgentTokenRecord, ApiError> {
    let raw_auth = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .unwrap_or("");

    let mut parts = raw_auth.splitn(2, char::is_whitespace);
    let scheme = parts.next().unwrap_or("");
    let raw_token = parts.next().map(str::trim).unwrap_or("");
    if !scheme.eq_ignore_ascii_case("bearer") || raw_token.is_empty() {
        return Err(ApiError::unauthorized_detail(json!({
            "code": "agent_token_missing",
            "message": "缺少 Authorization: Bearer <token> 凭据",
        })));
    }

    let token_owned = raw_token.to_owned();
    let scopes_owned: Vec<String> = required_scopes.iter().map(|&s| s.to_owned()).collect();
    let storage = Arc::clone(&state.storage);
    let verify_res = tokio::task::spawn_blocking(move || {
        let refs: Vec<&str> = scopes_owned.iter().map(String::as_str).collect();
        storage.verify_agent_token_scopes(&token_owned, &refs)
    })
    .await
    .map_err(|_| ApiError::internal("令牌校验任务异常中断"))?
    .map_err(ApiError::from)?;

    match verify_res {
        Ok(item) => Ok(AgentTokenRecord {
            id: item.id,
            label: item.label,
            scopes: item.scopes,
        }),
        Err(AgentTokenVerifyError::InvalidOrRevoked) => Err(ApiError::unauthorized_detail(json!({
            "code": "agent_token_invalid",
            "message": "Agent 令牌无效或已吊销",
        }))),
        Err(AgentTokenVerifyError::ScopeDenied { missing_scopes }) => {
            Err(ApiError::forbidden_detail(json!({
                "code": "agent_scope_denied",
                "message": format!("当前令牌缺少所需权限：{}", missing_scopes.join(", ")),
                "missing_scopes": missing_scopes,
            })))
        }
    }
}
